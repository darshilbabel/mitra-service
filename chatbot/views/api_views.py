import logging
import traceback

from django.contrib.auth.hashers import check_password
from django.contrib.sessions.backends.db import SessionStore
from django.db import IntegrityError, transaction
from django.http import JsonResponse
from rest_framework.decorators import api_view
from rest_framework.response import Response
from rest_framework_simplejwt.tokens import RefreshToken

from chatbot.models.auth_models import BlacklistedToken
from chatbot.models.company_models import Company, Flow
from chatbot.models.geo_models import ProfileAddress
from chatbot.models.profile_models import Profile
from chatbot.serializer.profile_serializer import ProfileSerializer
from chatbot.translate.ai4Bharat.transliterate import call_ai4bharat_transliterate_api
from chatbot.utils.session_auth import find_mitra_profile

logger = logging.getLogger('django')


def generate_session_id(request):
    try:
        session = SessionStore()
        session.create()
        return JsonResponse({'sessionid': session.session_key})
    except Exception as e:
        logger.error(f'generate_session_id failed: {e}', exc_info=True)
        return JsonResponse({'error': 'Failed to create session.'}, status=500)


@api_view(['POST'])
def post_profile(request):
    try:
        # Copy so the body can be edited. userid is never accepted from the body:
        # it comes only from the verified x-auth-token.
        data = request.data.copy()
        data.pop('userid', None)

        # device_id is the browser key (mitra_unique_device_id). It is stored in Profile.email.
        device_id = (data.get('device_id') or '').strip()
        if not device_id or 'company' not in data:
            return Response({
                'status': 'error',
                'message': 'device_id and company are mandatory'
            }, status=400)

        company = Company.objects.get(slug=data.get('company'))
        details = getattr(request, 'user_details', None)

        first_name = data.get('first_name', '')
        target_language = data.get('preferred_route', None)
        if first_name and first_name != '' and target_language:
            first_names = call_ai4bharat_transliterate_api(
                source_language='en', target_language=target_language, message_body=first_name
            )
            if first_names and isinstance(first_names, dict):
                first_names = first_names.get('content', [])
            if first_names and isinstance(first_names, list) and len(first_names) > 0:
                data['first_name'] = first_names[0]

        # handling the latest flow
        flow_route = data.get('latest_flow', None)
        if flow_route:
            flow = Flow.objects.values('id').get(flow_route=flow_route)
            data['latest_flow'] = flow.get('id')

        profile, error = find_mitra_profile(company, device_id, details)
        if error:
            return Response({'status': 'error', 'message': error[1]}, status=error[0])
        if profile is not None:
            return Response(ProfileSerializer(profile).data)

        # The stored email is always the browser key, never the Elevate email.
        data['email'] = device_id

        serializer = ProfileSerializer(data=data)
        if not serializer.is_valid():
            return Response({
                'status': 'error',
                'message': 'Invalid data',
                'errors': serializer.errors
            }, status=400)

        save_kwargs = {'company': company}
        if details is not None:
            save_kwargs['userid'] = details.userId
        try:
            with transaction.atomic():
                serializer.save(**save_kwargs)
        except IntegrityError:
            # Another request created this profile first. Return that row.
            profile, error = find_mitra_profile(company, device_id, details)
            if error:
                return Response({'status': 'error', 'message': error[1]}, status=error[0])
            if profile is None:
                return Response({'status': 'error', 'message': 'Profile could not be saved'}, status=409)
            return Response(ProfileSerializer(profile).data)

        return Response(serializer.data)

    except Company.DoesNotExist:
        return Response({
            'status': 'error',
            'message': 'Company does not exist'
        }, status=404)

    except Flow.DoesNotExist:
        return Response({
            'status': 'error',
            'message': 'Flow does not exist'
        }, status=404)

    except Exception as e:
        traceback.print_exc()
        return Response({
            'status': 'error',
            'message': str(e)
        }, status=500)


@api_view(['POST'])
def login(request):
    try:
        if 'email' in request.data and 'password' in request.data:
            email = request.data['email']
            password = request.data['password']

            p = Profile.objects.filter(email=email)
            if len(p) > 0:
                p = p[0]
                if check_password(password, p.password):
                    profile_address = ProfileAddress.objects.filter(profile=p)
                    if len(profile_address) > 0:
                        state = profile_address[0].state
                    else:
                        state = ''
                    token = RefreshToken.for_user(p)
                    access_token = str(token.access_token)
                    request.session['is_authenticated'] = True
                    request.session['profileid'] = p.id
                    return Response({
                        'status': 'ok',
                        'id': p.id,
                        'first_name': p.first_name,
                        'email': p.email,
                        'access_token': access_token,
                        'company': p.company.slug,
                        'state': state
                    }, status=200)
                logger.error('Password incorrect')
                return Response({
                    'status': 'error',
                    'message': 'Password is incorrect'
                }, status=401)

            logger.error('Profile does not exist')
            return Response({
                'status': 'error',
                'message': 'Profile does not exist'
            }, status=400)

        logger.error('Email and Password are mandatory')
        return Response({
            'status': 'error',
            'message': 'Email and Password are mandatory'
        }, status=400)
    except Exception as e:
        traceback.print_exc()
        return Response({
            'status': 'error',
            'message': str(e)
        }, status=500)


@api_view(['POST'])
def logout(request):
    try:
        # Blacklist the token, if an Authorization header with a token was sent.
        parts = request.headers.get('Authorization', '').split(' ')
        token = parts[1] if len(parts) == 2 else None
        if token:
            BlacklistedToken.objects.create(token=token)

        # Clear the session data to log the user out
        request.session.clear()

        response = Response({
            'status': 'ok',
            'message': 'Logout successful'
        }, status=200)

        response.delete_cookie('sessionid')
        return response
    except Exception as e:
        traceback.print_exc()
        return Response({
            'status': 'error',
            'message': str(e)
        }, status=500)