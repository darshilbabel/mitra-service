"""
Re-(translate/transliterate) stored chats for given state-machine stage(s) (all stages
when --statemachine is omitted), then regenerate
the affected Story/StoryTranslation in place via create_story_object
(--report-version 1, default) or generate_story (--report-version 2).

Usage
-----
    python manage.py regenerate_translate_messages \
        --statemachine INTRODUCTION,ORGANIZATION \
        --route /shikshalokam_chaupal \
        --timestamp-from "2026-06-01" --timestamp-to "2026-06-30 23:59"

    # Preview only
    python manage.py regenerate_translate_messages \
        --statemachine INTRODUCTION --dry-run

    # Use the v2 generator (generate_story)
    python manage.py regenerate_translate_messages \
        --statemachine INTRODUCTION --report-version 2

See --help for the full argument list.

CSV output
----------
Every run writes two CSVs into --output-dir (default
./translation_report_<YYYYmmdd_HHMMSS>), one row per item, written to disk every
200 rows and on exit (also on exception), so at most 199 rows are held in memory:

    chats.csv    -- chat_id,session,status,error   (updated / failed / skipped / dry_run)
    reports.csv  -- story_id,session,status,error  (success / failed / skipped / dry_run)

error holds the failure/skip reason (exception str, generator error_msg,
provider status, guard reason); blank on success. story_id is blank unless
generation succeeded.

Regenerate-in-place safety
--------------------------
Step 2 never deletes the Story. It calls the report generator
(create_story_object / generate_story) directly, OUTSIDE any transaction --
both do LLM round trips + their own DB writes and must not hold a
connection/locks open for minutes. The flow savers look up the existing
Story by session and update it, StoryTranslation is updated via
get_or_create / existing-row reuse, and the PDF StoryMedia via
update_or_create. The Story keeps its PK, so StoryMedia (+ S3 files),
StoryTag and Project.story links stay attached.

Only sessions with session_status=COMPLETED get a report regenerated (the
generators mark the session COMPLETED as a side effect); in-progress sessions
are skipped in step 2 but still get their chats re-converted in step 1.

If generation fails (error_msg, or a raised exception -- a raise aborts the
retry loop immediately) after MAX_REPORT_ATTEMPTS, the existing report is
left as-is (possibly partially updated, if a saver failed mid-way).
"""

import csv
import logging
import os
from collections import namedtuple
from datetime import datetime, time
from functools import lru_cache

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.utils import timezone

from chatbot.models import (
    ChatSession,
    ChatStatus,
    ChatType,
    CompanyBot,
    CompanyChat,
    Flow,
    SessionFlowName,
    Voice,
    VoiceType,
)
from chatbot.models.base_models import CompanyStateMachine
from chatbot.models.enums import TextConversionType
from chatbot.utils.audio_provider_utils import text_translate_provider
from chatbot.utils.story_utils.story_utils import (
    create_story_object,
    generate_story,
    get_story_company_bot,
)
from chatbot.utils.transliterate_utils import (
    get_transliteration_output,
    transliterate_text,
)

logger = logging.getLogger("django")

# shikshalokam_chaupal reports are generated with the GuestDiscussion flow.
SESSION_TYPE_TO_FLOW = {
    ChatType.shikshaChaupal.value: SessionFlowName.GuestDiscussion.value,
}

DateArg = namedtuple("DateArg", ["value", "has_time"])

CHAT_CSV_FIELDS = ["chat_id", "session", "status", "error"]
REPORT_CSV_FIELDS = ["story_id", "session", "status", "error"]
CSV_BATCH_SIZE = 200


class BatchedCsvWriter:
    """Append rows to a CSV, buffering at most `batch_size` rows in memory.
    Buffer is written + flushed to disk each time it fills, and on close()."""

    def __init__(self, path, fieldnames, batch_size=CSV_BATCH_SIZE):
        self._fh = open(path, "w", newline="", encoding="utf-8")
        self._writer = csv.DictWriter(
            self._fh, fieldnames=fieldnames, extrasaction="raise"
        )
        self._writer.writeheader()
        self._fh.flush()
        self._batch_size = batch_size
        self._buffer = []

    def add(self, row):
        self._buffer.append(row)
        if len(self._buffer) >= self._batch_size:
            self.flush()

    def flush(self):
        if self._buffer:
            self._writer.writerows(self._buffer)
            self._buffer.clear()
        self._fh.flush()

    def close(self):
        try:
            self.flush()
        finally:
            self._fh.close()


