import os
from copy import deepcopy
from typing import Dict, List, Optional

from django.core.exceptions import ValidationError
from django.db import models
from django.utils import timezone
from django.core.validators import MinValueValidator, MaxValueValidator
from pydantic import BaseModel, ConfigDict, ValidationError as PydanticValidationError
from simple_history.models import HistoricalRecords

from chatbot.constants import api_responses
from chatbot.constants.voice_provider_defaults import get_provider_defaults, VOICE_PROVIDER_DEFAULTS
from chatbot.models.enums import (
    CreateStoryChoices, EntityStatus, LLMModel, GenderChoices, ChatStatus,
    FeedbackChoices, CompanyBotTypeChoices, CompanyBotDynamicContextType, CompanyChatSourceChoices,
    VoiceProvider, VoiceType, LLMProvider, EntityTypeChoices, TextConversionType,
    PreProcessType, PreProcessOutputMode, PostProcessType, PostProcessOutputMode,
    UserTypeChoices, OperationTypeChoices, BotStrategyChoices,
    ValidateMethodChoices, ValidationTypeChoices, RenderAsChoices,
)

S3_BASE_URL = os.getenv('S3_BASE_URL')


class CompanyBotOtherParams(BaseModel):
    """
    LLM/model-config subset of CompanyBot.other_params. Unknown keys (e.g. knowledge-service
    extraction config, detail_filter_score) are ignored - this only validates the LLM-related
    keys. Checked via CompanyBot.clean(), so it runs admin-side only, not on API/script saves.
    """
    model_config = ConfigDict(extra="ignore", protected_namespaces=())

    custom_model: Optional[str] = None
    outputConfig: Optional[dict] = None
    configs_to_exclude: List[str] = []
    model_pricing: Optional[Dict[str, dict]] = None


class Company(models.Model):
    """
    Represents a company that owns and manages chatbot configurations.
    Stores company details like name, slug, status, and logo.
    """

    def get_file_upload_path(self, filename):
        folder_name = 'chatbot/company/{}'.format(self.slug)
        upload_path = f"{folder_name}/{filename}"
        return upload_path

    name = models.CharField(max_length=100)
    slug = models.CharField(max_length=100, unique=True)
    status = models.CharField(max_length=20, choices=EntityStatus.choices)
    url = models.URLField(blank=True, null=True)
    logo = models.ImageField(upload_to=get_file_upload_path, max_length=1000, null=True, blank=True)

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self):
        return self.name

    class Meta:
        indexes = [
            models.Index(fields=['slug']),
        ]

    def get_public_url(self):
        return f"{S3_BASE_URL}{self.logo.name}"


