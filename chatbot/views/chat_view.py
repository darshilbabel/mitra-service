import logging

from rest_framework.decorators import api_view
from rest_framework.response import Response

from chatbot.models import ChatSession, ChatStatus, Company, CompanyChat, Profile
from chatbot.models.company_models import CompanyBot, CompanyStateMachine
from chatbot.models.enums import OperationTypeChoices, TextConversionType
from chatbot.utils.audio_provider_utils import text_translate_provider
from chatbot.utils.chat_utils import get_ai_profile, build_validation_response
from chatbot.utils.profile_autofill import auto_fill_profile_steps
from chatbot.utils.langfuse_client import get_langfuse_client
from chatbot.utils.ptm_utils.chat_utils import save_question_answer_utils
from chatbot.utils.transliterate_utils import transliterate_text
from chatbot.utils.session_auth import (
    attach_user_to_session,
    bind_profile_to_session,
    resolve_request_profile,
    session_owned_by_other_user,
)


langfuse = get_langfuse_client()

logger = logging.getLogger("django")


@api_view(['POST'])
def save_chats_view(request):
    body = request.data
    message = body.get('message')
    session = body.get('session')
    status = body.get('status', 'COMPLETED')
    role = body.get('role')
    chunks = body.get('chunks')
    user_profile = None
    if not message or not session:
        return Response({"error": "message and session are required."}, status=400)

    try:
        ai_user = get_ai_profile()
    except Profile.DoesNotExist:
        return Response({"error": "AI profile not found."}, status=400)

    try:
        chat_session = ChatSession.objects.get(session=session)
        if chat_session:
            user_profile = chat_session.profile
    except ChatSession.DoesNotExist:
        return Response({"error": "chat_session not found."}, status=400)

    if role == 'bot':
        sender = ai_user
        receiver = user_profile
    elif role == 'user':
        sender = user_profile
        receiver = ai_user
    else:
        return Response({"error": "Invalid role. Must be 'bot' or 'user'."}, status=400)

    CompanyChat.objects.create(
        message=message,
        session=session,
        status=status,
        sender=sender,
        receiver=receiver,
        chunks=chunks
    )

    return Response({
        'status': 'ok',
        'message': 'Message saved successfully!'
    }, status=200)


@api_view(['POST'])
def create_chatsession(request):
    body = request.data
    session = body.get('session')
    preferred_language = (body.get('preferred_language') or {}).get('value')

    # Verified by JWTAuthMiddleware. None for guests and invalid tokens.
    details = getattr(request, 'user_details', None)

    # device_id is the browser key (mitra_unique_device_id). Guests must send it.
    device_id = body.get('device_id') or None

    if not session:
        return Response({"error": "session is required."}, status=400)

    if details is None and not device_id:
        return Response({"error": "device_id is required for guests."}, status=400)

    try:
        company = Company.objects.get(slug='shikshalokamstaging')
    except Exception as e:
        return Response({"error": f"{e}"}, status=400)

    profile, error = resolve_request_profile(company, device_id, details)
    if error:
        status_code, error_message = error
        return Response({"error": error_message}, status=status_code)

    bot_route = body.get("bot_route")
    language = body.get("language", "en")

    chat_session, created = (
        ChatSession.objects.select_related("company_bot")
        .only(
            "id",
            "session",
            "session_status",
            "current_step",
            "session_type",
            "profile_id",
            "company_bot__id",
            "user_id",
            "user_profile",
        )
        .get_or_create(
            session=session,
            defaults={
                "session_status": ChatStatus.IN_PROGRESS,
                "profile": profile,
            },
        )
    )

    # A session bound to another Elevate user cannot be reused by this request.
    if session_owned_by_other_user(chat_session, details):
        return Response({"error": "This session belongs to another user."}, status=409)

    # Binds user_id and user_profile, and the profile for sessions created without one.
    attach_user_to_session(chat_session, details)
    bind_profile_to_session(chat_session, profile)

    first_bot_question = None
    translated_bot_question = None
    current_step = chat_session.current_step
    first_operation_type = None

    company_bot = chat_session.company_bot
    if not company_bot and bot_route:
        company_bot = CompanyBot.objects.filter(route=bot_route).first()
        if company_bot and not chat_session.company_bot:
            chat_session.company_bot = company_bot
            chat_session.save(update_fields=["company_bot"])

    first_bot_audio_s3_url = None
    first_validations = None

    if company_bot:
        if chat_session.current_step is not None:
            first_state = CompanyStateMachine.objects.filter(
                company_bot=company_bot, step=chat_session.current_step
            ).first()
        else:
            first_state = CompanyStateMachine.objects.filter(
                company_bot=company_bot
            ).order_by("step").first()

        if first_state:
            current_step = first_state.step
            if chat_session.current_step != current_step:
                chat_session.current_step = current_step
                chat_session.save(update_fields=["current_step"])

            first_bot_question = first_state.bot_question
            first_operation_type = first_state.operation_type
            # Always check for cached audio (including English)
            cached = (first_state.translations or {}).get(language, {})
            first_bot_audio_s3_url = cached.get("audio_s3")
            if language and language != "en" and first_bot_question:
                translated_bot_question = cached.get("text")
                if not translated_bot_question:
                    try:
                        translation_result = text_translate_provider(
                            message_body=first_bot_question,
                            target_language=language,
                            source_language="en",
                            company_bot=company_bot,
                        )
                        if (
                            translation_result
                            and translation_result.get("status") == 200
                        ):
                            translated_bot_question = translation_result.get("content")
                    except Exception as e:
                        logger.info(f"Translation failed for first_bot_question: {e}")

            first_validations = build_validation_response(first_state, language=language)

    logger.info(
        f"create_chatsession: session={session}, created={created}, first_bot_question={bool(first_bot_question)}"
    )

    return Response(
        {
            "status": "ok",
            "message": "Chatsession created!"
            if created
            else "Chatsession already exists!",
            "chatsession": {
                "session": chat_session.session,
                "session_status": chat_session.session_status,
                "profile_id": chat_session.profile_id,
            },
            # Backward-compatible keys
            "first_bot_question": first_bot_question,
            "translated_bot_question": translated_bot_question,
            "first_bot_audio_s3_url": first_bot_audio_s3_url,
            "current_step": current_step,
            "operation_type": first_operation_type,
            # Uniform keys matching non_llm_chat_view response shape
            "bot_message": first_bot_question,
            "translated_bot_message": translated_bot_question,
            "audio_s3_url": first_bot_audio_s3_url,
            "step": current_step,
            "is_new_session": created,
            "validations": first_validations,
        },
        status=200,
    )