def parse_date_arg(raw):
    """Accept 'YYYY-MM-DD' or 'YYYY-MM-DD HH:MM[:SS]' and remember which."""
    raw = raw.strip()
    for fmt in (
        "%Y-%m-%d %H:%M:%S",
        "%Y-%m-%d %H:%M",
        "%Y-%m-%dT%H:%M:%S",
        "%Y-%m-%dT%H:%M",
    ):
        try:
            return DateArg(datetime.strptime(raw, fmt), True)
        except ValueError:
            continue
    try:
        return DateArg(datetime.strptime(raw, "%Y-%m-%d"), False)
    except ValueError:
        raise CommandError(f"Use 'YYYY-MM-DD' or 'YYYY-MM-DD HH:MM[:SS]', got '{raw}'")


def _make_aware(dt):
    if getattr(settings, "USE_TZ", False) and timezone.is_naive(dt):
        return timezone.make_aware(dt, timezone.get_current_timezone())
    return dt


def _created_at_range(date_from, date_to):
    f = {}
    if date_from is not None:
        start = (
            date_from.value
            if date_from.has_time
            else datetime.combine(date_from.value.date(), time.min)
        )
        f["created_at__gte"] = _make_aware(start)
    if date_to is not None:
        end = (
            date_to.value
            if date_to.has_time
            else datetime.combine(date_to.value.date(), time.max)
        )
        f["created_at__lte"] = _make_aware(end)
    return f