class CompanyBot(models.Model):
    """
    Defines a chatbot configuration for a specific company.
    Stores LLM settings, prompts, provider details, and behavior controls.
    """

    def get_file_upload_path(self, filename):
        folder_name = self.company.slug+'/'+'static-media'
        upload_path = f"{folder_name}/{filename}"
        return upload_path

    name = models.CharField(max_length=100, help_text="Enter the name of the bot.")
    company = models.ForeignKey(
        Company, on_delete=models.CASCADE, help_text="Select the company this bot belongs to."
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    context = models.TextField(help_text="Provide the bot's main prompt or description of its purpose.")
    max_token = models.IntegerField(default=2048, validators=[MinValueValidator(1)])
    provider = models.CharField(
        max_length=100, choices=LLMProvider.choices, default=LLMProvider.OPENAI)
    provider_keys = models.TextField(
        default="", max_length=1000, null=False, blank=True)
    bot_temperature = models.FloatField(
        default=0,
        help_text="Set the temperature for controlling response randomness (0-1). Lower values produce more "
                  "deterministic responses."
    )
    top_k = models.IntegerField(
        default=2, validators=[MinValueValidator(1)],
        help_text="Set the top-k value for the bot's response selection. This defines how many top options to consider "
                  "for each response."
    )
    provider = models.CharField(
        max_length=100, choices=LLMProvider.choices, default=LLMProvider.BEDROCK_CONVERSE,
        help_text="Select the LLM provider (BEDROCK, BEDROCK_CONVERSE, or OPENAI)"
    )
    provider_keys = models.TextField(
        default="", max_length=1000, null=False, blank=True,
        help_text="API keys or credentials for the selected LLM provider."
    )
    llm_model = models.CharField(
        max_length=100, choices=LLMModel.choices, default=LLMModel.GPT4_O_MINI,
        help_text="Select the LLM model to be used by the bot (e.g., GPT-4o, GPT-4)."
    )
    filter_score = models.FloatField(
        default=0.8,
        help_text="Set the filter score for bot response selection (0-1). Responses below this score will be "
                  "filtered out."
    )
    end_context = models.TextField(
        null=True, blank=True,
        help_text="Provide additional prompt or context to append at the end of the main prompt to guide the "
                  "conversation"
    )
    introductory_message = models.CharField(
        max_length=1000, null=True, blank=True,
        help_text="Provide an introductory message that the bot will present when the conversation starts."
    )
    tag_context = models.TextField(
        null=True, blank=True,
        help_text="Provide any information or context related to variables (like Python-bound variables) that will be "
                  "inserted into the prompt."
    )
    route = models.CharField(
        max_length=100, default='/', help_text="Specify the route or API endpoint for interacting with the bot."
    )
    bot_type = models.CharField(max_length=30, choices=CompanyBotTypeChoices.choices,
                                default=CompanyBotTypeChoices.SIMPLE)
    strategy = models.CharField(
        max_length=100,
        choices=BotStrategyChoices.choices,
        null=True,
        blank=True,
        help_text="Select the strategy or approach this bot uses for conversations."
    )
    llm_key = models.CharField(max_length=255, null=True, blank=True)
    dynamic_context = models.TextField(
        null=True, blank=True,
        help_text="Provide dynamic context that can be adjusted during the bot's interactions, such as "
                  "personalized data."
    )
    dynamic_context_type = models.CharField(max_length=20, choices=CompanyBotDynamicContextType.choices,
                                            null=True, blank=True)
    pre_context = models.TextField(
        null=True, blank=True, help_text="Provide pre-context that will be set before the main prompt to shape the "
                                         "conversation."
    )
    tool_context = models.TextField(null=True, blank=True)
    other_params = models.JSONField(null=True, blank=True)

    connect_timeout = models.FloatField(default=5.0, help_text="Timeout in seconds for establishing a LLM connection.")
    read_timeout = models.FloatField(default=10.0, help_text="Timeout in seconds for reading a LLM response.")
    chat_history_limit = models.IntegerField(
        default=1000, validators=[MinValueValidator(1)],
        help_text=(
            "Controls how many of the most recent chat messages are included "
            "as conversation history when making an LLM request."
        )
    )
    stream = models.BooleanField(
        default=False,
        help_text=(
            "Enable streaming mode for LLM responses."
        )
    )
    default_role = models.ForeignKey(
        'chatbot.Role',
        on_delete=models.SET_NULL, null=True, blank=True,
        related_name='default_for_bots',
        help_text=(
            "Role applied to reports from this bot when the conversation does not yield "
            "one. Leave empty for bots whose reports should not be tagged with a role."
        )
    )

    history = HistoricalRecords()

    def clean(self):
        super().clean()

        if self.other_params:
            try:
                CompanyBotOtherParams.model_validate(self.other_params)
            except PydanticValidationError as exc:
                raise ValidationError({'other_params': str(exc)})

    def __str__(self):
        return self.name

    class Meta:
        indexes = [
            models.Index(fields=['company']),
        ]


class CompanyChat(models.Model):
    """
    Represents a chat message exchanged between a user and a company bot.
    Stores message content, session data, metadata, and optional attachments.
    """

    def get_file_upload_path(self, filename):
        folder_name = f'chatbot'
        upload_path = os.path.join(folder_name, filename)
        print("upload_path: ", upload_path)
        return upload_path

    message = models.TextField()
    translated_message = models.TextField(null=True, blank=True)
    chunks = models.TextField(null=True)
    sender = models.ForeignKey('chatbot.Profile', related_name='sender', on_delete=models.SET_NULL, null=True)
    receiver = models.ForeignKey('chatbot.Profile', related_name='receiver', on_delete=models.SET_NULL, null=True)
    session = models.CharField(max_length=255)
    created_at = models.DateTimeField()
    updated_at = models.DateTimeField(auto_now=True)
    status = models.CharField(max_length=20, choices=ChatStatus.choices, null=True, blank=True)
    feedback = models.CharField(max_length=20, choices=FeedbackChoices.choices, null=True, blank=True)
    source = models.CharField(max_length=20, choices=CompanyChatSourceChoices.choices,
                              default=CompanyChatSourceChoices.WEB)
    source_msg_id = models.CharField(max_length=256, null=True, blank=True)
    whatsapp_message_id = models.CharField(max_length=255, null=True, blank=True)
    message_type = models.CharField(max_length=20, null=True, blank=True)
    stage = models.CharField(max_length=500, null=True, blank=True)
    other_params = models.JSONField(null=True, blank=True)
    audio_file = models.FileField(upload_to=get_file_upload_path, max_length=1000, null=True, blank=True)
    file_url = models.TextField(null=True, blank=True)

    def __str__(self):
        return self.message

    class Meta:
        indexes = [
            models.Index(fields=['session']),
            models.Index(fields=['created_at']),
            models.Index(fields=['sender']),
            models.Index(fields=['receiver']),
        ]

    def save(self, *args, **kwargs):
        if not self.created_at:
            self.created_at = timezone.now()
        super(CompanyChat, self).save(*args, **kwargs)


class Voice(models.Model):
    """
    Defines a text-to-speech voice configuration for a company bot.
    Stores provider details, language, gender, and playback settings.
    """

    company_bot = models.ForeignKey(CompanyBot, on_delete=models.SET_NULL, null=True, blank=True)
    type = models.CharField(max_length=300, choices=VoiceType.choices, null=True, blank=True)
    provider = models.CharField(max_length=300, null=True, blank=True,
                                choices=VoiceProvider.choices, default=VoiceProvider.AI4Bharat)
    name = models.CharField(max_length=100, null=True, blank=True)
    sample_link = models.URLField(null=True, blank=True)
    language = models.CharField(max_length=100, null=True, blank=True)
    provider_code = models.CharField(max_length=100, null=True, blank=True)
    gender = models.CharField(max_length=100, choices=GenderChoices.choices, default=GenderChoices.MALE)
    voice_speed = models.FloatField(
        null=True, blank=True, default=1.0,
        validators=[MinValueValidator(0.25), MaxValueValidator(4.0)]
    )

    other_params = models.JSONField(null=True, blank=True)
    history = HistoricalRecords()

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self):
        return f"{self.provider}-{self.type}"

    def save(self, *args, **kwargs):

        if self.other_params == "null":
            self.other_params = None

        defaults = VOICE_PROVIDER_DEFAULTS.get(self.provider, {}).get(self.type, {})

        if self.pk:
            old = Voice.objects.filter(pk=self.pk).first()

            # If provider or type changed → reset config
            if old and (old.provider != self.provider or old.type != self.type):
                self.other_params = deepcopy(defaults)

        # If new object and params empty → load defaults
        if self.other_params in (None, {}, "null") and defaults:
            self.other_params = deepcopy(defaults)

        super().save(*args, **kwargs)

    class Meta:
        indexes = [
            models.Index(fields=['company_bot']),
            models.Index(fields=['created_at']),
            models.Index(fields=['type']),
            models.Index(fields=['provider']),
        ]


