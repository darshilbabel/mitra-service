import json
import logging
import traceback

import jwt
from channels.db import database_sync_to_async
from django.conf import settings

from chatbot.celery_tasks.common_chat_tasks import save_in_company_db
from chatbot.celery_tasks.flow_tasks import get_flow_response
from chatbot.consumers.async_base_consumer import AsyncBaseConsumer
from chatbot.models import (
    ChatSession,
    ChatStatus,
    CompanyBot,
    CompanyBotTypeChoices,
    Profile,
    TextConversionType,
    Voice,
    VoiceType,
)
from chatbot.models.company_models import CompanyStateMachine
from chatbot.utils.audio_provider_utils import text_translate_provider
from chatbot.utils.transliterate_utils import transliterate_text
from chatbot.utils.session_auth import (
    attach_user_to_session,
    bind_profile_to_session,
    resolve_request_profile,
    session_owned_by_other_user,
)
from middleware.user_details import UserDetails

logger = logging.getLogger('django')

# Application-level close code for a refused socket. The frontend should show the
# message and not reconnect automatically.
CLOSE_PROFILE_CONFLICT = 4009


class AsyncSocketConsumer(AsyncBaseConsumer):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.session_id = None
        self.profile_id = None
        self.device_id = None
        self.route = None
        self.bot_route = None
        self.company_bot = None
        self.flow_name = None
        self.ip_address = None
        self.access_token = None
        self.user_details = None
        self.background_tasks = set()

    async def disconnect(self, code):
        try:
            logger.info("Websocket closed with code: %s", code)
        except Exception as e:
            logger.error('Disconnect Error: %s', e, exc_info=True)
        finally:
            await super().disconnect(code)

    async def receive(self, text_data):
        try:
            text_data_json = json.loads(text_data)
            message_type = text_data_json.get('type', None)
            company_chat_status = None

            if message_type == 'authenticate':
                self.session_id = text_data_json.get('sessionid')
                self.profile_id = text_data_json.get('profileid')
                self.device_id = text_data_json.get('device_id') or None
                self.route = text_data_json.get('route')
                self.bot_route = text_data_json.get('bot_route')
                self.flow_name = text_data_json.get('flow_name')
                self.ip_address = text_data_json.get('address')
                self.access_token = text_data_json.get('access_token')

                # Used only to choose the company for the bot lookup. The session's profile
                # is resolved from the token and device_id below, not from profileid.
                profile = await self.get_profile(self.profile_id)
                logger.info(
                    "channel_name: %s, session_id: %s, profile_id: %s, route: %s",
                    self.channel_name, self.session_id, self.profile_id, self.route
                )

                self.user_details = await self.handle_access_token(self.access_token)

                if self.user_details is None and not self.device_id:
                    await self.refuse_socket("device_id is required for guests.", 400)
                    return

                self.company_bot = await self.get_company_bot(profile, self.bot_route)
                if self.company_bot is None:
                    await self.send_error("Bot not found for this route.")
                    return

                profile_result, error = await self.resolve_profile_for_socket(
                    self.company_bot, self.user_details
                )
                if error:
                    await self.refuse_socket(error[1], error[0])
                    return

                chat_session, error = await self.create_chat_session(
                    self.session_id, profile_result, self.company_bot, self.ip_address, self.user_details
                )
                if error:
                    await self.refuse_socket(error[1], error[0])
                    return
            else:
                if not self.session_id or not self.bot_route:
                    error_msg = "Authentication required. Please send authentication message first with type='authenticate', sessionid, profileid, route, and bot_route."
                    logger.error("Unauthenticated message attempt: %s", error_msg)
                    await self.send_error(error_msg)
                    return

                company_chat_status = await self.determine_company_chat_status_async(
                    session_id=self.session_id, profile_id=self.profile_id, route=self.bot_route
                )
                await self.channel_layer.send(
                    self.channel_name,
                    {
                        "type": "chat_message",
                        "text": {"msg": text_data_json["text"], "source": "user"},
                    },
                )

            translated_message = None
            if self.route != 'en' and text_data_json and text_data_json.get('text'):
                translated_message = await self.translate_message(text_data_json['text'])

            if message_type != 'authenticate' and text_data_json and text_data_json.get('text'):
                chat_session = await database_sync_to_async(
                    lambda: ChatSession.objects.filter(session=self.session_id).order_by('-created_at').first()
                )()

                current_stage = None
                if chat_session and self.company_bot and self.company_bot.bot_type == CompanyBotTypeChoices.STATE_MACHINE:
                    try:
                        state_machine = await database_sync_to_async(
                            lambda: CompanyStateMachine.objects.get(
                                company_bot=self.company_bot, step=chat_session.current_step
                            )
                        )()
                        if state_machine:
                            current_stage = state_machine.name
                    except CompanyStateMachine.DoesNotExist:
                        logger.error(
                            "CompanyStateMachine not found for bot_id=%s, step=%s. "
                            "Please create state machines in admin panel.",
                            self.company_bot.id, chat_session.current_step,
                        )
                await database_sync_to_async(save_in_company_db)(
                    session_id=self.session_id, profile_id=self.profile_id, initiated_by='User',
                    message=text_data_json['text'], chunks=None, status=company_chat_status,
                    translated_message=translated_message, audio_base64=text_data_json.get('asr_audio'),
                    stage=current_stage
                )

            logger.info(
                "channel_name: %s, session_id: %s, profile_id: %s, route: %s",
                self.channel_name, self.session_id, self.profile_id, self.route
            )

            if message_type != 'authenticate':
                get_flow_response.delay(
                    self.channel_name, self.session_id, self.profile_id, self.route,
                    'common', self.bot_route,
                    text_data=text_data_json.get('text')
                )

        except Exception as e:
            logger.error('Receive Error: %s', e, exc_info=True)
            traceback.print_exc()

    async def connect(self):
        try:
            logger.info("Attempting to connect to websocket")
            await super().connect()
        except Exception as e:
            logger.error('Connect Error: %s', e, exc_info=True)
            traceback.print_exc()

    async def send_error(self, message, code=None):
        # Sent directly on this connection, so it arrives before any close.
        await self.send(text_data=json.dumps({
            "text": {
                "msg": message,
                "source": "system",
                "error": True,
                "code": code,
            },
        }))

    async def refuse_socket(self, message, status_code):
        logger.error("Socket refused for session %s: %s", self.session_id, message)
        await self.send_error(message, code=status_code)
        await self.close(code=CLOSE_PROFILE_CONFLICT)

    @database_sync_to_async
    def get_profile(self, profile_id):
        if not profile_id:
            return None
        return Profile.objects.filter(id=profile_id).first()

    @database_sync_to_async
    def handle_access_token(self, access_token):
        """Verifies the token the same way JWTAuthMiddleware does. Returns UserDetails or None."""
        if not access_token:
            return None
        try:
            claims = jwt.decode(
                access_token,
                settings.JWT_VERIFY_KEY,
                algorithms=[settings.JWT_ALGORITHM],
                options={"require": ["exp"]},
            )
        except jwt.PyJWTError as e:
            logger.error('JWT Decode Error: %s', e)
            return None

        user_id = (claims.get("data") or {}).get("id")
        if user_id is None:
            return None
        return UserDetails(token=access_token, user_id=str(user_id))

    @database_sync_to_async
    def get_company_bot(self, profile, route):
        try:
            if profile:
                return CompanyBot.objects.get(company=profile.company, route=route)
            return CompanyBot.objects.get(route=route)
        except (CompanyBot.DoesNotExist, CompanyBot.MultipleObjectsReturned):
            return None

    @database_sync_to_async
    def resolve_profile_for_socket(self, company_bot, user_details):
        """Returns (profile, None) or (None, error), using the same rules as the HTTP flows."""
        return resolve_request_profile(company_bot.company, self.device_id, user_details)

    @database_sync_to_async
    def create_chat_session(self, session_id, profile, company_bot, ip_address, user_details):
        """Returns (chat_session, None) or (None, error)."""
        step_number = 1
        if profile and profile.first_name and profile.first_name != '':
            try:
                challenges_step = CompanyStateMachine.objects.get(
                    company_bot=company_bot, name="CHALLENGES"
                )
                step_number = challenges_step.step
            except CompanyStateMachine.DoesNotExist:
                step_number = 1

        cs, cs_created = ChatSession.objects.get_or_create(
            session=session_id,
            defaults={
                'profile': profile,
                'current_step': step_number,
                'language': self.route,
                'company_bot': company_bot,
                'session_status': ChatStatus.IN_PROGRESS,
                'session_type': self.flow_name
            }
        )
        logger.info("Chatsession: %s %s", cs, cs_created)

        # Reconnecting to a session that belongs to another Elevate user is refused.
        if session_owned_by_other_user(cs, user_details):
            return None, (409, "This session belongs to another user")

        attach_user_to_session(cs, user_details)
        bind_profile_to_session(cs, profile)

        if not cs_created:
            if cs.language != self.route:
                cs.language = self.route
            other_params = cs.other_params or {}
            other_params["ip_address"] = ip_address
            cs.other_params = other_params
            cs.save(update_fields=["language", "other_params"])
        else:
            cs.other_params = {"ip_address": ip_address}
            cs.save(update_fields=["other_params"])

        return cs, None

    @database_sync_to_async
    def translate_message(self, message):
        try:
            if not self.company_bot:
                return message

            voice_provider = Voice.objects.filter(
                company_bot=self.company_bot, type=VoiceType.TextToText, language=self.route
            ).first()
            if not voice_provider:
                return message

            chat_session = ChatSession.objects.filter(session=self.session_id).first()
            if not chat_session:
                return message

            state_machine = CompanyStateMachine.objects.get(
                company_bot=self.company_bot, step=chat_session.current_step
            )

            if state_machine and state_machine.text_conversion_type == TextConversionType.TRANSLITERATE:
                transliterate_voice_provider = Voice.objects.filter(
                    company_bot=self.company_bot, type=VoiceType.Transliterate, language=self.route
                ).first()
                response = transliterate_text(
                    voice_provider=transliterate_voice_provider, source_language=self.route,
                    target_language='en', message_body=message, is_sentence=True
                )
                print("Trans response: ", response)
                if response and response.get('content'):
                    content = response.get('content')
                    print("Trans content: ", content)
                    if content and isinstance(content, list) and len(content) > 0:
                        content = content[0]
                    return content
            else:
                response = text_translate_provider(
                    voice_provider=voice_provider, message_body=message,
                    target_language='en', source_language=self.route
                )
                if response.get('status') == 200:
                    return response.get('content')
                return message

        except Exception as e:
            logger.error('Translation Error: %s', e, exc_info=True)
            return message