class Command(BaseCommand):
    help = (
        "Re-translate/transliterate stored chats (per stage text_conversion_type) "
        "for given state-machine stages (all stages if --statemachine omitted), then "
        "regenerate the affected reports in place."
    )

    MAX_REPORT_ATTEMPTS = 3

    def add_arguments(self, parser):
        parser.add_argument("--timestamp-from", type=str, default=None)
        parser.add_argument("--timestamp-to", type=str, default=None)
        parser.add_argument("--session-type", type=str, default=None)
        parser.add_argument("--session", type=str, default=None)
        parser.add_argument("--statemachine", type=str, default=None)
        parser.add_argument("--route", type=str, default="/shikshalokam_chaupal")
        parser.add_argument("--flow", type=str, default=None)
        parser.add_argument("--report-version", type=int, choices=[1, 2], default=1)
        parser.add_argument("--bot-profile-id", type=int, default=1)
        parser.add_argument("--skip-text-conversion", action="store_true")
        parser.add_argument("--skip-report", action="store_true")
        parser.add_argument("--limit", type=int, default=100)
        parser.add_argument("--dry-run", action="store_true")
        parser.add_argument(
            "--output-dir",
            type=str,
            default=None,
            help="Dir for chats.csv / reports.csv (default: ./translation_report_<YYYYmmdd_HHMMSS>).",
        )

    # ------------------------------------------------------------------ #
    def _open_csv_writers(self, output_dir):
        os.makedirs(output_dir, exist_ok=True)
        self._chat_csv = BatchedCsvWriter(
            os.path.join(output_dir, "chats.csv"), CHAT_CSV_FIELDS
        )
        self._report_csv = BatchedCsvWriter(
            os.path.join(output_dir, "reports.csv"), REPORT_CSV_FIELDS
        )

    def _close_csv_writers(self):
        for w in (getattr(self, "_chat_csv", None), getattr(self, "_report_csv", None)):
            if w is not None:
                w.close()

    def _log_chat(self, **row):
        self._chat_csv.add(row)

    def _log_report(self, **row):
        self._report_csv.add(row)

    # ------------------------------------------------------------------ #
    def handle(self, *args, **opts):
        opts["output_dir"] = (
            opts["output_dir"] or f"translation_report_{datetime.now():%Y%m%d_%H%M%S}"
        )
        self._open_csv_writers(opts["output_dir"])
        try:
            self._handle(**opts)
        finally:
            self._close_csv_writers()

    def _handle(self, **opts):
        output_dir = opts["output_dir"]
        # Empty list = no stage filter (all stages).
        stages = [
            s.strip() for s in (opts["statemachine"] or "").split(",") if s.strip()
        ]

        date_from = (
            parse_date_arg(opts["timestamp_from"]) if opts["timestamp_from"] else None
        )
        date_to = parse_date_arg(opts["timestamp_to"]) if opts["timestamp_to"] else None

        session_types = [
            s.strip() for s in (opts["session_type"] or "").split(",") if s.strip()
        ]
        session_ids = [
            s.strip() for s in (opts["session"] or "").split(",") if s.strip()
        ]
        routes = [r.strip() for r in (opts["route"] or "").split(",") if r.strip()]
        if not routes:
            raise CommandError("--route must list at least one bot route.")

        self.flow_override = opts["flow"]
        self.bot_profile_id = opts["bot_profile_id"]
        self.report_version = opts["report_version"]
        self.entry_label, self.entry_fn = (
            ("v1", create_story_object)
            if self.report_version == 1
            else ("v2", generate_story)
        )
        self._story_voice_cache = {}
        self._flow_row_cache = {}
        skip_text_conversion = opts["skip_text_conversion"]
        skip_report = opts["skip_report"]
        limit = opts["limit"]
        dry_run = opts["dry_run"]

        logger.info(
            "[regen] START routes=%s stages=%s from=%s to=%s session_types=%s sessions=%s "
            "skip_text_conversion=%s skip_report=%s limit=%s dry_run=%s bot_profile_id=%s report_version=%s "
            "output_dir=%s",
            routes,
            stages or "ALL",
            opts["timestamp_from"],
            opts["timestamp_to"],
            session_types or "ANY",
            session_ids or "ANY",
            skip_text_conversion,
            skip_report,
            limit,
            dry_run,
            self.bot_profile_id,
            self.report_version,
            os.path.abspath(output_dir),
        )
        self.stdout.write(f"CSV output dir: {os.path.abspath(output_dir)}")

        g_affected = g_r_success = g_r_failed = 0
        for route in routes:
            self.stdout.write(self.style.MIGRATE_HEADING(f"\n### route {route}"))
            affected, r_success, r_failed = self._process_route(
                route=route,
                stages=stages,
                date_from=date_from,
                date_to=date_to,
                session_types=session_types,
                session_ids=session_ids,
                skip_text_conversion=skip_text_conversion,
                skip_report=skip_report,
                limit=limit,
                dry_run=dry_run,
            )
            g_affected += affected
            g_r_success += r_success
            g_r_failed += r_failed

        self._summary(g_affected, g_r_success, g_r_failed, dry_run)
        self.stdout.write(f"CSV report: {os.path.abspath(output_dir)}")

    # ------------------------------------------------------------------ #
    def _process_route(
        self,
        route,
        stages,
        date_from,
        date_to,
        session_types,
        session_ids,
        skip_text_conversion,
        skip_report,
        limit,
        dry_run,
    ):
        """Scope + Step 1 + Step 2 for a single bot route. Returns
        (affected_sessions, reports_success, reports_failed)."""
        logger.info("[regen] route=%s scoping sessions", route)
        company_bot = CompanyBot.objects.filter(route=route).first()
        if not company_bot:
            self.stdout.write(
                self.style.ERROR(f"CompanyBot route='{route}' not found, skipping.")
            )
            logger.error("[regen] route=%s CompanyBot not found, skipping route", route)
            return 0, 0, 0

        if session_ids:
            sessions_qs = ChatSession.objects.filter(session__in=session_ids).exclude(
                language="en"
            )
        else:
            sessions_qs = ChatSession.objects.filter(company_bot=company_bot).exclude(
                language="en"
            )
        if session_types:
            sessions_qs = sessions_qs.filter(session_type__in=session_types)
        sessions_qs = sessions_qs.order_by("created_at")
        if limit and limit > 0:
            sessions_qs = sessions_qs[:limit]

        session_language = {s.session: s.language for s in sessions_qs}

        if not session_language:
            self.stdout.write(
                self.style.WARNING("  No matching non-English sessions for this route.")
            )
            logger.warning(
                "[regen] route=%s no non-English sessions (session_types=%s sessions=%s)",
                route,
                session_types or "ANY",
                session_ids or "ANY",
            )
            return 0, 0, 0

        chat_filter = {
            "session__in": list(session_language.keys()),
            "translated_message__isnull": False,
        }
        if stages:
            chat_filter["stage__in"] = stages
        chat_filter.update(_created_at_range(date_from, date_to))
        chats = (
            CompanyChat.objects.filter(**chat_filter)
            .exclude(sender_id=self.bot_profile_id)
            .order_by("created_at")
        )

        self.stdout.write(
            f"  Scope: session_type={session_types or 'ANY'}, "
            f"session={session_ids or 'ANY'}, stages={stages or 'ALL'}, "
            f"sessions matched={len(session_language)}, chats matched={chats.count()}"
        )
        logger.info(
            "[regen] route=%s scoped sessions=%d chats_matched=%d stages=%s",
            route,
            len(session_language),
            chats.count(),
            stages or "ALL",
        )

        voice_cache = {}

        @lru_cache(10)
        def get_voice(lang, company_bot_id, stage_name):
            """Returns (voice, conversion_type) for the chat's stage config.
            Missing stage falls back to TRANSLATE (TextToText voice).
            voice is None when no matching Voice exists."""
            state_machine = CompanyStateMachine.objects.filter(
                company_bot_id=company_bot_id, name=stage_name
            ).first()

            conversion_type = (
                state_machine.text_conversion_type
                if state_machine
                else TextConversionType.TRANSLATE
            )
            voice_type = VoiceType.Transliterate
            if conversion_type == TextConversionType.TRANSLATE:
                voice_type = VoiceType.TextToText

            voice_key = f"{company_bot_id}_{lang}_{voice_type}"
            if voice_key not in voice_cache:
                voice_cache[voice_key] = Voice.objects.filter(
                    company_bot_id=company_bot_id, type=voice_type, language=lang
                ).first()
            return voice_cache[voice_key], conversion_type

        def convert(message, lang, voice_provider, conversion_type):
            """Mirror the live pipeline (async_consumer.translate_message):
            TRANSLATE -> text_translate_provider, else transliterate_text.
            Returns (output_or_None, raw_response)."""
            if conversion_type == TextConversionType.TRANSLATE:
                response = text_translate_provider(
                    message_body=message,
                    target_language="en",
                    source_language=lang,
                    voice_provider=voice_provider,
                )
                if (
                    response
                    and response.get("status") == 200
                    and response.get("content")
                ):
                    return response.get("content"), response
                return None, response

            response = transliterate_text(
                source_language=lang,
                target_language="en",
                message_body=message,
                is_sentence=True,
                voice_provider=voice_provider,
            )
            # transliterate_text returns status 500 with original text (exception) or
            # "No provider found!" as content on failure; reject before normalizing.
            if not response or response.get("status") != 200:
                return None, response
            return get_transliteration_output(response), response

        # ============ STEP 1: re-convert (translate/transliterate) ============ #
        affected_sessions = set()
        t_success = t_failed = t_skipped = 0

        if skip_text_conversion:
            affected_sessions = {c.session for c in chats.only("session")}
            self.stdout.write("  Step 1 skipped (--skip-text-conversion).")
        else:
            for chat in chats.iterator():
                lang = session_language.get(chat.session)

                def log_chat(status, error=""):
                    self._log_chat(
                        chat_id=chat.id,
                        session=chat.session,
                        status=status,
                        error=error,
                    )

                if not lang:
                    log_chat("skipped", "no language on ChatSession")
                    t_skipped += 1
                    logger.warning(
                        "[regen] step1 chat_id=%s session=%s skipped: no language on ChatSession",
                        chat.id,
                        chat.session,
                    )
                    continue

                chat_session: ChatSession = ChatSession.objects.filter(
                    session=chat.session
                ).first()
                chat_stage = chat.stage

                if not chat_session:
                    self.stdout.write(
                        self.style.WARNING(
                            f"  ChatSession '{chat.session}' missing, skipping chat {chat.id}"
                        )
                    )
                    log_chat("failed", "ChatSession row missing")
                    t_failed += 1
                    logger.error(
                        "[regen] step1 chat_id=%s session=%s stage=%s FAILED: ChatSession row missing",
                        chat.id,
                        chat.session,
                        chat_stage,
                    )
                    continue

                voice_provider, conversion_type = get_voice(
                    lang,
                    company_bot_id=chat_session.company_bot_id,
                    stage_name=chat.stage,
                )
                if not voice_provider:
                    reason = f"no Voice for {conversion_type} language='{lang}' on bot {chat_session.company_bot_id}"
                    self.stdout.write(
                        self.style.WARNING(f"  Skipping chat {chat.id}: {reason}")
                    )
                    log_chat("failed", reason)
                    t_failed += 1
                    logger.error(
                        "[regen] step1 chat_id=%s session=%s lang=%s stage=%s route=%s FAILED: %s",
                        chat.id,
                        chat.session,
                        lang,
                        chat.stage,
                        route,
                        reason,
                    )
                    continue

                if dry_run:
                    log_chat("dry_run")
                    affected_sessions.add(chat.session)
                    t_success += 1
                    continue

                output, response = convert(
                    chat.message, lang, voice_provider, conversion_type
                )
                # No chat bodies / raw provider responses in logs -- ids + outcome only.
                response_status = (
                    response.get("status") if isinstance(response, dict) else None
                )
                logger.info(
                    "[regen] step1 chat_id=%s session=%s lang=%s stage=%s conversion=%s outcome=%s",
                    chat.id,
                    chat.session,
                    lang,
                    chat.stage,
                    conversion_type,
                    "converted" if output else "empty_output",
                )
                if output:
                    chat.translated_message = output
                    # Both writes together: chat row + its ChatSession.updated_at
                    # (session is unique; auto_now bumps updated_at on save).
                    with transaction.atomic():
                        chat.save(update_fields=["translated_message"])
                        chat_session.save(update_fields=["updated_at"])
                    log_chat("updated")
                    affected_sessions.add(chat.session)
                    t_success += 1
                else:
                    self.stdout.write(
                        self.style.ERROR(
                            f"  {conversion_type} failed for chat {chat.id}: provider status={response_status}"
                        )
                    )
                    log_chat(
                        "failed",
                        f"{conversion_type} empty output, provider_status={response_status}",
                    )
                    t_failed += 1
                    logger.error(
                        "[regen] step1 chat_id=%s session=%s lang=%s conversion=%s FAILED: "
                        "empty output, provider_status=%s",
                        chat.id,
                        chat.session,
                        lang,
                        conversion_type,
                        response_status,
                    )

            self.stdout.write(
                f"  Step 1 (re-convert): success={t_success}, failed={t_failed}, skipped={t_skipped}"
            )
            logger.info(
                "[regen] step1 route=%s done success=%d failed=%d skipped=%d affected_sessions=%d",
                route,
                t_success,
                t_failed,
                t_skipped,
                len(affected_sessions),
            )

        # =========================== STEP 2: regenerate in place ============= #
        if skip_report:
            self.stdout.write("  Step 2 skipped (--skip-report).")
            return len(affected_sessions), 0, 0

        r_success = r_failed = 0
        for session in sorted(affected_sessions):
            ok = self._regenerate_session(session, dry_run)
            if ok:
                r_success += 1
            else:
                r_failed += 1

        return len(affected_sessions), r_success, r_failed

    # ------------------------------------------------------------------ #
    def _resolve_flow(self, chat_session):
        if self.flow_override:
            return self.flow_override
        st = chat_session.session_type
        return SESSION_TYPE_TO_FLOW.get(st, st)

    def _flow_row(self, flow):
        """Active Flow row with a story_bot for `flow`, needed only for --report-version 2."""
        if flow not in self._flow_row_cache:
            self._flow_row_cache[flow] = (
                Flow.objects.filter(
                    flow_route=flow, active=True, story_bot__isnull=False
                )
                .select_related("story_bot")
                .first()
            )
        return self._flow_row_cache[flow]

    def _story_bot_can_transliterate(self, flow, language, flow_row):
        """True when the story bot for `flow` has a Transliterate Voice for `language`.

        save_story() builds the English Story.other_params by transliterating the
        LLM output via a Voice on the story bot; with no Voice it silently keeps
        the original script and dashboards reading other_params stop matching.
        """
        if language == "en":
            return True
        key = (self.entry_label, flow, language)
        if key not in self._story_voice_cache:
            try:
                if self.entry_label == "v2":
                    story_bot = flow_row.story_bot
                else:
                    story_bot, _ = get_story_company_bot(profile=None, flow=flow)
                self._story_voice_cache[key] = Voice.objects.filter(
                    company_bot=story_bot,
                    type=VoiceType.Transliterate,
                    language=language,
                ).exists()
            except Exception as exc:  # noqa: BLE001
                self.stdout.write(
                    self.style.WARNING(
                        f"  Could not resolve story bot for flow='{flow}': {exc}"
                    )
                )
                logger.error(
                    "[regen] could not resolve story bot for flow=%s: %s",
                    flow,
                    exc,
                    exc_info=True,
                )
                self._story_voice_cache[key] = False
        return self._story_voice_cache[key]

    def _regenerate_session(self, session, dry_run):
        """Guard, then regenerate the report for one session in place.
        Returns True on success, False on failure/skip."""

        def log_report(status, story_id="", error=""):
            self._log_report(
                story_id=story_id, session=session, status=status, error=error
            )

        chat_session = ChatSession.objects.filter(session=session).first()
        if not chat_session:
            self.stdout.write(
                self.style.WARNING(f"  ChatSession '{session}' missing, skip.")
            )
            logger.error(
                "[regen] step2 session=%s FAILED: ChatSession row missing", session
            )
            log_report("failed", error="ChatSession row missing")
            return False

        # Generators set session_status=COMPLETED as a side effect; never run
        # them on an in-progress session (Step 1 chat conversion still applies).
        if chat_session.session_status != ChatStatus.COMPLETED:
            self.stdout.write(
                self.style.WARNING(
                    f"  Skipping session={session}: session_status={chat_session.session_status}, not COMPLETED."
                )
            )
            logger.warning(
                "[regen] step2 session=%s SKIPPED: session_status=%s not COMPLETED",
                session,
                chat_session.session_status,
            )
            log_report(
                "skipped",
                error=f"session_status={chat_session.session_status} not COMPLETED",
            )
            return False

        profile_id = chat_session.profile_id
        language = chat_session.language or "en"
        flow = self._resolve_flow(chat_session)
        flow_row = self._flow_row(flow) if self.entry_label == "v2" else None

        logger.info(
            "[regen] step2 session=%s profile_id=%s flow=%s language=%s entrypoint=%s",
            session,
            profile_id,
            flow,
            language,
            self.entry_label,
        )

        # ---- Guards run BEFORE generation, so a session that can't be safely
        # regenerated is skipped untouched. ----------------------------------
        if self.entry_label == "v2" and not flow_row:
            self.stdout.write(
                self.style.ERROR(
                    f"  Skipping session={session}: no active Flow row with a story_bot for flow='{flow}'."
                )
            )
            logger.error(
                "[regen] step2 session=%s flow=%s SKIPPED: no active Flow row with story_bot",
                session,
                flow,
            )
            log_report("skipped", error="no active Flow row with story_bot")
            return False

        if not profile_id:
            self.stdout.write(
                self.style.ERROR(
                    f"  Skipping session={session}: v2 regeneration needs a profile, but profile_id is empty."
                )
            )
            logger.error(
                "[regen] step2 session=%s flow=%s SKIPPED: v2 requires profile_id",
                session,
                flow,
            )
            log_report("skipped", error="profile_id empty")
            return False

        if not self._story_bot_can_transliterate(flow, language, flow_row):
            self.stdout.write(
                self.style.ERROR(
                    f"  Skipping session={session}: no Transliterate Voice for language='{language}' "
                    f"on the story bot of flow='{flow}'."
                )
            )
            logger.error(
                "[regen] step2 session=%s flow=%s language=%s SKIPPED: no Transliterate Voice on story bot",
                session,
                flow,
                language,
            )
            log_report("skipped", error="no Transliterate Voice on story bot")
            return False

        if dry_run:
            self.stdout.write(
                f"  [dry-run] would regenerate in place "
                f"session={session} flow={flow} language={language} entrypoint={self.entry_label}"
            )
            log_report("dry_run")
            return True

        # ---- Call the generator outside any transaction (LLM round trips must
        # not hold a DB connection/locks open). Savers update the existing
        # Story in place -- no delete, so media/tags/links are preserved. ----
        fatal_exc = None
        error_msg = error_type = None
        for attempt in range(1, self.MAX_REPORT_ATTEMPTS + 1):
            try:
                story_id, _content, error_msg, error_type = self.entry_fn(
                    profile_id=profile_id,
                    session=session,
                    access_token=None,
                    flow=flow,
                    language=language,
                )
            except Exception as exc:  # noqa: BLE001
                logger.error(
                    "[regen] step2 session=%s profile_id=%s flow=%s language=%s entrypoint=%s "
                    "attempt=%s/%s RAISED (fatal, no further retries): %s",
                    session,
                    profile_id,
                    flow,
                    language,
                    self.entry_label,
                    attempt,
                    self.MAX_REPORT_ATTEMPTS,
                    exc,
                    exc_info=True,
                )
                fatal_exc = exc
                break

            if not error_msg:
                self.stdout.write(
                    self.style.SUCCESS(
                        f"  Report regenerated session={session} story_id={story_id} "
                        f"({self.entry_label}, attempt {attempt})"
                    )
                )
                logger.info(
                    "[regen] step2 session=%s regenerated story_id=%s flow=%s language=%s "
                    "entrypoint=%s attempt=%s",
                    session,
                    story_id,
                    flow,
                    language,
                    self.entry_label,
                    attempt,
                )
                log_report("success", story_id=story_id)
                return True

            logger.error(
                "[regen] step2 session=%s profile_id=%s flow=%s language=%s entrypoint=%s "
                "attempt=%s/%s FAILED: error_type=%s error_msg=%s",
                session,
                profile_id,
                flow,
                language,
                self.entry_label,
                attempt,
                self.MAX_REPORT_ATTEMPTS,
                error_type,
                error_msg,
            )

        if fatal_exc is not None:
            self.stdout.write(
                self.style.ERROR(
                    f"  Exception session={session}: {fatal_exc}. Existing report left as-is."
                )
            )
            log_report("failed", error=f"{type(fatal_exc).__name__}: {fatal_exc}")
        else:
            self.stdout.write(
                self.style.ERROR(
                    f"  Report failed session={session} ({self.entry_label}) after "
                    f"{self.MAX_REPORT_ATTEMPTS} attempts. Existing report left as-is."
                )
            )
            log_report("failed", error=f"{error_type}: {error_msg}")
        return False

    # ------------------------------------------------------------------ #
    def _summary(self, affected, r_success, r_failed, dry_run):
        logger.info(
            "[regen] DONE dry_run=%s affected_sessions=%d reports_ok=%d reports_failed=%d",
            dry_run,
            affected,
            r_success,
            r_failed,
        )
        self.stdout.write("\n" + "=" * 50)
        prefix = "[dry-run] " if dry_run else ""
        self.stdout.write(self.style.SUCCESS(f"{prefix}Affected sessions: {affected}"))
        self.stdout.write(
            self.style.SUCCESS(f"{prefix}Reports regenerated: {r_success}")
        )
        if r_failed:
            self.stdout.write(self.style.ERROR(f"{prefix}Reports failed: {r_failed}"))
        self.stdout.write("=" * 50)