class CompanyStateMachine(models.Model):
    """
    Represents a step in a structured conversational workflow for a company bot.
    Defines stage logic, prompts, and optional pre/post processing rules.
    """

    company_bot = models.ForeignKey(CompanyBot, on_delete=models.CASCADE)
    name = models.CharField(max_length=100, help_text="Enter the name of the state.")
    step = models.IntegerField(
        help_text="Integer representing the order in which state function calling happens. Lower values are "
                  "called first."
    )
    use_stage_chats = models.BooleanField(
        default=False,
        verbose_name="Use Stage Chats",
        help_text="If True, only chats from this stage will be included and passed to the LLM."
    )
    type = models.CharField(
        max_length=10, choices=EntityTypeChoices.choices, default=EntityTypeChoices.MANDATORY,
        help_text="Specify whether the state is mandatory or optional."
    )
    text_conversion_type = models.CharField(
        max_length=15, choices=TextConversionType.choices, default=TextConversionType.TRANSLATE,
        help_text="Choose how to process this field's text: "
                  "'Translation' converts meaning into another language, "
                  "'Transliteration' preserves sound using another script."
    )
    bot_question = models.TextField(
        null=True, blank=True, help_text="Provide the first question that the bot will ask when the state is triggered."
    )
    completion_criteria = models.TextField(
        null=True, blank=True,
        help_text="Define the criteria required to move from this state to the next state."
    )
    context = models.TextField(
        null=True, blank=True, help_text="Provide the main prompt or description of the state, explaining its purpose."
    )
    tool_context = models.TextField(null=True, blank=True)
    preprocess_type = models.CharField(
        max_length=100, choices=PreProcessType.choices, default=PreProcessType.NONE,
        help_text="Choose how this stage should be preprocessed: "
        "'Simple Prompt' lets you define a direct prompt, "
        "'Use Preprocess Bot' lets you select a separate bot to handle complex logic."
    )

    preprocess_prompt = models.TextField(
        blank=True, null=True,
        help_text="Define the skip logic prompt if Preprocess Type is SIMPLE. "
    )

    preprocess_bot = models.ForeignKey(
        CompanyBot,
        on_delete=models.SET_NULL, null=True, blank=True, related_name='preprocess_bots',
        help_text="Select which Bot to use for preprocessing for complex logic."
    )

    preprocess_output_mode = models.CharField(
        max_length=100, choices=PreProcessOutputMode.choices, default=PreProcessOutputMode.NONE,
        help_text="Define how to use the preprocess output: "
        "'Skip' means use output to decide if stage should be skipped; "
        "'Enrich' means use output in this stage's prompt; "
        "'Custom' means run custom logic on the output."
    )
    postprocess_type = models.CharField(
        max_length=100, choices=PostProcessType.choices, default=PostProcessType.NONE,
        help_text="Choose how this stage should be postprocessed: "
                  "'Simple Prompt' lets you define a direct prompt, "
                  "'Use Postprocess Bot' lets you select a separate bot to handle complex logic."
    )

    postprocess_prompt = models.TextField(
        blank=True, null=True,
        help_text="Define the postprocess prompt if Postprocess Type is SIMPLE."
    )

    postprocess_bot = models.ForeignKey(
        CompanyBot,
        on_delete=models.SET_NULL, null=True, blank=True, related_name='postprocess_bots',
        help_text="Select which Bot to use for postprocessing for complex logic."
    )

    postprocess_output_mode = models.CharField(
        max_length=100, choices=PostProcessOutputMode.choices, default=PostProcessOutputMode.NONE,
        help_text="Define how to use the postprocess output."
    )

    skip_to_step = models.IntegerField(
        null=True, blank=True,
        help_text="If set, the flow will skip directly to this step number when skip conditions are met."
    )

    operation_type = models.CharField(
        max_length=20,
        choices=OperationTypeChoices.choices,
        default=OperationTypeChoices.LLM,
        help_text="Choose whether this state uses LLM or non-LLM processing."
    )

    skip_if_authenticated = models.BooleanField(
        default=False,
        help_text="If True, this state will be skipped for authenticated users."
    )

    # Profile auto-fill (login feature): when the flow is about to move to a step that is linked to the
    # user's profile, and the logged-in user's profile has a non-empty value for `profile_key`, the backend
    # saves that value as the user's answer and moves on without asking the question. If anything is
    # missing (guest user, no profile, key not present, empty value) the question is asked as usual.
    # `profile_key` may list several comma-separated keys for a question that asks for several things at
    # once (e.g. village,block,district,state); then every key must have a value, or the question is asked.
    # db_default keeps a real DEFAULT on the column, so inserts from code that doesn't know this field
    # (other branches, raw SQL, data-migration scripts) still succeed with False.
    is_linked_to_profile = models.BooleanField(
        default=False,
        db_default=False,
        verbose_name="Linked to user profile",
        help_text="If True, this question is answered automatically from the logged-in user's profile "
                  "(using Profile key) and is not shown to the user. Guests are always asked."
    )
    profile_key = models.CharField(
        max_length=255,
        null=True,
        blank=True,
        verbose_name="Profile key",
        help_text="Key(s) in the user's profile that answer this question, e.g. district, or several keys "
                  "separated by commas, e.g. village,block,district,state (spaces are ignored). With several "
                  "keys the question is auto-filled only if the profile has a value for every one of them, as "
                  "'Village: ..., Block: ..., ...'; otherwise it is asked. Required when 'Linked to user "
                  "profile' is checked. Keys are used as-is; they are not matched against the question text."
    )

    validate_method = models.CharField(
        max_length=10,
        choices=ValidateMethodChoices.choices,
        default=ValidateMethodChoices.NONE,
        help_text="Who validates the user's answer: Frontend, Backend, Both, or None."
    )
    validation_type = models.CharField(
        max_length=20,
        choices=ValidationTypeChoices.choices,
        null=True, blank=True,
        help_text="Type of validation to apply (e.g. Multiple Choice, Text, Number, Date)."
    )
    render_as = models.CharField(
        max_length=20,
        choices=RenderAsChoices.choices,
        null=True, blank=True,
        help_text="How the frontend should render this question (e.g. Buttons, Dropdown)."
    )

    min_choices = models.IntegerField(
        null=True, blank=True,
        validators=[MinValueValidator(1)],
        help_text="Minimum number of choices the user must select."
    )
    max_choices = models.IntegerField(
        null=True, blank=True,
        validators=[MinValueValidator(1)],
        help_text="Maximum number of choices the user can select."
    )
    error_message = models.JSONField(
        null=True, blank=True,
        help_text=(
            'Multilingual error messages per validation key. '
            'e.g. [{"key": "required", "labels": {"en": {"text": "...", "audio_url": null}}}]'
        )
    )
    validation_config = models.JSONField(
        null=True, blank=True,
        help_text=(
            'Choices list for MULTIPLE_CHOICE validation. '
            'e.g. {"choices": [{"key": "monthly", "label": "Monthly", "translations": {...}}]}'
        )
    )

    translations = models.JSONField(
        null=True, blank=True,
        help_text=(
            "Cached translations keyed by language code. "
            'e.g. {"hi": {"text": "...", "audio_s3": "https://..."}}'
        )
    )

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    history = HistoricalRecords()

    def clean(self):
        # --- Preprocess validation ---
        if self.preprocess_type == PreProcessType.SIMPLE:
            if not self.preprocess_prompt or self.preprocess_prompt.strip() == '':
                raise ValidationError({
                    'preprocess_prompt': "Preprocess prompt is required when Preprocess Type is SIMPLE."
                })
            if self.preprocess_output_mode == PreProcessOutputMode.NONE:
                raise ValidationError({
                    'output_mode': "Output mode cannot be NONE when Preprocess Type is SIMPLE."
                })

        elif self.preprocess_type == PreProcessType.COMPLEX:
            if not self.preprocess_bot:
                raise ValidationError({
                    'preprocess_bot': "Preprocess bot must be selected for the selected preprocess type."
                })
            if self.preprocess_output_mode == PreProcessOutputMode.NONE:
                raise ValidationError({
                    'output_mode': "Output mode cannot be NONE for the selected preprocess type."
                })
        else:
            self.preprocess_prompt = None
            self.preprocess_bot = None
            self.preprocess_output_mode = PreProcessOutputMode.NONE

        # --- Postprocess validation ---
        if self.postprocess_type == PostProcessType.SIMPLE:
            if not self.postprocess_prompt or self.postprocess_prompt.strip() == '':
                raise ValidationError({
                    'postprocess_prompt': "Postprocess prompt is required when Postprocess Type is SIMPLE."
                })
            if self.postprocess_output_mode == PostProcessOutputMode.NONE:
                raise ValidationError({
                    'postprocess_output_mode': "Output mode cannot be NONE when Postprocess Type is SIMPLE."
                })
        elif self.postprocess_type == PostProcessType.COMPLEX:
            if not self.postprocess_bot:
                raise ValidationError({
                    'postprocess_bot': "Postprocess bot must be selected for the selected postprocess type."
                })
            if self.postprocess_output_mode == PostProcessOutputMode.NONE:
                raise ValidationError({
                    'postprocess_output_mode': "Output mode cannot be NONE for the selected postprocess type."
                })
        else:
            self.postprocess_prompt = None
            self.postprocess_bot = None
            self.postprocess_output_mode = PostProcessOutputMode.NONE

        # --- Validation: min/max choices ---
        if self.min_choices is not None and self.max_choices is not None:
            if self.max_choices < self.min_choices:
                raise ValidationError({
                    'max_choices': "Max choices must be greater than or equal to min choices."
                })

        # --- Validation: profile auto-fill ---
        # Store the key list normalised ("village , block," -> "village,block"; "" -> None), so the runtime
        # lookup in the user's profile doesn't miss because of stray spaces or commas typed in the admin.
        # Imported here because chatbot.utils.profile_autofill imports this module.
        from chatbot.utils.profile_autofill import parse_profile_keys
        self.profile_key = ','.join(parse_profile_keys(self.profile_key)) or None
        # A linked step without a key could never be auto-filled and would silently fall back to asking,
        # which is almost certainly a configuration mistake, so reject it here. save() runs full_clean(),
        # so this also guards admin edits, bot import and bot duplication.
        if self.is_linked_to_profile and not self.profile_key:
            raise ValidationError({
                'profile_key': "Profile key is required when 'Linked to user profile' is checked."
            })

    def save(self, *args, **kwargs):
        langs_to_regenerate = []
        if self.pk:
            old = CompanyStateMachine.objects.filter(pk=self.pk).values('bot_question', 'translations').first()
            self.full_clean(validate_constraints=False)
            if self.operation_type == OperationTypeChoices.LLM:
                super().save(*args, **kwargs)
                return

            if old and old['bot_question'] != self.bot_question:
                if old['translations'] and self.bot_question:
                    langs_to_regenerate = list(old['translations'].keys())
                self.translations = None

        self.full_clean(validate_constraints=False)
        super().save(*args, **kwargs)

        if langs_to_regenerate:
            from chatbot.celery_tasks.non_llm_tasks import generate_state_machine_translations
            company_bot_id = self.company_bot_id
            state_machine_id = self.pk
            generate_state_machine_translations.delay(
                    company_bot_id, state_machine_id=state_machine_id, language=None, generate_audio=True
            )

    def __str__(self):
        return f"{self.company_bot.name} - {self.name}"

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=['company_bot', 'step'],
                name='unique_company_bot_step',
                deferrable=models.Deferrable.DEFERRED,
            ),
        ]