@api_view(['POST'])
def save_ptm_chats(request):
    body = request.data
    session = body.get('session')
    status = body.get('status', 'COMPLETED')
    flow = body.get('flow')
    profile_id = body.get('profile_id')
    question_id = body.get('id')
    answer_id = body.get('answer_id')
    sequence = body.get('sequence')
    question = body.get('question')
    translated_message = body.get('translated_question')
    answer = body.get('answer')
    language = body.get('language')
    sent_at = body.get('sent_at')
    audio_file = body.get('audio_url')
    service = body.get('service')

    if not question or not session or not answer:
        return Response({"error": "question, answer and session are required."}, status=400)

    res = save_question_answer_utils(
        profile_id=profile_id, flow=flow, session=session, sequence=sequence, status=status,
        language=language, question_id=question_id, sent_at=sent_at, question=question,
        translated_message=translated_message, answer=answer,
        audio_file=audio_file, answer_id=answer_id, service=service,
    )

    if res.get("status") != 200:
        return Response(res, status=res.get("status"))

    return Response(
        {"status": "ok", "message": res.get("message", "Message saved successfully!")},
        status=200,
    )


@api_view(["POST"])
def non_llm_chat_view(request):
    """
    NON_LLM state machine endpoint for guests and logged-in users.
    JWTAuthMiddleware sets request.user_details for a valid x-auth-token; guests get None.
    """
    body = request.data
    session = body.get("session")
    device_id = body.get("device_id") or None
    message = body.get("message")
    asr_audio = body.get("asr_audio")
    language = body.get("language", "en")
    flow_name = body.get("flow_name", None)
    company_bot = body.get("company_bot", None)

    # Verified by JWTAuthMiddleware. None for guests and invalid tokens.
    details = getattr(request, "user_details", None)

    # Shape the auto-fill helper expects. Empty for guests, so auto-fill is skipped.
    user_details = {}
    if details is not None:
        profile_data = details.userProfile
        if profile_data:
            user_details = {"userId": details.userId, "userProfile": profile_data}
        else:
            logger.warning(
                "non_llm_chat_view: user/read failed for user %s: %s",
                details.userId, details.profileError,
            )

    missing = [
        f
        for f, v in [
            ("session", session),
            ("message", message),
        ]
        if not v
    ]
    if missing:
        return Response({"error": f"{', '.join(missing)} are required."}, status=400)

    is_new_session = False
    try:
        chat_session = (
            ChatSession.objects
            .only(
                "id",
                "session",
                "session_status",
                "current_step",
                "session_type",
                "profile_id",
                "company_bot_id",
                "user_id",
                "user_profile",
            )
            .get(session=session)
        )
    except ChatSession.DoesNotExist:
        if details is None and not device_id:
            return Response({"error": "device_id is required for guests."}, status=400)

        resolved_company_bot = None
        if company_bot:
            resolved_company_bot = CompanyBot.objects.filter(id=company_bot).first()
            if not resolved_company_bot:
                return Response({"error": "Invalid company_bot."}, status=400)

        company = resolved_company_bot.company if resolved_company_bot else None
        profile, error = resolve_request_profile(company, device_id, details)
        if error:
            status_code, error_message = error
            return Response({"error": error_message}, status=status_code)
        if profile is None:
            return Response({"error": "Profile not found for this session."}, status=400)

        initial_step = 1
        if resolved_company_bot:
            first_state = CompanyStateMachine.objects.filter(
                company_bot=resolved_company_bot
            ).order_by("step").first()
            if first_state:
                initial_step = first_state.step

        chat_session = ChatSession(
            profile=profile,
            current_step=initial_step,
            language=language,
            company_bot=resolved_company_bot,
            session_status=ChatStatus.IN_PROGRESS,
            session_type=flow_name,
            session=session,
        )
        chat_session.save()
        is_new_session = True

    # A session bound to another Elevate user cannot be used by this request.
    if session_owned_by_other_user(chat_session, details):
        return Response({"error": "This session belongs to another user."}, status=409)

    # A session created without a profile (for example by a guest) gets one bound once.
    # A session that already has a profile keeps it, so its sender cannot change.
    if chat_session.profile_id is None and chat_session.company_bot_id:
        profile, error = resolve_request_profile(
            chat_session.company_bot.company, device_id, details
        )
        if error:
            status_code, error_message = error
            return Response({"error": error_message}, status=status_code)
        bind_profile_to_session(chat_session, profile)

    attach_user_to_session(chat_session, details)

    if chat_session.session_status == ChatStatus.COMPLETED:
        return Response({"error": "Chat session is already marked as completed"}, status=400)

    company_bot_id = chat_session.company_bot_id

    if not company_bot_id:
        return Response({"error": "No bot configured for this session."}, status=400)

    if chat_session.current_step is None or not CompanyStateMachine.objects.filter(
        company_bot_id=company_bot_id, step=chat_session.current_step
    ).exists():
        first_sm = CompanyStateMachine.objects.filter(company_bot_id=company_bot_id).order_by('step').first()
        current_step = first_sm.step if first_sm else 1
    else:
        current_step = chat_session.current_step

    # Shared with the re-query after a profile auto-fill below, so both build the same response.
    step_fields = (
        "step", "name", "operation_type", "bot_question", "translations", "text_conversion_type",
        "validate_method", "validation_type", "render_as", "error_message",
        "validation_config", "min_choices", "max_choices",
    )
    subsequent_states = list(
        CompanyStateMachine.objects.filter(
            company_bot_id=company_bot_id, step__gte=current_step
        ).order_by('step')[:3].values(*step_fields)
    )

    states = {state["step"]: state for state in subsequent_states}

    state_machine = states.get(current_step)
    if not state_machine:
        return Response(
            {"error": f"No state machine found for step {current_step}."}, status=400
        )

    if state_machine["operation_type"] != OperationTypeChoices.NON_LLM:
        return Response({"error": "Current step is not a NON_LLM step."}, status=400)

    # Determine next_state and next_to_next_state by sequence order
    next_state = None
    next_to_next_state = None
    for index, state in enumerate(subsequent_states):
        if state["step"] == current_step:
            if index + 1 < len(subsequent_states):
                next_state = subsequent_states[index + 1]
            if index + 2 < len(subsequent_states):
                next_to_next_state = subsequent_states[index + 2]
            break

    if not next_state:
        return Response({
            "error": "Chat session is already marked as completed"
        }, status=400)

    next_step = next_state["step"]

    # The session's profile is the sender. It is bound once above, so it cannot change later.
    sender_id = chat_session.profile_id
    if sender_id is None:
        return Response({"error": "No profile resolved for this session."}, status=400)

    try:
        ai_profile = get_ai_profile()
    except Profile.DoesNotExist:
        return Response({"error": "AI profile not found."}, status=400)

    chat_session.current_step = next_step

    translated_user_message = None
    if language and language != "en" and message:
        try:
            if state_machine.get("text_conversion_type") == TextConversionType.TRANSLATE:
                translation_result = text_translate_provider(
                    message_body=message,
                    target_language="en",
                    source_language=language,
                    company_bot=company_bot_id,
                )
                if translation_result and translation_result.get("status") == 200:
                    translated_user_message = translation_result.get("content")

            elif state_machine.get("text_conversion_type") == TextConversionType.TRANSLITERATE:
                translation_result = transliterate_text(
                    message_body=message,
                    target_language="en",
                    source_language=language,
                    company_bot=company_bot_id,
                    is_sentence=True
                )
                if translation_result and translation_result.get("status") == 200:
                    translated_user_message = translation_result.get("content")
                    if translated_user_message and isinstance(translated_user_message, list) and len(translated_user_message) > 0:
                        translated_user_message = translated_user_message[0]

        except Exception as e:
            logger.info(
                f"non_llm_chat_view: translation failed for user answer session={session}: {e}"
            )

    company_chat = CompanyChat.objects.create(
        message=message,
        translated_message=translated_user_message,
        session=session,
        status=ChatStatus.COMPLETED,
        sender_id=sender_id,
        receiver=ai_profile,
        stage=state_machine["name"],
        file_url=asr_audio,
    )

    logger.info(
        f"non_llm_chat_view: saved CompanyChat id={company_chat.id} for session={session} step={current_step}"
    )

    # Profile auto-fill for logged-in users with profile data. Guests skip this block.
    autofill = {"step": next_step, "filled_steps": [], "completed": False}
    if user_details:
        autofill = auto_fill_profile_steps(
            chat_session,
            company_bot_id,
            start_step=next_step,
            user_profile=user_details.get("userProfile"),
            profile_id=sender_id,
            language=language,
        )
    if autofill["filled_steps"]:
        if autofill["completed"]:
            chat_session.current_step = autofill["step"]
            chat_session.session_status = ChatStatus.COMPLETED
            chat_session.save(update_fields=["current_step", "session_status"])
            logger.info(
                f"non_llm_chat_view: session={session} completed by profile auto-fill at step={autofill['step']}"
            )
            return Response(
                {
                    "is_complete": True,
                    "step": autofill["step"],
                    "bot_message": None,
                    "translated_bot_message": None,
                    "audio_s3_url": None,
                    "operation_type": None,
                    "is_new_session": is_new_session,
                    "validations": None,
                },
                status=200,
            )

        next_step = autofill["step"]
        chat_session.current_step = next_step
        landed_states = list(
            CompanyStateMachine.objects.filter(
                company_bot_id=company_bot_id, step__gte=next_step
            ).order_by("step")[:2].values(*step_fields)
        )
        next_state = landed_states[0] if landed_states and landed_states[0]["step"] == next_step else None
        next_to_next_state = landed_states[1] if next_state and len(landed_states) > 1 else None
        if not next_state:
            chat_session.current_step = autofill["filled_steps"][-1]
            chat_session.session_status = ChatStatus.COMPLETED
            chat_session.save(update_fields=["current_step", "session_status"])
            return Response({"error": "Chat session is already marked as completed"}, status=400)

    update_fields = ["current_step"]
    if not next_to_next_state:
        chat_session.session_status = ChatStatus.COMPLETED
        update_fields.append("session_status")
        logger.info(
            f"non_llm_chat_view: session={session} completed at step={next_step}"
        )

    chat_session.save(update_fields=update_fields)

    bot_message = next_state["bot_question"]
    translated_bot_message = None
    audio_s3_url = None

    cached = (next_state["translations"] or {}).get(language, {})
    audio_s3_url = cached.get("audio_s3")
    if language and language != "en" and bot_message:
        translated_bot_message = cached.get("text")
        if not translated_bot_message:
            try:
                translation_result = text_translate_provider(
                    message_body=bot_message,
                    target_language=language,
                    source_language="en",
                    company_bot=company_bot,
                )
                if translation_result and translation_result.get("status") == 200:
                    translated_bot_message = translation_result.get("content")
            except Exception as e:
                logger.info(
                    f"non_llm_chat_view: translation failed for step {next_step}: {e}"
                )

    CompanyChat.objects.create(
        message=bot_message,
        translated_message=translated_bot_message,
        session=chat_session.session,
        status=chat_session.session_status,
        sender=ai_profile,
        receiver=chat_session.profile,
        stage=next_state["name"],
    )

    logger.info(
        f"non_llm_chat_view: session={session} advancing to step={next_step} operation_type={next_state['operation_type']}"
    )

    validations = build_validation_response(next_state, language=language)

    return Response(
        {
            "is_complete": False if next_to_next_state is not None else True,
            "step": next_step,
            "bot_message": bot_message,
            "translated_bot_message": translated_bot_message,
            "audio_s3_url": audio_s3_url,
            "operation_type": next_state["operation_type"],
            "is_new_session": is_new_session,
            "validations": validations,
        },
        status=200,
    )