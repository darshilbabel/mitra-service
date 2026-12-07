from chatbot.models import ChatStatus, CompanyChat, CompanyBotTypeChoices, LLMProvider, BotVernacular, Profile
from chatbot.models.enums import PreProcessType
from chatbot.models.company_models import CompanyStateMachine
from chatbot.services.response_handlers.base_response_handler import BaseResponseHandler
from chatbot.utils.shiksha_chaupal.date_utils import handle_date_prompt
from chatbot.celery_tasks.common_chat_tasks import save_in_company_db
from chatbot.celery_tasks.handle_message import translate_and_send_message
from chatbot.utils.langfuse_client import get_langfuse_client
import logging
import json
from django.db.models import Max
from json_repair import repair_json
from chatbot.utils.media_preview.media_creation import create_and_upload_file
from chatbot.utils.profile_autofill import auto_fill_profile_steps
from chatbot.services.core.base_service import BaseChatService
from chatbot.services.core.message_handler import MessageHandler

logger = logging.getLogger('django')
langfuse = get_langfuse_client()


class CommonResponseHandler(BaseResponseHandler):
    """Common Response handler for bot"""

    def check_early_return(self, chat_session, **kwargs):
        company_bot = kwargs['company_bot']
        try:
            state_machine = CompanyStateMachine.objects.filter(
                company_bot=company_bot, step=chat_session.current_step
            ).first()
            if state_machine and state_machine.name == 'EVENT_DATE':
                print("Here inside")
                return self._handle_event_state(chat_session=chat_session, state_machine=state_machine, **kwargs)
        except Exception as e:
            print("Error: ", e)
            logger.error(f"Error in check_early_return: {e}")
        return None

    def _handle_event_state(self, chat_session, state_machine, **kwargs):
        intro_mssg = kwargs.get('intro_mssg')
        profile = kwargs.get('profile')
        other_info = kwargs.get('other_info')
        channel_name = kwargs['channel_name']
        language = kwargs['language']
        company_bot = kwargs['company_bot']
        session_id = kwargs['session_id']
        profile_id = kwargs['profile_id']
        print("Before date fun")
        company_chats = CompanyChat.objects.filter(session=session_id).order_by('created_at')
        bot_question = handle_date_prompt(
            intro_mssg=intro_mssg, profile=profile, company_chats=company_chats, other_info=other_info
        )
        print("DATE RES: ", bot_question)
        if bot_question is None:
            bot_question = self.default_error_message

        if bot_question == '':
            return {
                "toolUseId": "tooluse_auto_advance",
                "name": "get_state_information",
                "input": {"next_state_name": 'AUTO', "reason": "Date parsed successfully"}
            }
        else:
            translated_message = self.translate_message(
                message=bot_question, channel_name=channel_name, step_number=chat_session.current_step,
                language=language, company_bot=company_bot
            )
            stage = state_machine.name if state_machine else None
            self.save_message(
                session_id=session_id, profile_id=profile_id, message=bot_question, chunks=None,
                status=ChatStatus.IN_PROGRESS, translated_message=translated_message, stage=stage
            )
            return bot_question

    def get_messages_for_llm(self, **kwargs):
        temp_messages = kwargs.get('temp_messages')
        messages = kwargs.get('messages')
        return temp_messages if temp_messages else messages

    def _send_db_question(self, bot_question, chat_session, chunks, **kwargs):
        company_bot = kwargs['company_bot']
        session_id = kwargs['session_id']
        channel_name = kwargs['channel_name']
        language = kwargs['language']
        profile_id = kwargs['profile_id']

        modified_bot_question = kwargs.get('modified_bot_question')
        if modified_bot_question:
            bot_question = modified_bot_question
            logger.info(f"Using modified bot_question from preprocessing: {bot_question[:100]}")

        try:
            state_machine = CompanyStateMachine.objects.get(
                company_bot=company_bot, step=chat_session.current_step
            )
        except CompanyStateMachine.DoesNotExist:
            logger.error(f"State machine not found for step {chat_session.current_step}")
            return self.default_error_message
        
        chat_status = self.get_chat_status(
            state_machine=state_machine, company_bot=company_bot
        )
        
        # Translate and send to WebSocket (pass state_machine for cache lookup)
        translated_message = self.translate_message(
            message=bot_question,
            channel_name=channel_name,
            step_number=chat_session.current_step,
            language=language,
            company_bot=company_bot,
            state_machine=state_machine,
        )
        self.save_message(
            session_id=session_id, profile_id=profile_id, message=bot_question, chunks=chunks,
            status=chat_status, translated_message=translated_message, stage=state_machine.name,
            other_params={'message_type': 'question', 'operation_type': 'non_llm', 'source': 'database'}
        )
        logger.info(f"Sent NON_LLM bot question from DB for state: {state_machine.name}")
        return bot_question

    def is_function_call(self, response):
        if super().is_function_call(response):
            return True
        if isinstance(response, dict):
            if response.get('finish_reason') == 'function_call' and 'function_call' in response:
                print("DEBUG: Detected OpenAI Responses API function call format")
                logger.info("Detected OpenAI Responses API function call format")
                return True
            if response.get('should_function_call', False):
                print("DEBUG: should_function_call is True, treating as function call")
                logger.info("should_function_call flag is True, treating as function call")
                return True
        try:
            extracted_response, _, meta = self._extract_response_and_reason(response)
            if meta:
                flag = meta.get("should_function_call")
                if isinstance(flag, str):
                    flag = flag.strip().lower() in ("true", "yes", "1")
                if flag is True:
                    print("DEBUG: should_function_call detected via meta in is_function_call")
                    logger.info("should_function_call detected via meta in is_function_call")
                    return True
            if extracted_response == '':
                print("DEBUG: Empty response detected in is_function_call, treating as function call for postprocessing")
                return True
        except Exception as e:
            print(f"DEBUG: Error in is_function_call extraction: {e}")
            logger.error(f"Error in is_function_call extraction: {e}")
        return False

    def _analyze_response(self, response):
        is_actual_function_call = self.is_function_call(response=response)
        if is_actual_function_call:
            return True, None, None, None
        extracted_response, reason_text, meta = self._extract_response_and_reason(response)
        if meta:
            flag = meta.get("should_function_call")
            if isinstance(flag, str):
                flag = flag.strip().lower() in ("true", "yes", "1")
            if flag is True:
                print("DEBUG: should_function_call detected via meta in _analyze_response")
                logger.info("should_function_call detected via meta in _analyze_response")
                return True, None, None, None
        if extracted_response == '':
            print("DEBUG: Empty response detected after extraction, treating as function call for state transition")
            return True, extracted_response, reason_text, meta
        return False, extracted_response, reason_text, meta

    def analyze_response_for_postprocessing(self, response):
        is_function_call, _, _, _ = self._analyze_response(response)
        return is_function_call

    def process_response(self, response, chat_session, chunks, streaming_completed=False, **kwargs):
        # Span: post-processing entry point for one LLM turn — decides retry/function-call/regular-response path.
        with langfuse.start_as_current_observation(
            as_type="span",
            name="process_response",
            input={
                "response_preview": str(response)[:300],
                "retry_attempt": kwargs.get('retry_attempt', 0),
                "current_step": chat_session.current_step,
            },
        ) as process_response_span:
            retry_attempt = kwargs.get('retry_attempt', 0)
            skip_llm_call = kwargs.get('skip_llm', False)
            send_bot_question = kwargs.get('send_bot_question', False)

            if send_bot_question and skip_llm_call:
                bot_question = kwargs.get('bot_question_from_db')
                if bot_question:
                    result = self._send_db_question(
                        bot_question=bot_question, chat_session=chat_session, chunks=chunks, **kwargs
                    )
                    process_response_span.update(output={"path": "db_question", "result": result})
                    return result

            current_step = chat_session.current_step

            if skip_llm_call:
                is_function_call = True
                expected_output_response = None
                reason_text = None
                response_meta = None
            else:
                # Span: classifying whether the LLM response is a function call, a plain reply, or empty.
                with langfuse.start_as_current_observation(
                    as_type="span",
                    name="analyze_response", input={"response_preview": str(response)[:300]}
                ) as analyze_span:
                    is_function_call, expected_output_response, reason_text, response_meta = self._analyze_response(response)
                    analyze_span.update(output={
                        "is_function_call": is_function_call,
                        "expected_output_response": expected_output_response,
                        "reason_text": reason_text,
                    })

                if not is_function_call and retry_attempt < self.max_retry_attempts:
                    response_to_check = expected_output_response if expected_output_response is not None else response

                    if self._is_response_too_short(response_to_check):
                        logger.info(
                            f"Response too short, retrying LLM call (attempt {retry_attempt + 1}/{self.max_retry_attempts})")
                        kwargs['retry_attempt'] = retry_attempt + 1

                        # Span, not generation — get_llm_response already creates the real
                        # generation internally via handle_bedrock_model/handle_openai_response_api.
                        with langfuse.start_as_current_observation(
                            as_type="span",
                            name="retry_llm_call",
                            input={"reason": "response_too_short", "attempt": retry_attempt + 1},
                        ) as retry_span:
                            try:
                                result = self.get_llm_response(**kwargs)
                                if isinstance(result, tuple):
                                    new_response, extra_content, finish_reason = result
                                else:
                                    new_response = result
                                    finish_reason = None
                                retry_span.update(output=str(new_response)[:300] if new_response else None)

                                if new_response:
                                    logger.info("Successfully got new response from LLM on retry")
                                    process_response_span.update(output={"path": "retried", "attempt": retry_attempt + 1})
                                    return self.process_response(
                                        new_response, chat_session, chunks,
                                        streaming_completed=streaming_completed, **kwargs
                                    )
                                else:
                                    logger.info("LLM returned None on retry, will use error message")
                                    kwargs['use_error_message'] = True
                            except Exception as e:
                                logger.error(f"Error during LLM retry: {e}")
                                retry_span.update(output={"error": str(e)}, level="ERROR")
                                kwargs['use_error_message'] = True

                if not is_function_call and retry_attempt >= self.max_retry_attempts:
                    response_to_check = expected_output_response if expected_output_response is not None else response
                    if self._is_response_too_short(response_to_check):
                        logger.info("Exhausted all retries, response still too short, will use error message")
                        kwargs['use_error_message'] = True

            company_bot = kwargs['company_bot']
            language = kwargs['language']

            forward_kwargs = kwargs.copy()
            forward_kwargs['messages'] = self.get_messages_for_llm(**kwargs)
            forward_kwargs['skip_next_stage'] = kwargs.get('skip_next_stage', False)
            forward_kwargs['target_stage'] = kwargs.get('target_stage', False)
            forward_kwargs['skip_next_stage_preprocessing'] = kwargs.get('skip_next_stage_preprocessing', False)

            if kwargs.get('use_error_message', False) and not is_function_call:
                bot_vernacular = BotVernacular.objects.filter(company_bot=company_bot, language=language).first()
                error_message = bot_vernacular.error_message if (
                        bot_vernacular and bot_vernacular.error_message) else "Please try again!"
                logger.info(f"Using error message: {error_message}")
                expected_output_response = error_message
                response = error_message

            if is_function_call and company_bot and company_bot.bot_type == CompanyBotTypeChoices.STATE_MACHINE:
                result = self._handle_function_call(
                    response=response, chat_session=chat_session, chunks=chunks, **forward_kwargs
                )
                process_response_span.update(output={"path": "function_call", "result_preview": str(result)[:300]})
                return result
            elif is_function_call and isinstance(response, dict) and 'function_call' in response:
                logger.info(f"FREE_FLOW function call detected: {response}")
                result = self._handle_freeflow_function_call(
                    response=response, chat_session=chat_session, chunks=chunks, **kwargs
                )
                process_response_span.update(output={"path": "freeflow_function_call", "result_preview": str(result)[:300]})
                return result
            else:
                final_response = expected_output_response if (
                        expected_output_response is not None and expected_output_response != "") else response
                result = self._handle_regular_response(
                    response=final_response, chat_session=chat_session, chunks=chunks, current_step=current_step,
                    streaming_completed=streaming_completed, reason=reason_text, response_meta=response_meta, **kwargs
                )
                process_response_span.update(output={"path": "regular_response", "result_preview": str(result)[:300]})
                return result

    def _extract_response_and_reason(self, response):
        logger.info(f"DEBUG: Extracting response and reason from response type: {type(response)}")
        logger.info(f"DEBUG: Response content preview: {str(response)[:200]}...")
        try:
            if isinstance(response, str):
                logger.info("DEBUG: Response is string")
                stripped = response.strip()
                if not (stripped.startswith('{') and stripped.endswith('}')):
                    if ('"response"' in stripped or '"reason"' in stripped) and ':' in stripped:
                        logger.info("DEBUG: String looks like JSON without outer braces, adding them")
                        response = '{' + stripped + '}'
                        logger.info(f"DEBUG: Fixed JSON string: {response[:200]}...")
                if not (response.strip().startswith('{') and response.strip().endswith('}')):
                    logger.info("DEBUG: String doesn't look like JSON, treating as plain text response")
                    return response, None, None
                logger.info("DEBUG: String looks like JSON, attempting parsing")
                try:
                    parsed_response = json.loads(response)
                    logger.info("DEBUG: Successfully parsed JSON from string")
                except json.JSONDecodeError:
                    try:
                        repaired_json = repair_json(response)
                        parsed_response = json.loads(repaired_json)
                        logger.info("DEBUG: Successfully repaired and parsed JSON")
                    except Exception as repair_error:
                        logger.info(f"DEBUG: JSON repair failed: {repair_error}")
                        return response, None, None
                response = parsed_response

            if isinstance(response, dict):
                logger.info("DEBUG: Processing dict response")
                logger.info(f"DEBUG: Dict keys: {list(response.keys())}")
                response_copy = response.copy()
                extracted_data = None

                if 'toolUseId' in response_copy and 'input' in response_copy:
                    logger.info("DEBUG: Found direct tool use format (toolUseId + input)")
                    extracted_data = response_copy.get('input')
                elif 'name' in response_copy and 'parameters' in response_copy:
                    logger.info("DEBUG: Found simple function call format (name + parameters)")
                    extracted_data = response_copy.get('parameters')
                elif 'parameters' in response_copy:
                    logger.info("DEBUG: Found parameters format")
                    extracted_data = response_copy.get('parameters')
                elif 'input' in response_copy:
                    logger.info("DEBUG: Found input format")
                    extracted_data = response_copy.get('input')
                elif 'output' in response_copy and 'message' in response_copy['output']:
                    logger.info("DEBUG: Found Bedrock nested response format")
                    content = response_copy['output']['message'].get('content', [])
                    for item in content:
                        if 'toolUse' in item:
                            extracted_data = item['toolUse'].get('input', {})
                            break
                elif 'function_call' in response_copy:
                    logger.info("DEBUG: Found OpenAI function_call format")
                    arguments = response_copy['function_call'].get('arguments', {})
                    if isinstance(arguments, str):
                        try:
                            extracted_data = json.loads(arguments)
                        except json.JSONDecodeError:
                            try:
                                repaired_arguments = repair_json(arguments)
                                extracted_data = json.loads(repaired_arguments)
                            except Exception:
                                extracted_data = None
                    else:
                        extracted_data = arguments
                elif 'tool_calls' in response_copy:
                    logger.info("DEBUG: Found OpenAI tool_calls format")
                    tool_calls = response_copy['tool_calls']
                    if tool_calls and len(tool_calls) > 0:
                        tool_call = tool_calls[0]
                        if 'function' in tool_call:
                            arguments = tool_call['function'].get('arguments', {})
                            if isinstance(arguments, str):
                                try:
                                    extracted_data = json.loads(arguments)
                                except json.JSONDecodeError:
                                    try:
                                        repaired_arguments = repair_json(arguments)
                                        extracted_data = json.loads(repaired_arguments)
                                    except Exception:
                                        extracted_data = None
                            else:
                                extracted_data = arguments
                else:
                    logger.info("DEBUG: Checking if response/reason are directly in dict")
                    if 'response' in response_copy or 'reason' in response_copy:
                        extracted_data = response_copy

                logger.info(f"DEBUG: Extracted data type: {type(extracted_data)}")
                if extracted_data:
                    logger.info(
                        f"DEBUG: Extracted data keys: {list(extracted_data.keys()) if isinstance(extracted_data, dict) else 'Not a dict'}")

                meta = extracted_data.copy() if isinstance(extracted_data, dict) else None
                if extracted_data and isinstance(extracted_data, dict):
                    if len(extracted_data) == 0:
                        print(f"DEBUG: Empty extracted_data detected from LLM (input/parameters) - treating as function call")
                        logger.info(
                            f"Empty extracted_data detected from LLM (input/parameters) - treating as function call: {response}")
                        return '', ('LLM returned empty input/parameters - treating as function call to '
                                    'proceed to next state'), meta

                    response_text = extracted_data.get('response', '')
                    reason_text = extracted_data.get('reason', '')
                    logger.info(
                        f"DEBUG: Final extraction - response: '{response_text[:100]}...', "
                        f"reason: '{reason_text[:100]}...'")
                    return response_text, reason_text, meta

                elif extracted_data and isinstance(extracted_data, str):
                    logger.info("DEBUG: Extracted data is string, trying to parse as JSON")
                    try:
                        parsed_data = json.loads(extracted_data)
                    except json.JSONDecodeError:
                        try:
                            repaired_data = repair_json(extracted_data)
                            parsed_data = json.loads(repaired_data)
                            logger.info("DEBUG: Successfully repaired string data")
                        except Exception as e:
                            logger.info(f"DEBUG: Failed to parse string data: {e}")
                            return extracted_data, None, meta

                    if isinstance(parsed_data, dict):
                        response_text = parsed_data.get('response', '')
                        reason_text = parsed_data.get('reason', '')
                        logger.info(
                            f"DEBUG: Parsed string data - response: '{response_text[:100]}...', reason: "
                            f"'{reason_text[:100]}...'")
                        meta = parsed_data.copy()
                        return response_text, reason_text, meta

                logger.info("DEBUG: No specific format matched, checking original dict for response/reason")
                response_text = response_copy.get('response', '')
                reason_text = response_copy.get('reason', '')
                if response_text or reason_text:
                    logger.info(
                        f"DEBUG: Found in original dict - response: '{response_text[:100]}...', reason: "
                        f"'{reason_text[:100]}...'"
                    )
                    return response_text, reason_text, meta

        except Exception as e:
            logger.info(f"DEBUG: Error extracting response and reason: {e}")
            logger.error(f"Error extracting response and reason: {e}")

        logger.info("DEBUG: Fallback - returning original response as string")
        final_response = str(response) if not isinstance(response, str) else response
        return final_response, None, None

    def _extract_expected_output(self, response):
        print(f"DEBUG: Extracting expected_output from response type: {type(response)}")
        print(f"DEBUG: Response content: {response}")

        def _extract_and_return(expected_output, format_name):
            print(f"DEBUG: Expected output from {format_name}: '{expected_output}'")
            return expected_output if expected_output else None

        def _parse_json_string(json_str):
            try:
                import json
                return json.loads(json_str)
            except json.JSONDecodeError:
                return None

        try:
            if isinstance(response, dict):
                if 'name' in response and 'parameters' in response:
                    print("DEBUG: Found simple function call format (NEW)")
                    expected_output = response['parameters'].get('expected_output', '')
                    return _extract_and_return(expected_output, "simple function call")
                elif 'toolUseId' in response and 'input' in response:
                    print("DEBUG: Found direct tool use format (OLD)")
                    expected_output = response['input'].get('expected_output', '')
                    return _extract_and_return(expected_output, "direct tool use")
                elif 'output' in response and 'message' in response['output']:
                    print("DEBUG: Found Bedrock response format")
                    content = response['output']['message'].get('content', [])
                    for item in content:
                        if 'toolUse' in item:
                            expected_output = item['toolUse'].get('input', {}).get('expected_output', '')
                            return _extract_and_return(expected_output, "Bedrock format")
                elif 'function_call' in response or 'tool_calls' in response:
                    print("DEBUG: Found OpenAI-style function call format")
                    if 'tool_calls' in response:
                        for tool_call in response['tool_calls']:
                            if 'function' in tool_call:
                                arguments = tool_call['function'].get('arguments', {})
                                if isinstance(arguments, str):
                                    arguments = _parse_json_string(arguments)
                                if arguments:
                                    expected_output = arguments.get('expected_output', '')
                                    return _extract_and_return(expected_output, "OpenAI tool_calls")
                    elif 'function_call' in response:
                        arguments = response['function_call'].get('arguments', {})
                        if isinstance(arguments, str):
                            arguments = _parse_json_string(arguments)
                        if arguments:
                            expected_output = arguments.get('expected_output', '')
                            return _extract_and_return(expected_output, "OpenAI function_call")
            elif isinstance(response, str):
                print("DEBUG: Found string response, trying to parse JSON")
                if 'get_state_information' in response:
                    import re
                    json_match = re.search(r'\{.*\}', response, re.DOTALL)
                    if json_match:
                        parsed = _parse_json_string(json_match.group())
                        if parsed:
                            expected_output = parsed.get('expected_output', '')
                            return _extract_and_return(expected_output, "string parsing")
        except Exception as e:
            print(f"DEBUG: Error extracting expected_output: {e}")
            logger.error(f"Error extracting expected_output: {e}")

        print("DEBUG: No expected_output found, returning None")
        return None

    def _handle_function_call(self, response, chat_session, chunks, **kwargs):
        # Span: advancing the state machine and sending the next stage's question after a function call.
        with langfuse.start_as_current_observation(
            as_type="span",
            name="handle_function_call",
            input={"current_step": chat_session.current_step, "response_preview": str(response)[:300]},
         ) as handle_function_call_span:
            company_bot = kwargs['company_bot']
            session_id = kwargs['session_id']
            channel_name = kwargs['channel_name']
            language = kwargs['language']
            profile_id = kwargs['profile_id']
            skip_next_stage = kwargs.get('skip_next_stage', False)
            skip_next_stage_preprocessing = kwargs.get('skip_next_stage_preprocessing', False)
            target_stage = kwargs.get('target_stage')
            modified_bot_question = kwargs.get('modified_bot_question')

            # Profile auto-fill (login feature): user_details comes from the orchestrator's response_params.
            # Guests and other callers don't send it. Missing, not a dict, or an empty object all mean
            # "guest" ({}), and the auto-fill below is skipped entirely, so the existing flow is unchanged.
            user_details = kwargs.get('user_details')
            if not isinstance(user_details, dict) or not user_details:
                user_details = {}

            if skip_next_stage:
                if target_stage and isinstance(target_stage, int):
                    if skip_next_stage_preprocessing:
                        chat_session.current_step = target_stage + 1
                        logger.info(
                            f"Skipping target stage {target_stage} due to preprocessing, moving to {target_stage + 1}")
                    else:
                        chat_session.current_step = target_stage
                else:
                    chat_session.current_step += 2
            elif skip_next_stage_preprocessing:
                chat_session.current_step += 2
                logger.info(f"Skipping next stage {chat_session.current_step - 1} due to preprocessing")
            else:
                chat_session.current_step += 1

            # Profile auto-fill: the step advance above (including any preprocessing skip) picked the next
            # step. If that step, and possibly the ones after it, are linked to the user's profile and the
            # profile has values for them, they are answered and saved here without asking the user, and
            # current_step moves to the first step that still needs an answer. The code below then sends
            # that step's question exactly as it would have sent the original one.
            #
            # Next-stage preprocessing (handle_response) ran for the step right after the current one. When
            # that step gets auto-filled, the step we actually land on has had no preprocessing, so it is
            # run here. If it says "skip", we move to the next existing step, try auto-fill from there, and
            # run that step's preprocessing too, whether or not anything was filled (e.g. GRADE skipped for a
            # working user, then COURSE_STREAM must also be checked). Every pass moves forward, so the loop
            # always ends.
            #
            # Only logged-in users (non-empty user_details) get here; for guests autofill stays empty and
            # the loop never runs.
            autofill = {"step": chat_session.current_step, "filled_steps": [], "completed": False}
            if user_details:
                autofill = auto_fill_profile_steps(
                    chat_session,
                    company_bot,
                    start_step=chat_session.current_step,
                    user_profile=user_details.get('userProfile'),
                    profile_id=profile_id,
                    language=language,
                )
            auto_filled_steps = []
            # Only entered when something was auto-filled; guests and the normal flow skip it. Each pass
            # either breaks on a step that will be asked, ends the flow, or moves to a later step.
            resolve_landed_step = bool(autofill["filled_steps"])
            while resolve_landed_step:
                if autofill["filled_steps"]:
                    auto_filled_steps.extend(autofill["filled_steps"])
                    # A question rewritten by earlier preprocessing belongs to a step that has now been
                    # auto-filled or skipped, not to the step we will ask, so it must not be reused.
                    modified_bot_question = None

                    if autofill["completed"]:
                        # Every remaining step came from the profile, so there is no question left to send.
                        self._complete_flow_after_autofill(
                            chat_session, autofill["step"], auto_filled_steps, handle_function_call_span,
                            **kwargs
                        )
                        return response

                    chat_session.current_step = autofill["step"]

                preprocess_action, preprocess_question = self._preprocess_step_after_autofill(
                    chat_session, **kwargs
                )
                if preprocess_action == 'modify_question':
                    modified_bot_question = preprocess_question
                if preprocess_action != 'skip':
                    break

                # Preprocessing skips the landed step: move to the next existing step (by order, so gaps such
                # as 2 -> 5 are handled), which may itself be profile-linked. If the skipped step was the last
                # one, the flow is over: stay on it and end the flow the same way as a full auto-fill.
                next_step = CompanyStateMachine.objects.filter(
                    company_bot=company_bot, step__gt=chat_session.current_step
                ).order_by('step').values_list('step', flat=True).first()
                if next_step is None:
                    self._complete_flow_after_autofill(
                        chat_session, chat_session.current_step, auto_filled_steps, handle_function_call_span,
                        **kwargs
                    )
                    return response
                chat_session.current_step = next_step
                autofill = auto_fill_profile_steps(
                    chat_session,
                    company_bot,
                    start_step=chat_session.current_step,
                    user_profile=user_details.get('userProfile'),
                    profile_id=profile_id,
                    language=language,
                )
                # Next pass runs the landed step's preprocessing even when nothing was filled here.

            # Compare against the highest step number, not the number of steps: with gaps (e.g. 1, 2, 5, 6)
            # auto-fill can land on 5, which is >= the count (4) but not the last step. For steps 1..N the
            # two are equal, so contiguous bots behave as before.
            last_step = CompanyStateMachine.objects.filter(company_bot=company_bot).aggregate(
                last_step=Max('step')
            )['last_step']
            if last_step is not None and chat_session.current_step >= last_step:
                chat_session.session_status = ChatStatus.COMPLETED
            chat_session.save()

            state_machine = CompanyStateMachine.objects.filter(
                company_bot=company_bot, step=chat_session.current_step
            ).first()
            if not state_machine:
                handle_function_call_span.update(output={"no_next_state_machine": True})
                return None

            if modified_bot_question:
                bot_question = modified_bot_question
                logger.info(f"Using modified bot_question from preprocessing: {bot_question[:100]}")
            else:
                bot_question = state_machine.bot_question

            is_non_llm = False
            if hasattr(state_machine, 'operation_type'):
                from chatbot.models.enums import OperationTypeChoices
                if state_machine.operation_type == OperationTypeChoices.NON_LLM:
                    is_non_llm = True
                    logger.info(f"State {state_machine.name} is NON_LLM, using bot_question from DB")

            chat_status = self.get_chat_status(state_machine=state_machine, company_bot=company_bot)

            print("sending bot_question: ", bot_question)
            translated_message = self.translate_message(
              message=bot_question, channel_name=channel_name, step_number=chat_session.current_step,
              language=language, company_bot=company_bot, state_machine=state_machine
            )

            other_params = {'function_call_response': response}
            if is_non_llm:
                other_params.update({'message_type': 'question', 'operation_type': 'non_llm', 'source': 'database'})
            print(f"DEBUG: Saving function call response in other_params: {response}")
            stage = state_machine.name if state_machine else None
            self.save_message(
                session_id=session_id, profile_id=profile_id, message=bot_question, chunks=chunks,
                status=chat_status, translated_message=translated_message, stage=stage,
                other_params=other_params
            )

            handle_function_call_span.update(output={
                "new_step": chat_session.current_step,
                "bot_question": bot_question,
                "session_status": chat_session.session_status,
                "auto_filled_steps": auto_filled_steps,
            })
            return response

    def _complete_flow_after_autofill(self, chat_session, last_step, auto_filled_steps, span, **kwargs):
        """
        End the flow after profile auto-fill left no question to ask (every remaining step was auto-filled,
        or preprocessing skipped the last one). Keeps current_step on the last real step and pushes today's
        end-of-flow message (finish_reason "stop", source "bot") with an empty text. Sending nothing would
        leave the frontend waiting, as it only ends the flow when it receives this message.
        translate_and_send_message passes an empty message straight through untranslated.
        """
        chat_session.current_step = last_step
        chat_session.session_status = ChatStatus.COMPLETED
        chat_session.save()
        self.translate_message(
            message="", channel_name=kwargs['channel_name'], step_number=chat_session.current_step,
            language=kwargs['language'], company_bot=kwargs['company_bot']
        )
        span.update(output={
            "new_step": chat_session.current_step,
            "auto_filled_steps": auto_filled_steps,
            "session_status": chat_session.session_status,
        })

    def _preprocess_step_after_autofill(self, chat_session, **kwargs):
        """
        Run the preprocessing configured on the step reached after a profile auto-fill.

        Mirrors the next-stage preprocessing in BaseResponseHandler.handle_response, which only covers the
        step straight after the current one. Returns (action, modified_bot_question): action is
        'skip', 'modify_question' or 'continue'. Any failure is logged and treated as 'continue', so the
        question is still asked. `kwargs` are the handler kwargs (company_bot, messages, ...), passed on to
        the preprocessor exactly as handle_response does, except for `messages` (see below).
        """
        company_bot = kwargs['company_bot']
        state_machine = CompanyStateMachine.objects.filter(
            company_bot=company_bot, step=chat_session.current_step
        ).first()
        if not state_machine:
            return 'continue', None

        # kwargs['messages'] was built by the orchestrator at the start of the request, before auto-fill
        # saved its question/answer rows, and the preprocessors read only that list (they never query the
        # session). Rebuild it from the session history with the same builder the orchestrator uses, so a
        # skip / modify decision can depend on an auto-filled answer (e.g. role = HM). Only done when the
        # step actually has preprocessing, so other steps cost no extra queries; on any error the original
        # list is used and preprocessing still runs.
        preprocess_kwargs = kwargs
        if state_machine.preprocess_type != PreProcessType.NONE:
            try:
                company_chats = CompanyChat.objects.filter(session=kwargs['session_id']).order_by('created_at')
                profile = Profile.objects.filter(id=kwargs.get('profile_id')).first()
                messages = MessageHandler.prepare_messages(
                    company_bot=company_bot, company_chats=company_chats, intro_mssg=kwargs.get('intro_mssg'),
                    other_info=BaseChatService.get_user_profile_info(profile=profile)
                )
                preprocess_kwargs = {**kwargs, 'messages': messages}
            except Exception as e:
                logger.error(f"Could not refresh messages after profile auto-fill for step {state_machine.step}: {e}")

        try:
            result = self.preprocessing_service.execute_preprocessing(
                state_machine, kwargs.get('system_prompt', []), **preprocess_kwargs
            )
        except Exception as e:
            logger.error(f"Preprocessing after profile auto-fill failed for step {state_machine.step}: {e}")
            return 'continue', None
        action = result.get('action', 'continue')
        if action == 'modify_question':
            return action, result.get('modified_bot_question')
        return action, None

    def _handle_regular_response(self, response, chat_session, company_bot,
                                 session_id, channel_name, language, profile_id,
                                 chunks, current_step, reason=None, response_meta=None,
                                 streaming_completed=False, **kwargs):
        # Span: saving and sending the bot's plain-text reply for this turn.
        with langfuse.start_as_current_observation(
            as_type="span",
            name="handle_regular_response",
            input={"response_preview": str(response)[:300], "current_step": current_step, "reason": reason},
        ) as handle_regular_response_span:
            state_machine = CompanyStateMachine.objects.filter(
                company_bot=company_bot, step=chat_session.current_step
            ).first()
            extra_content = None

            print("[_handle_regular_response] Response: ", response)

            response, extra_content = self._handle_response_extra_content(
                response=response, company_bot=company_bot
            )

            if streaming_completed:
                print("Streaming already completed - skipping duplicate processing")
                logger.info("Streaming already completed - skipping duplicate processing")
                handle_regular_response_span.update(output={"skipped": "streaming_already_completed"})
                return None

            translated_message = self.translate_message(
                message=response, channel_name=channel_name, step_number=current_step,
                language=language, company_bot=company_bot, extra_content=extra_content
            )

            other_params = dict(response_meta) if isinstance(response_meta, dict) else {}
            if reason:
                other_params['reason'] = reason
                print(f"DEBUG: Adding reason to other_params: {reason}")

            stage = state_machine.name if state_machine else None
            if response and str(response).strip():
                message_to_save = response
            elif extra_content and extra_content.get("query") and str(extra_content.get("query")).strip():
                message_to_save = extra_content["query"]
            else:
                message_to_save = "Understood."

            self.save_message(
                session_id=session_id, profile_id=profile_id, message=message_to_save, chunks=chunks,
                status=ChatStatus.IN_PROGRESS, translated_message=translated_message, stage=stage,
                other_params=other_params if other_params else None
            )

            handle_regular_response_span.update(output={"message_saved": message_to_save[:300], "stage": stage})
            return response

    def _handle_response_extra_content(self, response, company_bot):
        extra_content = None
        if company_bot.bot_type == CompanyBotTypeChoices.SIMPLE:
            if company_bot.provider == LLMProvider.BEDROCK_CONVERSE:
                if response and isinstance(response, dict):
                    extracted_data = response.pop("parameters", response.pop("input", None))
                    if extracted_data and isinstance(extracted_data, dict):
                        response.clear()
                        response.update(extracted_data)

        print("Updated response post clean: ", response)
        logger.info(f"Updated response post clean: {response}")
        if response and isinstance(response, dict):
            query = response.get("query", "")
            extra_content = {
                "query": query,
                "should_move_forward": response.get("should_move_forward", 'no'),
                "validation": response.get("validation", "")
            }
            import json_repair
            tag_context = company_bot.tag_context
            if tag_context:
                tag_context = json_repair.repair_json(tag_context, return_objects=True)

            message = response.get("message", "")
            validation = response.get("validation")

            if response.get("should_move_forward") == 'yes':
                message = ''
            elif tag_context and validation:
                message = tag_context.get(validation, message)

            response = message

        return response, extra_content

    def _handle_freeflow_function_call(self, response, chat_session, chunks, **kwargs):
        # Span: handling a FREE_FLOW bot's function call (e.g. generating and uploading a downloadable file).
        with langfuse.start_as_current_observation(
            as_type="span",
            name="handle_freeflow_function_call",
            input={"function_name": response.get('function_call', {}).get('name')},
        ) as freeflow_function_call_span:
            company_bot = kwargs['company_bot']
            session_id = kwargs['session_id']
            channel_name = kwargs['channel_name']
            language = kwargs['language']
            profile_id = kwargs['profile_id']

            logger.info(f"Processing FREE_FLOW function call for session {session_id}")
            print(f"DEBUG: _handle_freeflow_function_call called with response: {response}")

            function_call_data = response.get('function_call', {})
            function_name = function_call_data.get('name')
            arguments_str = function_call_data.get('arguments', '{}')

            if isinstance(arguments_str, str):
                try:
                    arguments = json.loads(arguments_str)
                except:
                    import json_repair
                    arguments = json_repair.repair_json(arguments_str, return_objects=True)
            else:
                arguments = arguments_str

            logger.info(f"Function: {function_name}, Arguments: {arguments}")
            print(f"DEBUG: Function: {function_name}, Arguments: {arguments}")

            if function_name == 'download_file':
                filename = arguments.get('filename', 'download.pdf')
                content_type = arguments.get('content_type', 'pdf')

                file_search_content = response.get('content', '')
                extra_content_data = response.get('extra_content', {})
                sources = extra_content_data.get('sources', [])
                content_from_args = arguments.get('content', '')

                logger.info(f"Download request - filename: {filename}, type: {content_type}")
                logger.info(f"Available sources: {len(sources)}")
                logger.info(f"📄 File search content length: {len(file_search_content)} chars")
                logger.info(f"📝 Content from function args: {len(content_from_args)} chars")
                logger.info(f"🎯 Function call detected: {function_name}")

                file_result = create_and_upload_file(
                    content=content_from_args, filename=filename,
                    company_bot_id=company_bot.id, session_id=session_id
                )

                file_url = None
                if file_result.get('success'):
                    file_url = file_result.get('media_url')
                    logger.info(f"✅ File uploaded successfully: {file_url}")
                    print(f"DEBUG: File uploaded successfully: {file_url}")
                else:
                    logger.error(f"❌ File upload failed: {file_result.get('error')}")
                    print(f"DEBUG: File upload failed: {file_result.get('error')}")

                bot_message = arguments.get(
                    "bot_message", f"Your file '{filename}' is ready. You can download it below."
                )

                logger.info(f"Sending download acknowledgment with {len(bot_message)} chars")
                logger.info(f"Function call detected internally: {function_name} with args: {arguments.keys()}")
                logger.info(f"File search content available: {len(response.get('content', ''))} chars")

                extra_content_to_send = {}
                if sources:
                    extra_content_to_send['sources'] = sources
                if file_url:
                    extra_content_to_send['file_url'] = file_url
                    logger.info(f"📎 Adding file_url to extra_content: {file_url}")

                translated_message = translate_and_send_message(
                    accumulated_message=bot_message, current_channel_name=channel_name,
                    current_step_number=chat_session.current_step, finish_reason="stop",
                    route=language, company_bot=company_bot,
                    extra_content=extra_content_to_send if extra_content_to_send else None
                )

                save_in_company_db(
                    session_id=session_id, profile_id=profile_id, initiated_by='AI',
                    message=bot_message, chunks=None, status=ChatStatus.IN_PROGRESS,
                    translated_message=translated_message, stage=None,
                    other_params={
                        'function_call': function_name, 'arguments': arguments,
                        'file_search_content': response.get('content', ''),
                        'sources': response.get('extra_content', {}).get('sources', []),
                        'file_url': file_url, 'file_result': file_result
                    }
                )

                freeflow_function_call_span.update(output={"file_upload_success": file_result.get('success'), "file_url": file_url})
                return bot_message
            else:
                logger.warning(f"Unknown function call: {function_name}")
                freeflow_function_call_span.update(output={"error": "unknown_function_call"}, level="ERROR")
                return self.default_error_message