class ImageConfiguration(models.Model):
    """
    Configuration for image handling in flows and bots.
    Defines constraints like max images, size limits, and naming.
    """
    name = models.CharField(
        max_length=100,
        help_text="Name for this image configuration."
    )
    max_images = models.IntegerField(
        default=1,
        validators=[MinValueValidator(0)],
        help_text="Maximum number of images allowed."
    )
    image_size = models.IntegerField(
        default=5242880,  # 5MB in bytes
        validators=[MinValueValidator(1)],
        help_text="Maximum image size in bytes (default: 5MB)."
    )
    history = HistoricalRecords()

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self):
        return f"{self.name} (Max: {self.max_images}, Size: {self.image_size} bytes)"

    class Meta:
        verbose_name = "Image Configuration"
        verbose_name_plural = "Image Configurations"
        indexes = [
            models.Index(fields=['name']),
        ]

class LoginConfig(models.TextChoices):
    MANDATORY = "mandatory", "Mandatory"
    NOT_REQUIRED = "not_required", "Not required"
    OPTIONAL = "optional", "Optional"
    
class Flow(models.Model):
    """
    Flow model representing a conversation flow configuration.
    Links to CompanyBot, can have associated State Machines, Voice configurations, and Image settings.
    """
    flow_name = models.CharField(
        max_length=255,
        help_text="Name of the flow."
    )
    flow_route = models.CharField(
        max_length=255,
        help_text="Route/path for accessing this flow.",
        unique=True
    )
    languages = models.JSONField(
        default=["en", "hi", "kn", "te"],
        help_text="List of supported language codes (e.g., ['en', 'hi', 'kn'])."
    )
    hidden = models.BooleanField(
        default=False,
        help_text="If True, this flow will be hidden from public listing."
    )
    active = models.BooleanField(
        default=True,
        help_text="If False, this flow will be disabled and not accessible."
    )
    bot = models.ForeignKey(
        CompanyBot,
        on_delete=models.CASCADE,
        related_name='flows',
        help_text="The main bot associated with this flow."
    )
    story_bot = models.ForeignKey(
        CompanyBot,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='story_flows',
        help_text="Optional secondary bot for story-related functionality."
    )
    story_validation_bot = models.ForeignKey(
        CompanyBot,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='story_validation_flows',
        help_text="Optional secondary bot for story-related functionality."
    )
    websocket_url = models.CharField(
        max_length=500,
        help_text="WebSocket path for real-time communication (e.g., ws/common). Do not include protocol or host.",
        default='ws/common/'
    )
    parent_flow = models.ForeignKey(
        'self',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='child_flows',
        help_text="Parent flow if this is a sub-flow."
    )
    user_type = models.CharField(
        max_length=20,
        choices=UserTypeChoices.choices,
        default=UserTypeChoices.ALL,
        help_text="User types allowed to access this flow (guest, auth, or all)."
    )
    image_config = models.ForeignKey(
        ImageConfiguration,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='flows',
        help_text="Image configuration settings for this flow."
    )
    create_story = models.CharField(
        max_length=20,
        choices=CreateStoryChoices.choices,
        default=CreateStoryChoices.ALL,
        help_text="Whether to post process the story or not"
    )
    login_config = models.CharField(
        max_length=20,
        choices=LoginConfig.choices,
        default=LoginConfig.NOT_REQUIRED,
        help_text="Login behaviour for MITRA: mandatory, not_required (guest flow), or optional.",
    )
    default_flow = models.ForeignKey(
        'self',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='default_for_flows',
        help_text="Default child flow shown when this is a parent flow."
    )

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    history = HistoricalRecords()

    def __str__(self):
        return f"{self.flow_name} ({self.flow_route})"

    class Meta:
        verbose_name = "Flow"
        verbose_name_plural = "Flows"
        indexes = [
            models.Index(fields=['flow_route']),
            models.Index(fields=['bot']),
            models.Index(fields=['active']),
            models.Index(fields=['hidden']),
        ]

    def clean(self):
        """Validate flow configuration."""
        super().clean()

        # Validate that languages is a list
        if not isinstance(self.languages, list):
            raise ValidationError({
                'languages': "Languages must be a list of language codes."
            })

        if len(self.languages) != len(list(set(self.languages))):
            raise ValidationError({
                'languages': "Language codes must be unique."
            })

        if self.default_flow_id and self.pk:
            if self.default_flow.parent_flow_id != self.pk:
                raise ValidationError({
                    'default_flow': api_responses.FLOW_DEFAULT_FLOW_NOT_CHILD
                })

    def save(self, *args, **kwargs):
        self.clean()
        super().save(*args, **kwargs)


class PDFTemplates(models.Model):
    """
    Model for storing PDF templates used in flows.
    Contains template configurations for generating PDFs with dynamic content.
    """
    template = models.TextField(
        help_text="Template content for PDF generation (e.g., HTML, EJS template)."
    )
    template_name = models.CharField(
        max_length=255,
        unique=True,
        help_text="Unique name identifier for this template."
    )
    user_type = models.CharField(
        max_length=20,
        choices=UserTypeChoices.choices,
        default=UserTypeChoices.ALL,
        help_text="User types that can use this template (guest, auth, or all)."
    )
    constants_json = models.JSONField(
        null=True,
        blank=True,
        help_text="JSON object containing constants/variables used in the template."
    )
    flow = models.ForeignKey(
        Flow,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='pdf_templates',
        help_text="Flow associated with this template."
    )
    tag = models.CharField(
        max_length=255,
        null=True,
        blank=True,
        help_text="Report classification tag (e.g., mi-story, discussion-report)."
    )

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    history = HistoricalRecords()

    def __str__(self):
        return f"{self.template_name} ({self.user_type})"

    class Meta:
        verbose_name = "PDF Template"
        verbose_name_plural = "PDF Templates"
        indexes = [
            models.Index(fields=['template_name']),
            models.Index(fields=['user_type']),
        ]


class MEDIATemplates(models.Model):
    """
    Model for storing MEDIA templates used in flows.
    Contains template configurations for generating MEDIA with dynamic content.
    """
    template = models.TextField(
        help_text="Template content for MEDIA generation (e.g., HTML, EJS template)."
    )
    template_name = models.CharField(
        max_length=255,
        unique=True,
        help_text="Unique name identifier for this template."
    )
    user_type = models.CharField(
        max_length=20,
        choices=UserTypeChoices.choices,
        default=UserTypeChoices.ALL,
        help_text="User types that can use this template (guest, auth, or all)."
    )
    constants_json = models.JSONField(
        null=True,
        blank=True,
        help_text="JSON object containing constants/variables used in the template."
    )
    flow = models.ForeignKey(
        Flow,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='media_templates',
        help_text="Flow associated with this template."
    )
    tag = models.CharField(
        max_length=255,
        null=True,
        blank=True,
        help_text="Report classification tag (e.g., mi-story, discussion-report)."
    )

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    history = HistoricalRecords()

    def __str__(self):
        return f"{self.template_name} ({self.user_type})"

    class Meta:
        verbose_name = "MEDIA Template"
        verbose_name_plural = "MEDIA Templates"
        indexes = [
            models.Index(fields=['user_type']),
        ]


class CompanyBotProgramMapping(models.Model):
    """
    Maps a company bot and a state to the programme running there.
    Story._derive_program_and_leader_category reads these rows to tag a report with its
    programme and leader category, so a bot with no active mapping for a state produces
    untagged reports.
    """

    company_bot = models.ForeignKey(
        CompanyBot, on_delete=models.CASCADE, related_name='program_mappings'
    )
    state = models.CharField(max_length=1000)
    program = models.ForeignKey(
        'chatbot.Program', on_delete=models.CASCADE, related_name='bot_mappings'
    )
    leader_category = models.ForeignKey(
        'chatbot.LeaderCategory', on_delete=models.CASCADE, related_name='bot_mappings'
    )
    is_active = models.BooleanField(default=True)

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    history = HistoricalRecords()

    # Bot holding the canonical state/district reference data, shared with the state
    # categorisation cron so both sides agree on spelling.
    STATE_MASTER_DATA_BOT_ROUTE = '/state-classification-guest-discussion'

    def clean(self):
        """
        Keep `state` to the canonical names in the master data.

        The derivation in Story._derive_program_and_leader_category matches this column
        with an exact, case-sensitive lookup, so a typed variant such as 'bihar' silently
        produces unmapped reports with no error anywhere. Validation is admin-side only:
        clean() runs from full_clean(), not from save(), so scripts, migrations and the
        shell are unaffected.

        Every failure path returns instead of raising - if the master data cannot be read
        the field is left alone rather than blocking the save.
        """
        super().clean()

        if not self.state:
            return

        import json
        import logging

        logger = logging.getLogger('django')

        try:
            bot = CompanyBot.objects.filter(route=self.STATE_MASTER_DATA_BOT_ROUTE).first()
            if not bot or not bot.dynamic_context:
                return
            raw = bot.dynamic_context
            data = raw if isinstance(raw, dict) else json.loads(raw)
            names = [s['name'] for s in data.get('states', []) if s.get('name')]
        except Exception as exc:
            logger.warning("Could not load state master data for validation: %s", exc)
            return

        if names and self.state not in names:
            raise ValidationError({
                'state': api_responses.PROGRAM_MAPPING_UNKNOWN_STATE_TEMPLATE.format(
                    state=self.state, valid_states=', '.join(sorted(names))
                )
            })

    def __str__(self):
        return f"{self.company_bot.name} + {self.state} → {self.program.name} / {self.leader_category.name}"

    class Meta:
        unique_together = ('company_bot', 'state')
        indexes = [
            models.Index(fields=['company_bot']),
            models.Index(fields=['state']),
            models.Index(fields=['program']),
            models.Index(fields=['leader_category']),
            models.Index(fields=['is_active']),
        ]
