"""Models for the speaker portal.

Every row is scoped to a ``portal.Conference`` (the design document calls it a
``Project``): that is the portal's per-edition tenant, so PyLadiesCon 2027 is a
new Conference row with the same code. See ``speakers/README.md``.
"""

import mimetypes
import secrets
import zoneinfo
from datetime import timedelta
from functools import lru_cache
from urllib.parse import urlsplit

from django.conf import settings
from django.contrib.contenttypes.fields import GenericForeignKey
from django.contrib.contenttypes.models import ContentType
from django.contrib.postgres.fields import ArrayField
from django.core.exceptions import ValidationError
from django.core.validators import URLValidator
from django.db import models
from django.db.models import Value
from django.urls import reverse
from django.utils import timezone
from django.utils.text import slugify
from text_unidecode import unidecode

from portal.constants import BASE_PRETIX_URL
from portal.validators import validate_discord_id, validate_discord_username
from volunteer.models import VolunteerProfile

from .clock import today
from .constants import (
    CAN_BE_APPROVED,
    DEFAULT_GUIDE_KEY,
    IDENTITY_LOCKED_STATUSES,
    OFF_SCHEDULE_STATUSES,
    OPEN_ITEM_STATUSES,
    PROPOSER_CAN_EDIT,
    RESERVED_SLUGS,
    SESSION_LANGUAGE,
    SLUG_BASE_LENGTH,
    SLUG_MAX_LENGTH,
    SPEAKER_STATUS_LABELS,
    UNACCEPTED_STATUSES,
    AssigneeDefault,
    AutoRule,
    ChecklistScope,
    Delivery,
    DueAnchor,
    ItemOwner,
    ItemStatus,
    MediaKind,
    MediaStatus,
    NoticeKind,
    PremiereLocation,
    ProgramVisibility,
    ProposalDecision,
    ReadyOverride,
    ReadyRule,
    RoomKind,
    SessionLevel,
    SessionStatus,
    TranscriptionStatus,
    UploadStatus,
    ZipStatus,
    format_owner,
)
from .encryption import EncryptedTextField, usable
from .querysets import PresenterQuerySet, SessionQuerySet
from .signals import session_confirmed


class TimestampedModel(models.Model):
    """Abstract base with the portal's ``creation_date``/``modified_date``.

    ``portal.models.BaseModel`` is concrete (multi-table inheritance), so
    every child model gets a reverse accessor on it named after the child
    (``basemodel.session``, ``basemodel.role``...). That forbids any
    BaseModel child from having a field called ``session``, ``presenter``,
    ``role`` or ``language``, all of which this app needs, and costs a join
    on every query. Speakers models therefore share the same two timestamp
    fields through this abstract base instead.
    """

    creation_date = models.DateTimeField(
        "creation_date", editable=False, auto_now_add=True
    )
    modified_date = models.DateTimeField("modified_date", editable=False, auto_now=True)

    class Meta:
        abstract = True


class TransitionError(ValidationError):
    """A session status change whose precondition is not met."""


@lru_cache(maxsize=1)
def _known_timezones():
    return zoneinfo.available_timezones()


def validate_timezone(value):
    """Accept only IANA zone names the running Python knows about."""
    if value not in _known_timezones():
        raise ValidationError(f"{value!r} is not a known IANA timezone.")


def _unique_slug(model, conference, base, exclude_pk=None):
    """Return ``base`` or ``base-2``, ``base-3``... unused within ``conference``.

    Addresses are ASCII, so a shared link never shows percent-encoding; a
    non-Latin name is transliterated first ("李华" becomes "li-hua",
    "Θεοδώρα" becomes "theodora") rather than dropped, so nobody gets a
    numbered placeholder for a name outside the Latin alphabet. A reserved
    path word counts as taken, so a session titled "New" derives to
    ``new-2`` instead of shadowing the create route. A title with no letters
    at all falls back to the model's name ("session", "presenter").
    """
    base = slugify(unidecode(base))[:SLUG_BASE_LENGTH] or model._meta.model_name
    candidate = base
    counter = 2
    queryset = model.objects.filter(conference=conference)
    if exclude_pk is not None:
        queryset = queryset.exclude(pk=exclude_pk)
    while candidate in RESERVED_SLUGS or queryset.filter(slug=candidate).exists():
        candidate = f"{base}-{counter}"
        counter += 1
    return candidate


def _validate_slug(instance, model, noun):
    """Model-level guard so the admin (and any other ModelForm) reports a
    reserved word or a per-edition clash instead of the database doing it."""
    if not instance.slug:
        return
    if instance.slug in RESERVED_SLUGS:
        raise ValidationError(
            {"slug": f"“{instance.slug}” is reserved; pick another address."}
        )
    clash = model.objects.filter(
        conference_id=instance.conference_id, slug=instance.slug
    )
    if instance.pk:
        clash = clash.exclude(pk=instance.pk)
    if clash.exists():
        raise ValidationError({"slug": f"Another {noun} already uses this address."})


def new_preview_key():
    """A fresh generation for an edition's preview tokens."""
    return secrets.token_urlsafe(16)


def validate_session_page_url(value):
    """A web address with ``{slug}`` where a session's slug goes."""
    problem = ValidationError(
        "A web address with {slug} where the session's slug goes and no "
        "other { or }, for example "
        "https://2026.conference.pyladies.com/session/{slug}/."
    )
    try:
        URLValidator(schemes=["http", "https"])(value)
    except ValidationError:
        raise problem from None
    rest = value.replace("{slug}", "")
    # Any other brace is a placeholder nothing fills in, and it would go
    # into every event's link as typed.
    if rest == value or "{" in rest or "}" in rest:
        raise problem


class SpeakerSettings(TimestampedModel):
    """Per-edition configuration for the speaker module.

    One row per Conference, created by an organizer (admin) when the edition
    starts using the speaker portal. Holds the feature flag now and, in later
    stages, the edition's program visibility, pretix and media settings.
    """

    conference = models.OneToOneField(
        "portal.Conference",
        on_delete=models.CASCADE,
        related_name="speaker_settings",
    )
    speaker_module_enabled = models.BooleanField(
        default=False,
        help_text="Turn the speaker portal on for this edition.",
    )
    default_premiere_location = models.CharField(
        max_length=16,
        choices=PremiereLocation.choices,
        default=PremiereLocation.DISCORD,
        help_text="Where pre-recorded sessions premiere unless a session says otherwise.",
    )
    proposals_open = models.BooleanField(
        default=False,
        db_default=False,
        help_text="While on, anyone with a portal account may propose a "
        "session, speakers already on the program included.",
    )
    # The speaker side of the media pipeline (design §8.8): off until the
    # team is ready for speakers to upload and to see shared files. The
    # organizer side is always there.
    media_for_speakers = models.BooleanField(
        default=False,
        db_default=False,
        help_text="While on, speakers upload their video from their session "
        "page and see the files the team shares with them. Off, the team "
        "gathers videos by other means and uploads them; organizers see "
        "everything either way.",
    )
    # Machine transcription (design §8.8): a raw video that lands gets a
    # draft transcript from Whisper in the portal's own worker. Needs the
    # portal to have an engine configured; the switch alone does nothing.
    auto_transcribe = models.BooleanField(
        default=False,
        db_default=False,
        help_text="While on, a performance video that lands is transcribed "
        "by the portal's own worker into a draft the team reviews; nothing "
        "is sent to an outside service. Organizers can also start one from "
        "a video's row. Needs the portal's transcription engine set up.",
    )
    proposals_intro_md = models.TextField(
        blank=True,
        default="",
        db_default="",
        help_text="Shown above the propose-a-session form: what you are "
        "looking for, and by when.",
    )
    translation_languages = ArrayField(
        models.CharField(max_length=10),
        default=list,
        # An empty array literal; see the deploy-window note in the README.
        db_default=Value("{}"),
        blank=True,
        help_text="Language codes the team translates transcripts into; one "
        "post-production item is created per language.",
    )
    default_video_length_limit_minutes = models.PositiveIntegerField(
        null=True,
        blank=True,
        help_text="Length limit for pre-recorded videos unless a session says otherwise.",
    )
    conference_timezone = models.CharField(
        max_length=64,
        default="UTC",
        db_default="UTC",
        validators=[validate_timezone],
        help_text="The organizers' default display timezone; the conference "
        "itself has none.",
    )
    organizers_email = models.EmailField(
        blank=True,
        default="",
        db_default="",
        help_text="Where unassigned organizer reminders go; blank sends them to "
        "every staff account.",
    )
    # Pretix (design §12.1). The event slug falls back to
    # Conference.pretix_event_slug; token and secret are encrypted at rest.
    pretix_base_url = models.URLField(
        default=BASE_PRETIX_URL,
        db_default=BASE_PRETIX_URL,
        help_text="The pretix API root, ending in /api/v1/.",
    )
    pretix_organizer = models.CharField(
        max_length=100, blank=True, default="", db_default=""
    )
    pretix_event = models.CharField(
        max_length=100,
        blank=True,
        default="",
        db_default="",
        help_text="Event slug; blank uses the conference's pretix event slug.",
    )
    pretix_api_token = EncryptedTextField(blank=True, default="", db_default="")
    pretix_webhook_secret = EncryptedTextField(
        blank=True,
        default="",
        db_default="",
        help_text="Sent by pretix as ?secret= on the webhook URL.",
    )
    pretix_last_synced_at = models.DateTimeField(null=True, blank=True)
    pretix_create_vouchers = models.BooleanField(
        default=False,
        db_default=False,
        help_text="Create a pretix voucher per presenter (not implemented yet).",
    )
    program_visibility = models.CharField(
        max_length=16,
        choices=ProgramVisibility.choices,
        default=ProgramVisibility.INTERNAL,
        db_default=ProgramVisibility.INTERNAL,
        help_text="The master switch (design §11.5): while internal, the "
        "public program is empty and the website shows it as coming soon.",
    )
    session_page_url = models.CharField(
        "session page on the website",
        max_length=200,
        blank=True,
        db_default="",
        validators=[validate_session_page_url],
        help_text="The address of a session's page on the conference website, "
        "with {slug} where the session's slug goes, for example "
        "https://2026.conference.pyladies.com/session/{slug}/. Calendar "
        "events link to it. Blank: no link.",
    )
    # Not a secret: preview links are signed with SECRET_KEY, and this only
    # names the current generation of them, so changing it revokes every
    # link handed out before.
    preview_key = models.CharField(
        max_length=32,
        blank=True,
        default=new_preview_key,
        db_default="",
        editable=False,
    )

    @property
    def tzinfo(self):
        return zoneinfo.ZoneInfo(self.conference_timezone)

    def session_page(self, session):
        """The session's page on the conference website, or "" when the
        edition has not said where its website keeps them."""
        return self.session_page_url.replace("{slug}", session.slug)

    @property
    def api_origins(self):
        """The websites that may read the public API from the browser."""
        return [origin.url for origin in self.allowed_origins.all()]

    @property
    def pretix_event_slug(self):
        return self.pretix_event or self.conference.pretix_event_slug

    @property
    def pretix_configured(self):
        """Organizer, event and a token this deploy can actually decrypt: a
        token loaded as ``Undecryptable`` reads as not configured, so a
        missing key degrades pretix alone rather than every edition page."""
        return bool(
            self.pretix_organizer
            and self.pretix_event_slug
            and usable(self.pretix_api_token)
        )

    class Meta:
        verbose_name = "speaker settings"
        verbose_name_plural = "speaker settings"

    def __str__(self):
        return f"Speaker settings ({self.conference})"

    def save(self, *args, **kwargs):
        """An edition that starts using the module gets the default session
        types and presenter roles (``manage.py seed_program_types`` for any
        later top-up)."""
        creating = self._state.adding
        super().save(*args, **kwargs)
        if creating:
            from .program_types import seed_program_types

            seed_program_types(self.conference)


def normalize_origin(url):
    """A website's origin as browsers send it: lower-case scheme and host,
    no trailing slash."""
    parts = urlsplit(url.strip())
    return f"{parts.scheme.lower()}://{parts.netloc.lower()}"


class AllowedOrigin(TimestampedModel):
    """A website whose pages may read an edition's public API from the
    browser (design §11.1): the conference site, its preview builds."""

    settings = models.ForeignKey(
        SpeakerSettings, on_delete=models.CASCADE, related_name="allowed_origins"
    )
    url = models.URLField(
        "website",
        help_text="The site's address only, for example "
        "https://2026.conference.pyladies.com.",
    )

    class Meta:
        ordering = ["url"]
        constraints = [
            models.UniqueConstraint(
                fields=["settings", "url"], name="speakers_allowed_origin_once"
            )
        ]

    def __str__(self):
        return self.url

    def clean(self):
        parts = urlsplit(self.url or "")
        if parts.path not in ("", "/") or parts.query or parts.fragment:
            raise ValidationError(
                {"url": "Just the website's address, without a page path."}
            )

    def save(self, *args, **kwargs):
        self.url = normalize_origin(self.url)
        super().save(*args, **kwargs)


def media_for_speakers(conference):
    """Whether speakers in ``conference`` upload and see shared files
    (design §8.8); off with no conference, no settings row, or the switch
    off. Organizers are not gated by this."""
    if conference is None:
        return False
    return SpeakerSettings.objects.filter(
        conference=conference, media_for_speakers=True
    ).exists()


def speaker_module_enabled(conference):
    """Whether the speaker module is switched on for ``conference``.

    False when there is no conference, no settings row, or the flag is off, so
    a freshly created edition is off until an organizer opts in.
    """
    if conference is None:
        return False
    return SpeakerSettings.objects.filter(
        conference=conference, speaker_module_enabled=True
    ).exists()


class ActivityLog(TimestampedModel):
    """What happened to a speaker-portal record, by whom (or automatically).

    ``actor`` is null for things the portal did on its own ("pretix order
    paid, registration marked done"). ``target`` is any speakers model.
    """

    conference = models.ForeignKey(
        "portal.Conference",
        on_delete=models.PROTECT,
        related_name="speaker_activity",
    )
    actor = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="speaker_activity",
    )
    action = models.CharField(max_length=64)
    message = models.TextField(blank=True)
    data = models.JSONField(default=dict, blank=True)
    content_type = models.ForeignKey(
        ContentType, on_delete=models.CASCADE, null=True, blank=True
    )
    object_id = models.PositiveBigIntegerField(null=True, blank=True)
    target = GenericForeignKey("content_type", "object_id")

    class Meta:
        ordering = ["-creation_date", "-id"]
        indexes = [models.Index(fields=["content_type", "object_id"])]

    def __str__(self):
        who = self.actor.username if self.actor else "portal"
        return f"{who}: {self.action}"

    @classmethod
    def record(cls, conference, action, *, target=None, actor=None, message="", **data):
        """Write one entry. ``actor=None`` marks an automatic event."""
        entry = cls(
            conference=conference,
            action=action,
            actor=actor,
            message=message,
            data=data,
        )
        if target is not None:
            entry.target = target
        entry.save()
        return entry

    @classmethod
    def for_target(cls, target):
        """Entries about one record, newest first."""
        return cls.objects.filter(
            content_type=ContentType.objects.get_for_model(target),
            object_id=target.pk,
        ).select_related("actor")


class Room(TimestampedModel):
    """A room of the venue the schedule can place sessions in (design §8.5).

    Deliberately generic: for an online edition a room is typically a
    Discord channel (``url`` and ``discord_id`` record which one, both
    created on Discord by hand, and the public API returns both for the
    Discord bot), but nothing else in the portal cares where the room
    actually is.
    """

    conference = models.ForeignKey(
        "portal.Conference",
        on_delete=models.PROTECT,
        related_name="rooms",
    )
    name = models.CharField(max_length=100)
    discord_id = models.CharField(
        max_length=32,
        blank=True,
        validators=[validate_discord_id],
        help_text="The numeric Discord channel id, when the room is one.",
    )
    url = models.URLField(blank=True)
    kind = models.CharField(
        max_length=8, choices=RoomKind.choices, default=RoomKind.STAGE
    )
    is_active = models.BooleanField(default=True)

    class Meta:
        ordering = ["name"]
        constraints = [
            models.UniqueConstraint(
                fields=["conference", "name"], name="speakers_room_name_per_edition"
            )
        ]

    def __str__(self):
        return self.name


def volunteer_discord_username(user_id):
    """The Discord username this person gave as a volunteer, newest edition
    first, or "" when they never did.

    A volunteer who also speaks is asked once: the volunteer profile is the
    copy they maintain (it is required there), and their presenter rows
    follow it (``speakers.receivers.follow_volunteer_discord``).
    """
    if user_id is None:
        return ""
    return (
        VolunteerProfile.objects.filter(user=user_id)
        .exclude(discord_username="")
        .order_by("-conference__year")
        .values_list("discord_username", flat=True)
        .first()
        or ""
    )


class Presenter(TimestampedModel):
    """A person, independent of any session (design §8.2).

    ``user`` is linked when the invitation is accepted; a presenter can be
    added, scheduled and listed before they ever log in.
    """

    conference = models.ForeignKey(
        "portal.Conference",
        on_delete=models.PROTECT,
        related_name="presenters",
    )
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="presenter_profiles",
    )
    liaison = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="liaison_for_presenters",
        help_text="The organizer or volunteer looking after this presenter.",
    )
    display_name = models.CharField(max_length=200)
    slug = models.SlugField(max_length=SLUG_MAX_LENGTH, blank=True)
    email = models.EmailField(help_text="Invitation and reminder target.")
    pronouns = models.CharField(max_length=50, blank=True)
    bio_md = models.TextField("bio", blank=True, help_text="Markdown.")
    headshot = models.ImageField(upload_to="speakers/headshots/", blank=True)
    location = models.CharField(max_length=200, blank=True)
    timezone = models.CharField(
        max_length=64, default="UTC", validators=[validate_timezone]
    )
    website_url = models.URLField(blank=True)
    github_username = models.CharField(max_length=39, blank=True)
    mastodon_url = models.URLField(blank=True)
    linkedin_url = models.URLField(blank=True)
    bluesky_username = models.CharField(max_length=100, blank=True)
    discord_username = models.CharField(
        max_length=32,
        blank=True,
        default="",
        db_default="",
        validators=[validate_discord_username],
        help_text="For the speaker role and channel on the conference Discord. "
        "Never shown on the public site.",
    )
    is_public = models.BooleanField(
        default=True,
        help_text="Off hides the bio, headshot and links on the public site; "
        "the name still appears on their sessions.",
    )
    password_reminder_dismissed = models.BooleanField(
        default=False,
        db_default=False,
        help_text="The presenter chose to keep signing in with emailed codes.",
    )
    pretix_order = models.ForeignKey(
        "attendee.PretixOrder",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="linked_presenters",
        help_text="Manual link when the presenter registered under another "
        "email address; wins over email matching.",
    )

    objects = PresenterQuerySet.as_manager()

    class Meta:
        ordering = ["display_name"]
        constraints = [
            models.UniqueConstraint(
                fields=["conference", "email"],
                name="speakers_presenter_email_per_edition",
            ),
            models.UniqueConstraint(
                fields=["conference", "slug"],
                name="speakers_presenter_slug_per_edition",
            ),
        ]

    def __str__(self):
        return self.display_name

    def clean(self):
        # Before validate_constraints runs, so "Ada@Example.com" collides
        # with "ada@example.com" in the form instead of on the database.
        self.email = self.email.strip().lower()
        super().clean()
        _validate_slug(self, Presenter, "presenter")

    def save(self, *args, **kwargs):
        self.email = self.email.strip().lower()
        if not self.slug:
            self.slug = _unique_slug(
                Presenter, self.conference, self.display_name, exclude_pk=self.pk
            )
        super().save(*args, **kwargs)

    @property
    def tzinfo(self):
        return zoneinfo.ZoneInfo(self.timezone)

    def get_absolute_url(self):
        return reverse("speakers:presenter_detail", kwargs={"slug": self.slug})

    @property
    def volunteer_discord_username(self):
        """The Discord username from this person's volunteer profile, or ""
        (see ``volunteer_discord_username``)."""
        return volunteer_discord_username(self.user_id)

    @property
    def identity_locked(self):
        """Display name and address freeze once any of this presenter's
        sessions is scheduled: the schedule and its links carry both."""
        return self.session_presenters.filter(
            session__status__in=IDENTITY_LOCKED_STATUSES
        ).exists()

    @property
    def latest_invitation(self):
        """Newest invitation, from the listing prefetch when available."""
        history = getattr(self, "invitation_history", None)
        if history is None:
            return self.invitations.order_by("-creation_date", "-id").first()
        return history[0] if history else None

    @property
    def is_onboarded(self):
        """Whether they are on the program: a confirmed link to a session,
        or an accepted general invitation.

        Someone whose proposal is pending or turned down has a presenter
        row and an account, but no session of the conference's, so the
        speaker area is not theirs yet.
        """
        # The one place the rule is written: ``PresenterQuerySet.onboarded``.
        return type(self).objects.filter(pk=self.pk).onboarded().exists()

    @property
    def liaison_email(self):
        """The liaison's address, when they have one with an address."""
        return self.liaison.email if self.liaison and self.liaison.email else ""


class PresenterRole(TimestampedModel):
    """What a person is on a session: presenter, panelist, host... (design
    §8.3). Rows per edition, seeded from ``program_types.DEFAULT_ROLES``;
    organizers can add more. ``code`` is the stable key seeds and clones use.
    """

    conference = models.ForeignKey(
        "portal.Conference",
        on_delete=models.CASCADE,
        related_name="presenter_roles",
    )
    code = models.CharField(
        max_length=32, help_text="Stable key, e.g. PANELIST; upper case."
    )
    name = models.CharField(max_length=60)
    email_word = models.CharField(
        max_length=40,
        default="speaker",
        help_text='How emails address them: "thank you for being a <word>".',
    )
    sort_order = models.PositiveSmallIntegerField(default=100)
    is_active = models.BooleanField(
        default=True,
        help_text="Inactive roles are kept on existing rows but not offered.",
    )

    class Meta:
        ordering = ["sort_order", "name"]
        constraints = [
            models.UniqueConstraint(
                fields=["conference", "code"], name="speakers_role_code_per_edition"
            )
        ]

    def __str__(self):
        return self.name

    def clean(self):
        # Before validate_constraints, so "panelist" collides with PANELIST
        # in the form instead of on the database.
        self.code = self.code.strip().upper()
        super().clean()

    def save(self, *args, **kwargs):
        self.code = self.code.strip().upper()
        super().save(*args, **kwargs)


class SessionType(TimestampedModel):
    """What a schedule row is (design §8.1): workshop, panel, break...

    Rows per edition, seeded from ``program_types.DEFAULT_SESSION_TYPES``.
    The code never checks for a particular type; it reads the flags here.
    ``roles`` says who can be on a session of this type, and a type with no
    roles (a break) takes no presenters at all.
    """

    conference = models.ForeignKey(
        "portal.Conference",
        on_delete=models.CASCADE,
        related_name="session_types",
    )
    code = models.CharField(
        max_length=32, help_text="Stable key, e.g. WORKSHOP; upper case."
    )
    name = models.CharField(max_length=60)
    is_content = models.BooleanField(
        default=True,
        help_text="Needs a confirmed presenter to be confirmed. Off for the "
        "opening, breaks and other program items, which are confirmed as created.",
    )
    default_duration_minutes = models.PositiveIntegerField(default=30)
    default_delivery = models.CharField(
        max_length=16, choices=Delivery.choices, default=Delivery.LIVE
    )
    spans_all_rooms = models.BooleanField(
        default=False,
        help_text="On the schedule, takes the whole grid rather than one room.",
    )
    open_for_proposals = models.BooleanField(
        default=False,
        db_default=False,
        help_text="Offered on the propose-a-session form. Off for the types "
        "nobody proposes, such as a break or the opening.",
    )
    roles = models.ManyToManyField(
        PresenterRole,
        blank=True,
        related_name="session_types",
        help_text="Who can be on a session of this type.",
    )
    default_role = models.ForeignKey(
        PresenterRole,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
        help_text="Preselected when adding or inviting a presenter.",
    )
    sort_order = models.PositiveSmallIntegerField(default=100)
    is_active = models.BooleanField(
        default=True,
        help_text="Inactive types are kept on existing sessions but not offered.",
    )

    class Meta:
        ordering = ["sort_order", "name"]
        constraints = [
            models.UniqueConstraint(
                fields=["conference", "code"], name="speakers_type_code_per_edition"
            )
        ]

    def __str__(self):
        return self.name

    def save(self, *args, **kwargs):
        self.code = self.code.strip().upper()
        super().save(*args, **kwargs)

    def clean(self):
        """``default_role`` must be of this edition. Whether it is one of
        ``roles`` is a form-level check (the many-to-many is saved after
        ``full_clean`` in the admin), left to the settings form. The code
        is normalised here so a case variant collides in the form, not on
        the database."""
        self.code = self.code.strip().upper()
        super().clean()
        if (
            self.default_role_id
            and self.default_role.conference_id != self.conference_id
        ):
            raise ValidationError({"default_role": "Pick a role of this edition."})

    @property
    def has_presenters(self):
        """Whether sessions of this type carry people at all."""
        return self.roles.exists()

    def allows(self, role):
        return self.roles.filter(pk=role.pk).exists()


class Session(TimestampedModel):
    """Anything that appears on the schedule (design §8.1).

    Workshops, panels and performances, and also the opening, breaks and
    socials: a break is a session with no presenters.
    """

    conference = models.ForeignKey(
        "portal.Conference",
        on_delete=models.PROTECT,
        related_name="sessions",
    )
    kind = models.ForeignKey(
        SessionType, on_delete=models.PROTECT, related_name="sessions"
    )
    delivery = models.CharField(
        max_length=16,
        choices=Delivery.choices,
        blank=True,
        help_text="Blank takes the type's default; filled in on save.",
    )
    title = models.CharField(max_length=200)
    slug = models.SlugField(max_length=SLUG_MAX_LENGTH, blank=True)
    summary_md = models.TextField("summary", blank=True, help_text="Markdown.")
    outline_md = models.TextField("outline", blank=True, help_text="Markdown.")
    prerequisites_md = models.TextField(
        "prerequisites", blank=True, help_text="Markdown."
    )
    audience_md = models.TextField("audience", blank=True, help_text="Markdown.")
    notes_md = models.TextField(
        "internal notes", blank=True, help_text="Markdown. Never public."
    )
    level = models.CharField(max_length=16, choices=SessionLevel.choices, blank=True)
    language = models.CharField(
        max_length=10, blank=True, help_text="Language code, e.g. en, pt-br."
    )
    duration_minutes = models.PositiveIntegerField(
        null=True, blank=True, help_text="Defaults from the kind when left blank."
    )
    video_length_limit_minutes = models.PositiveIntegerField(null=True, blank=True)
    youtube_url = models.URLField(blank=True)
    youtube_publish_at = models.DateTimeField(null=True, blank=True)
    premiere_location = models.CharField(
        max_length=16,
        choices=PremiereLocation.choices,
        blank=True,
        help_text="Blank uses the edition's default.",
    )
    status = models.CharField(
        max_length=16, choices=SessionStatus.choices, default=SessionStatus.DRAFT
    )
    created_by_presenter = models.BooleanField(
        default=False,
        db_default=False,
        editable=False,
        help_text="A speaker added this session themselves, or proposed it; "
        "organizers did not type it in.",
    )
    is_public = models.BooleanField(
        default=False, help_text="Explicit publish switch (design §11.5)."
    )
    presenters = models.ManyToManyField(
        Presenter, through="SessionPresenter", related_name="sessions", blank=True
    )

    objects = SessionQuerySet.as_manager()

    class Meta:
        ordering = ["title"]
        constraints = [
            models.UniqueConstraint(
                fields=["conference", "slug"], name="speakers_session_slug_per_edition"
            )
        ]

    def __str__(self):
        return self.title

    def save(self, *args, **kwargs):
        if self.duration_minutes is None:
            self.duration_minutes = self.kind.default_duration_minutes
        if not self.delivery:
            self.delivery = self.kind.default_delivery
        if not self.slug:
            self.slug = _unique_slug(
                Session, self.conference, self.title, exclude_pk=self.pk
            )
        super().save(*args, **kwargs)

    def clean(self):
        super().clean()
        _validate_slug(self, Session, "session")
        if self.kind_id and self.kind.conference_id != self.conference_id:
            raise ValidationError({"kind": "Pick a session type of this edition."})
        if self.pk and self.kind_id:
            # Changing the type must not leave anyone in a role it disallows.
            allowed = set(self.kind.roles.values_list("pk", flat=True))
            stuck = [
                link
                for link in self.session_presenters.select_related("presenter", "role")
                if link.role_id not in allowed
            ]
            if stuck:
                names = ", ".join(
                    f"{link.presenter.display_name} ({link.role.name})"
                    for link in stuck
                )
                raise ValidationError(
                    {"kind": f"A {self.kind.name} cannot have: {names}."}
                )

    @property
    def is_content(self):
        """Content types need a presenter to be confirmed; program items don't."""
        return self.kind.is_content

    @property
    def is_pre_recorded(self):
        return self.delivery == Delivery.PRE_RECORDED

    @property
    def effective_premiere_location(self):
        """The session's own choice, else the edition's default."""
        if self.premiere_location:
            return self.premiere_location
        settings_row = SpeakerSettings.objects.filter(
            conference_id=self.conference_id
        ).first()
        if settings_row is None:
            return PremiereLocation.DISCORD
        return settings_row.default_premiere_location

    @property
    def has_slot(self):
        return ScheduleSlot.objects.filter(session=self).exists()

    @property
    def has_published_slot(self):
        """Whether the speakers' schedule carries this session (§10.1)."""
        return PublishedSlot.objects.filter(session=self).exists()

    def get_absolute_url(self):
        return reverse("speakers:session_detail", kwargs={"slug": self.slug})

    @property
    def liaisons(self):
        """Distinct liaisons of this session's presenters, for the list."""
        links = getattr(self, "presenter_links", None)
        if links is None:
            links = self.session_presenters.select_related("presenter__liaison")
        seen = {}
        for link in links:
            liaison = link.presenter.liaison
            if liaison is not None and liaison.pk not in seen:
                seen[liaison.pk] = liaison
        return list(seen.values())

    @property
    def confirmed_presenter_count(self):
        return self.session_presenters.filter(confirmed_at__isnull=False).count()

    # Status transitions. Each checks its precondition and raises
    # TransitionError otherwise; callers decide how to surface that.

    def _require_status(self, *allowed):
        if self.status not in allowed:
            raise TransitionError(
                f"Cannot do that from status {self.get_status_display()}."
            )

    def back_to_draft(self, save=True):
        """INVITED -> DRAFT when the last open invitation is gone."""
        self._require_status(SessionStatus.INVITED)
        self.status = SessionStatus.DRAFT
        if save:
            self.save(update_fields=["status"])

    def mark_invited(self, save=True):
        """DRAFT -> INVITED, when the first invitation goes out."""
        self._require_status(SessionStatus.DRAFT, SessionStatus.INVITED)
        self.status = SessionStatus.INVITED
        if save:
            self.save(update_fields=["status"])

    @property
    def identity_locked(self):
        """Title and address are the speaker's to edit until an organizer
        schedules the session; after that only organizers change them."""
        return self.status in IDENTITY_LOCKED_STATUSES

    @property
    def speaker_status(self):
        """What the status means to the person giving the session.

        "Draft" and "invited" are about the organizers' own work; the
        speaker's question is whether it is happening, and whether anyone
        can see it yet.
        """
        return SPEAKER_STATUS_LABELS.get(
            SessionStatus(self.status), self.get_status_display()
        )

    @property
    def is_a_proposal(self):
        """Still a request rather than a session of the conference's."""
        return self.status in UNACCEPTED_STATUSES

    @property
    def blocking_required_items(self):
        """Open required checklist items that keep this session from CONFIRMED."""
        return self.checklist_items.filter(
            is_required=True, status__in=OPEN_ITEM_STATUSES
        )

    def confirm(self, save=True):
        """-> CONFIRMED. Content kinds need at least one confirmed presenter,
        and no required checklist item may still be open. Sends
        ``session_confirmed`` so the session-scope checklist is created.

        With ``save=False`` only the attribute changes: nothing is written
        and no signal is sent, so no session checklist appears. The caller
        must save and send ``session_confirmed`` itself."""
        self._require_status(SessionStatus.DRAFT, SessionStatus.INVITED)
        if self.is_content and self.confirmed_presenter_count == 0:
            raise TransitionError(
                "A content session needs at least one confirmed presenter."
            )
        if self.pk is not None and self.blocking_required_items.exists():
            titles = ", ".join(
                self.blocking_required_items.values_list("title", flat=True)[:3]
            )
            raise TransitionError(f"Required checklist items are still open: {titles}.")
        self.status = SessionStatus.CONFIRMED
        if save:
            self.save(update_fields=["status"])
            session_confirmed.send(sender=Session, session=self)

    def schedule(self, save=True):
        """CONFIRMED -> SCHEDULED once the published schedule carries it.

        Scheduling means the speakers were told (§10.1): the working grid
        is a draft, and the lock, the checklist lines and the reminders
        all wait for "Confirm schedule".
        """
        self._require_status(SessionStatus.CONFIRMED, SessionStatus.SCHEDULED)
        if not self.has_published_slot:
            raise TransitionError("Confirm the schedule with this session first.")
        self.status = SessionStatus.SCHEDULED
        if save:
            self.save(update_fields=["status"])

    def unschedule(self, save=True):
        """SCHEDULED -> CONFIRMED when the slot is taken away.

        The editor's reverse gear: pulling a session off the grid returns
        it to CONFIRMED, which also reopens the identity fields the
        scheduling had locked (task 2.11). A published session never comes
        back through here: it needs its slot, so the slot removal is
        refused before this is reached.
        """
        self._require_status(SessionStatus.SCHEDULED, SessionStatus.CONFIRMED)
        self.status = SessionStatus.CONFIRMED
        if save:
            self.save(update_fields=["status"])

    def publish(self, save=True):
        """SCHEDULED -> PUBLISHED and flips ``is_public`` on."""
        self._require_status(SessionStatus.SCHEDULED, SessionStatus.PUBLISHED)
        if not self.has_published_slot:
            raise TransitionError(
                "A session needs a confirmed schedule slot to go public."
            )
        self.status = SessionStatus.PUBLISHED
        self.is_public = True
        if save:
            self.save(update_fields=["status", "is_public"])

    def unpublish(self, save=True):
        """PUBLISHED -> SCHEDULED: off the public program. The slot and the
        speakers' published schedule stay as they are."""
        self._require_status(SessionStatus.PUBLISHED, SessionStatus.SCHEDULED)
        self.status = SessionStatus.SCHEDULED
        self.is_public = False
        if save:
            self.save(update_fields=["status", "is_public"])

    def propose(self, save=True):
        """-> PROPOSED, when someone asks for it rather than organizers
        creating it. A session only becomes a proposal on the way in."""
        self._require_status(SessionStatus.DRAFT, SessionStatus.PROPOSED)
        self.status = SessionStatus.PROPOSED
        self.created_by_presenter = True
        if save:
            self.save(update_fields=["status", "created_by_presenter"])

    def approve(self, save=True):
        """PROPOSED or REJECTED -> DRAFT. From here it is an ordinary session.

        The presenter's own confirmation, their checklists and the
        confirmation attempt are the acceptance path's job
        (``services.approve_proposal``), which is the same one an accepted
        invitation takes.
        """
        self._require_status(
            SessionStatus.PROPOSED, SessionStatus.REJECTED, SessionStatus.DRAFT
        )
        self.status = SessionStatus.DRAFT
        if save:
            self.save(update_fields=["status"])

    def reject(self, save=True):
        """PROPOSED -> REJECTED. The row stays: it is a record of an answer
        given, and the proposer can still read what they sent."""
        self._require_status(SessionStatus.PROPOSED, SessionStatus.REJECTED)
        self.status = SessionStatus.REJECTED
        self.is_public = False
        if save:
            self.save(update_fields=["status", "is_public"])

    def cancel(self, save=True):
        """Any status -> CANCELLED; takes the session off the public site."""
        self.status = SessionStatus.CANCELLED
        self.is_public = False
        if save:
            self.save(update_fields=["status", "is_public"])


class Proposal(TimestampedModel):
    """Someone's request to give a session, and the answer to it.

    The mirror of ``Invitation``: an invitation is the organizers asking a
    person, a proposal is a person asking the organizers. Both end in a
    confirmed ``SessionPresenter`` and a checklist when the answer is yes.

    The session, the presenter and the link all exist from the moment the
    form is submitted, in status ``PROPOSED``; approving moves the session
    to ``DRAFT`` and runs the acceptance path. Nothing here is a copy of
    the session's fields: the proposal carries the review, the session
    carries the content.
    """

    conference = models.ForeignKey(
        "portal.Conference",
        on_delete=models.PROTECT,
        related_name="proposals",
        editable=False,
    )
    session = models.OneToOneField(
        Session, on_delete=models.CASCADE, related_name="proposal"
    )
    presenter = models.ForeignKey(
        Presenter, on_delete=models.CASCADE, related_name="proposals"
    )
    decision = models.CharField(
        max_length=16,
        choices=ProposalDecision.choices,
        default=ProposalDecision.PENDING,
        db_default=ProposalDecision.PENDING,
    )
    submitted_at = models.DateTimeField(default=timezone.now)
    decided_at = models.DateTimeField(null=True, blank=True)
    decided_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
    )

    class Meta:
        ordering = ["-submitted_at", "-id"]

    def __str__(self):
        return f"{self.presenter.display_name}: {self.session.title}"

    def save(self, *args, **kwargs):
        """The edition comes from the session, never from the caller."""
        self.conference_id = self.session.conference_id
        super().save(*args, **kwargs)

    @property
    def is_pending(self):
        return self.decision == ProposalDecision.PENDING

    @property
    def is_withdrawn(self):
        return self.decision == ProposalDecision.WITHDRAWN

    @property
    def proposer_can_edit(self):
        """Theirs to change: nobody has answered it, or they took it back."""
        return self.decision in PROPOSER_CAN_EDIT

    @property
    def is_rejected(self):
        return self.decision == ProposalDecision.REJECTED

    @property
    def can_be_approved(self):
        """Yes is still available, including on one already turned down."""
        return self.decision in CAN_BE_APPROVED

    def decide(self, decision, actor=None):
        """Record the answer. The session transition is the caller's."""
        self.decision = decision
        self.decided_at = timezone.now()
        self.decided_by = actor
        self.save(
            update_fields=["decision", "decided_at", "decided_by", "modified_date"]
        )
        return self


class SessionPresenter(TimestampedModel):
    """Links a presenter to a session with a role (design §8.3)."""

    conference = models.ForeignKey(
        "portal.Conference",
        on_delete=models.PROTECT,
        related_name="session_presenters",
        editable=False,
    )
    session = models.ForeignKey(
        Session, on_delete=models.CASCADE, related_name="session_presenters"
    )
    presenter = models.ForeignKey(
        Presenter, on_delete=models.CASCADE, related_name="session_presenters"
    )
    role = models.ForeignKey(
        PresenterRole, on_delete=models.PROTECT, related_name="session_presenters"
    )
    order = models.PositiveSmallIntegerField(default=0)
    is_required = models.BooleanField(
        default=True,
        help_text="The session is only confirmed once every required presenter "
        "has accepted.",
    )
    confirmed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["order", "id"]
        constraints = [
            models.UniqueConstraint(
                fields=["session", "presenter"],
                name="speakers_presenter_once_per_session",
            )
        ]

    def __str__(self):
        return f"{self.presenter} ({self.role}) on {self.session}"

    def clean(self):
        super().clean()
        if self.session_id is None or self.presenter_id is None:
            return  # a form with a missing field reports that itself
        if self.session.conference_id != self.presenter.conference_id:
            raise ValidationError(
                "The session and the presenter belong to different editions."
            )
        if self.role_id is None:
            return  # the field itself already failed validation
        if self.role.conference_id != self.session.conference_id:
            raise ValidationError({"role": "Pick a role of this edition."})
        if not self.session.kind.allows(self.role):
            raise ValidationError(
                {
                    "role": f"A {self.session.kind.name} cannot have a "
                    f"{self.role.name.lower()}."
                }
            )

    def save(self, *args, **kwargs):
        self.clean()
        self.conference_id = self.session.conference_id
        super().save(*args, **kwargs)

    @property
    def is_confirmed(self):
        return self.confirmed_at is not None

    def confirm(self, when=None):
        """Record the presenter's acceptance."""
        self.confirmed_at = when or timezone.now()
        self.save(update_fields=["confirmed_at"])


class ScheduleSlot(TimestampedModel):
    """When and where a session happens (design §8.5).

    ``room`` null means every room: the opening or a break spans the
    whole grid. ``clean()`` refuses a slot whose window collides with
    another on the grid; a presenter booked twice at once is a warning
    (``presenter_clashes``), never an error, because a moderator moving
    between rooms is legitimate.
    """

    conference = models.ForeignKey(
        "portal.Conference",
        on_delete=models.PROTECT,
        related_name="schedule_slots",
        editable=False,
    )
    session = models.OneToOneField(
        Session, on_delete=models.CASCADE, related_name="slot"
    )
    room = models.ForeignKey(
        Room,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="slots",
    )
    start_utc = models.DateTimeField()
    end_utc = models.DateTimeField(
        blank=True, help_text="Defaults to start plus the session duration."
    )

    class Meta:
        ordering = ["start_utc"]

    def __str__(self):
        return f"{self.session} at {self.start_utc:%Y-%m-%d %H:%M} UTC"

    def clean(self):
        """Refuse a slot that collides with another (design §8.5).

        The window must end after it starts, and may not share a room
        with another slot, nor cross an every-room band, except that two
        program-kind bands may coexist. A session still waiting for an
        answer cannot hold a slot at all: the overlap rules look through
        PROPOSED and REJECTED on the other side, which is only safe
        while nothing in those statuses can reach the grid, and
        ``approve()`` would otherwise carry a quietly conflicting slot
        straight onto it.
        """
        if self.session_id is None or self.start_utc is None:
            return
        # The grid works in whole minutes; the admin form and the PATCH
        # endpoint accept seconds, which would otherwise ride into every
        # row time derived from the slot.
        self.start_utc = self.start_utc.replace(second=0, microsecond=0)
        if self.end_utc:
            self.end_utc = self.end_utc.replace(second=0, microsecond=0)
        if self.session.status in UNACCEPTED_STATUSES:
            raise ValidationError(
                "This session is waiting for an answer; approve the "
                "proposal before scheduling it."
            )
        if not self.end_utc:
            self.end_utc = self.start_utc + timedelta(
                minutes=self.session.duration_minutes
            )
        if self.end_utc <= self.start_utc:
            raise ValidationError({"end_utc": "The slot must end after it starts."})
        clash = self.conflicts().first()
        if clash is not None:
            raise ValidationError(
                f'This time overlaps "{clash.session.title}" '
                f"({clash.start_utc:%H:%M} to {clash.end_utc:%H:%M} UTC)."
            )

    def save(self, *args, **kwargs):
        # Unconditional on purpose, so objects.create and the editor's
        # endpoints are validated too; an admin form has already run
        # full_clean, and the second pass is cheap and harmless.
        self.clean()
        self.conference_id = self.session.conference_id
        super().save(*args, **kwargs)

    def overlapping(self):
        """Other sessions' slots sharing any time with this one, this edition.

        A cancelled session's slot stays as a record but frees its time, so
        it and the never-scheduled proposal statuses are looked through.
        """
        return (
            ScheduleSlot.objects.filter(
                conference_id=self.session.conference_id,
                start_utc__lt=self.end_utc,
                end_utc__gt=self.start_utc,
            )
            .exclude(session_id=self.session_id)
            .exclude(session__status__in=OFF_SCHEDULE_STATUSES)
            .select_related("session__kind", "room")
        )

    def conflicts(self):
        """The overlapping slots this one may not share the grid with.

        In a room: the same room and every band that spans them all.
        Spanning every room: everything, except other program-kind bands
        when this session is a program kind too (the closing can run over
        a social).
        """
        overlapping = self.overlapping()
        if self.room_id is not None:
            return overlapping.filter(
                models.Q(room_id=self.room_id) | models.Q(room__isnull=True)
            )
        if self.session.is_content:
            return overlapping
        return overlapping.exclude(room__isnull=True, session__kind__is_content=False)

    def presenter_clashes(self):
        """This session's presenters already booked in an overlapping slot.

        Material for a warning, never an error (design §8.5): the links on
        the other sessions, for the editor to point at.
        """
        own = SessionPresenter.objects.filter(session_id=self.session_id).values(
            "presenter_id"
        )
        return (
            SessionPresenter.objects.filter(
                presenter_id__in=own,
                session__slot__in=self.overlapping().values("pk"),
            )
            .select_related("presenter", "session")
            .order_by("presenter__display_name", "session__title")
        )


class PublishedSlot(TimestampedModel):
    """The schedule as the speakers last saw it (design §10.1).

    A snapshot of the working slot, written only by "Confirm schedule":
    the working grid (``ScheduleSlot``) is the organizers' draft, and
    nothing a speaker reads — their schedule page, the checklist rules,
    the calendar feeds, later the public program — looks anywhere but
    here. ``ics_sequence`` counts the published moves of this session,
    which is the feeds' SEQUENCE.
    """

    conference = models.ForeignKey(
        "portal.Conference",
        on_delete=models.PROTECT,
        related_name="published_slots",
        editable=False,
    )
    session = models.OneToOneField(
        Session, on_delete=models.CASCADE, related_name="published_slot"
    )
    room = models.ForeignKey(
        Room,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="published_slots",
    )
    start_utc = models.DateTimeField()
    end_utc = models.DateTimeField()
    published_at = models.DateTimeField()
    ics_sequence = models.PositiveIntegerField(default=0, db_default=0)

    class Meta:
        ordering = ["start_utc"]

    def __str__(self):
        return f"{self.session} published for {self.start_utc:%Y-%m-%d %H:%M} UTC"

    def save(self, *args, **kwargs):
        self.conference_id = self.session.conference_id
        super().save(*args, **kwargs)

    def matches(self, slot):
        """Whether the working slot still says what the speakers see."""
        return (
            self.room_id == slot.room_id
            and self.start_utc == slot.start_utc
            and self.end_utc == slot.end_utc
        )


class InvitationStatus(models.TextChoices):
    DRAFT = "DRAFT", "Not sent"
    SENT = "SENT", "Sent"
    OPENED = "OPENED", "Opened"
    ACCEPTED = "ACCEPTED", "Accepted"
    DECLINED = "DECLINED", "Declined"
    EXPIRED = "EXPIRED", "Expired"
    CANCELLED = "CANCELLED", "Cancelled"


class Invitation(TimestampedModel):
    """An organizer inviting a presenter, usually to one session (design §8.4).

    ``session`` is null when a panelist is invited to the conference generally.
    The email carries a signed, single-use token that ``send()`` regenerates
    every time, so a resend invalidates the previous link. Timestamps record
    the journey so the sessions list can say "invited 9 days ago, not yet
    accepted".
    """

    TOKEN_MAX_AGE = timedelta(days=14)

    conference = models.ForeignKey(
        "portal.Conference",
        on_delete=models.PROTECT,
        related_name="speaker_invitations",
        editable=False,
    )
    presenter = models.ForeignKey(
        Presenter, on_delete=models.CASCADE, related_name="invitations"
    )
    session = models.ForeignKey(
        Session,
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="invitations",
    )
    invited_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="sent_speaker_invitations",
    )
    message_md = models.TextField(
        "personal message", blank=True, help_text="Markdown, included in the email."
    )
    token = models.CharField(max_length=64, blank=True, editable=False)
    sent_to = models.EmailField(
        blank=True,
        editable=False,
        help_text="The address the current link went to. Accepting verifies "
        "this address, not whatever the presenter's email says later.",
    )
    sent_at = models.DateTimeField(null=True, blank=True)
    expires_at = models.DateTimeField(null=True, blank=True)
    opened_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text="First visit of the link. A soft signal only: mail scanners "
        'and link previews open links too, so never nag on "not opened".',
    )
    accepted_at = models.DateTimeField(null=True, blank=True)
    declined_at = models.DateTimeField(null=True, blank=True)
    cancelled_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-creation_date", "-id"]

    def __str__(self):
        target = self.session or self.conference
        return f"Invitation for {self.presenter} to {target}"

    def clean(self):
        super().clean()
        if self.session is not None and (
            self.session.conference_id != self.presenter.conference_id
        ):
            raise ValidationError(
                "The session and the presenter belong to different editions."
            )

    def save(self, *args, **kwargs):
        self.clean()
        self.conference_id = self.presenter.conference_id
        super().save(*args, **kwargs)

    @property
    def status(self):
        if self.accepted_at:
            return InvitationStatus.ACCEPTED
        if self.declined_at:
            return InvitationStatus.DECLINED
        if self.cancelled_at:
            return InvitationStatus.CANCELLED
        if self.sent_at is None:
            return InvitationStatus.DRAFT
        if self.expires_at and self.expires_at < timezone.now():
            return InvitationStatus.EXPIRED
        if self.opened_at:
            return InvitationStatus.OPENED
        return InvitationStatus.SENT

    @property
    def is_open(self):
        """Still waiting for an answer and usable."""
        return self.status in (InvitationStatus.SENT, InvitationStatus.OPENED)

    def issue_token(self, now=None):
        """Mint a fresh token and expiry; the previous link stops working."""
        now = now or timezone.now()
        self.token = secrets.token_urlsafe(32)
        self.sent_to = self.presenter.email
        self.sent_at = now
        self.expires_at = now + self.TOKEN_MAX_AGE
        self.opened_at = None
        self.declined_at = None
        self.cancelled_at = None


class ChecklistTemplate(TimestampedModel):
    """An organizer-defined checklist (design §9.1).

    Presenter scope is keyed by session kind and role and instantiated once
    per presenter per session; session scope is keyed by kind and delivery
    and instantiated once per session.
    """

    conference = models.ForeignKey(
        "portal.Conference",
        on_delete=models.PROTECT,
        related_name="checklist_templates",
    )
    scope = models.CharField(max_length=16, choices=ChecklistScope.choices)
    name = models.CharField(max_length=100)
    kind = models.ForeignKey(
        SessionType,
        on_delete=models.PROTECT,
        related_name="checklist_templates",
        null=True,
        blank=True,
        help_text="Not used by the general (every presenter) template.",
    )
    role = models.ForeignKey(
        PresenterRole,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="checklist_templates",
        help_text="Presenter templates only.",
    )
    delivery = models.CharField(
        max_length=16,
        choices=Delivery.choices,
        blank=True,
        help_text="Session scope only.",
    )
    is_active = models.BooleanField(default=True)

    class Meta:
        ordering = ["scope", "kind", "role", "delivery"]
        constraints = [
            models.UniqueConstraint(
                fields=["conference", "scope", "kind", "role", "delivery"],
                nulls_distinct=False,
                name="speakers_template_key_per_edition",
            )
        ]

    def __str__(self):
        return self.name

    def clean(self):
        super().clean()
        if self.scope == ChecklistScope.GENERAL:
            if self.kind_id or self.role_id or self.delivery:
                raise ValidationError(
                    {"kind": "The general template has no kind, role or delivery."}
                )
            return
        if not self.kind_id:
            raise ValidationError({"kind": "Pick the session kind."})
        if self.scope == ChecklistScope.PRESENTER and not self.role_id:
            raise ValidationError({"role": "Presenter templates need a role."})
        if self.scope == ChecklistScope.SESSION and not self.delivery:
            raise ValidationError({"delivery": "Session templates need a delivery."})
        if self.scope == ChecklistScope.PRESENTER and self.delivery:
            raise ValidationError({"delivery": "Only session templates use delivery."})
        if self.scope == ChecklistScope.SESSION and self.role_id:
            raise ValidationError({"role": "Only presenter templates use a role."})
        if self.kind_id and self.kind.conference_id != self.conference_id:
            raise ValidationError({"kind": "Pick a session type of this edition."})
        if self.role_id and self.role.conference_id != self.conference_id:
            raise ValidationError({"role": "Pick a role of this edition."})

    @property
    def is_general(self):
        return self.scope == ChecklistScope.GENERAL

    @classmethod
    def for_general(cls, conference):
        """The active every-presenter template, or None."""
        return cls.objects.filter(
            conference=conference, scope=ChecklistScope.GENERAL, is_active=True
        ).first()

    def save(self, *args, **kwargs):
        self.clean()
        super().save(*args, **kwargs)

    @classmethod
    def for_presenter(cls, session, role):
        """The active presenter-scope template for this session type and role."""
        return cls.objects.filter(
            conference_id=session.conference_id,
            scope=ChecklistScope.PRESENTER,
            kind=session.kind,
            role=role,
            is_active=True,
        ).first()

    @classmethod
    def for_session(cls, session):
        """The active session-scope template for this session's type and delivery."""
        return cls.objects.filter(
            conference_id=session.conference_id,
            scope=ChecklistScope.SESSION,
            kind=session.kind,
            delivery=session.delivery,
            is_active=True,
        ).first()


class ReadinessGate(TimestampedModel):
    """A switch organizers flip when work the portal cannot see is done.

    A checklist line waits on a gate when nothing in the database can
    answer whether it can be started: the tech check nobody can book until
    the team has the equipment, the asset upload that waits on a portal
    feature. One flip opens every line waiting on it. Gates are rows per
    edition, matched by ``code`` when a template clones forward, so adding
    one is data rather than a deploy.
    """

    conference = models.ForeignKey(
        "portal.Conference",
        on_delete=models.PROTECT,
        related_name="readiness_gates",
    )
    code = models.SlugField(max_length=40)
    name = models.CharField(
        max_length=100, help_text="What organizers call it on the gates page."
    )
    waiting_note = models.CharField(
        max_length=120,
        help_text="What a speaker reads while it is shut, e.g. "
        '"booking opens later".',
    )
    description = models.TextField(blank=True, default="", db_default="")
    is_open = models.BooleanField(default=False, db_default=False)
    opened_at = models.DateTimeField(null=True, blank=True)
    opened_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
    )

    class Meta:
        ordering = ["name", "id"]
        constraints = [
            models.UniqueConstraint(
                fields=["conference", "code"], name="speakers_gate_code_per_edition"
            )
        ]

    def __str__(self):
        return self.name

    def set_open(self, is_open, actor=None):
        """Open or shut the gate, recording who did it. Returns whether the
        gate moved, so the caller only re-evaluates when it did."""
        if self.is_open == is_open:
            return False
        self.is_open = is_open
        self.opened_at = timezone.now() if is_open else None
        self.opened_by = actor if is_open else None
        self.save(update_fields=["is_open", "opened_at", "opened_by", "modified_date"])
        return True


class ChecklistTemplateItem(TimestampedModel):
    """One line of a template (design §9.1 table)."""

    template = models.ForeignKey(
        ChecklistTemplate, on_delete=models.CASCADE, related_name="items"
    )
    order = models.PositiveSmallIntegerField(default=0)
    owner = models.CharField(max_length=16, choices=ItemOwner.choices)
    title = models.CharField(max_length=200)
    description_md = models.TextField(blank=True, help_text="Markdown.")
    due_anchor = models.CharField(max_length=32, choices=DueAnchor.choices, blank=True)
    due_offset_days = models.IntegerField(
        default=0,
        help_text="Days after the invitation is accepted, or days before the "
        "conference or session starts.",
    )
    auto_complete_rule = models.CharField(
        max_length=32, choices=AutoRule.choices, blank=True
    )
    requires_asset_kind = models.CharField(
        max_length=16, choices=MediaKind.choices, blank=True
    )
    requires_asset_language = models.CharField(
        max_length=10,
        blank=True,
        help_text=f'A language code, or "{SESSION_LANGUAGE}" for the session language.',
    )
    requires_handbook = models.SlugField(
        max_length=40,
        blank=True,
        default="",
        db_default="",
        help_text=f'Guide key for the "read the guide" rule; blank means "{DEFAULT_GUIDE_KEY}".',
    )
    per_translation_language = models.BooleanField(
        default=False,
        help_text="Instantiate one item per translation language of the edition.",
    )
    once_per_presenter = models.BooleanField(
        default=False,
        db_default=False,
        help_text="One item per presenter, not one per session (for lines in a "
        "per-session template, e.g. read the workshop guide).",
    )
    is_required = models.BooleanField(
        default=False, help_text="Required items gate the session being confirmed."
    )
    assignee_default = models.CharField(
        max_length=16,
        choices=AssigneeDefault.choices,
        default=AssigneeDefault.UNASSIGNED,
        help_text="Organizer items only.",
    )
    default_team_name = models.CharField(
        max_length=40,
        blank=True,
        default="",
        db_default="",
        help_text='With "A named team": the team\'s name, matched per edition '
        "so templates clone forward.",
    )
    # What has to be true before anyone can start this line (design §9.3a).
    # Any of the three may be set; the item waits while any one of them says
    # so, and an organizer override outranks all of them.
    ready_rule = models.CharField(
        max_length=32,
        choices=ReadyRule.choices,
        blank=True,
        default="",
        db_default="",
        help_text="Wait for something the portal can check.",
    )
    ready_gate_code = models.SlugField(
        max_length=40,
        blank=True,
        default="",
        db_default="",
        help_text="Wait for a gate organizers flip, matched per edition by "
        "code so templates clone forward.",
    )
    waits_for = models.ForeignKey(
        "self",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="blocks",
        help_text="Wait for the item made from another line, for the same "
        "presenter, to be done.",
    )
    waiting_note = models.CharField(
        max_length=120,
        blank=True,
        default="",
        db_default="",
        help_text="What the speaker reads while it waits; blank uses the "
        "source's own wording.",
    )

    class Meta:
        ordering = ["order", "id"]

    def __str__(self):
        return self.title

    @property
    def is_general(self):
        """Creates items with no session: general template, or once per presenter."""
        return self.once_per_presenter or (
            self.template_id is not None and self.template.is_general
        )

    def clean(self):
        super().clean()
        if self.is_general and self.due_anchor == DueAnchor.SESSION_START:
            raise ValidationError(
                {
                    "due_anchor": "An item that is not per session cannot be due before a session."
                }
            )
        if self.assignee_default == AssigneeDefault.TEAM and not self.default_team_name:
            raise ValidationError({"default_team_name": "Name the team."})
        if self.auto_complete_rule and self.auto_complete_rule not in AutoRule.values:
            raise ValidationError(
                {"auto_complete_rule": f"Unknown rule {self.auto_complete_rule!r}."}
            )
        self._reject_wait_cycle()
        if self.requires_asset_kind and not self.auto_complete_rule:
            raise ValidationError(
                {
                    "auto_complete_rule": (
                        "An item that requires an asset needs a rule; "
                        'pick "Asset exists".'
                    )
                }
            )

    def _reject_wait_cycle(self):
        """A line may not wait, directly or through others, on itself.

        Nothing recurses at evaluation time, so a cycle does not crash: it
        leaves every line in it waiting forever with no sign of why. Refuse
        it where someone can still see what they did.
        """
        seen = {self.pk} if self.pk else set()
        node = self.waits_for
        while node is not None:
            if node.pk in seen:
                raise ValidationError(
                    {"waits_for": "These lines would wait on each other."}
                )
            seen.add(node.pk)
            node = node.waits_for

    def save(self, *args, **kwargs):
        self.clean()
        super().save(*args, **kwargs)

    @property
    def is_automatic(self):
        return bool(self.auto_complete_rule)

    def due_date(
        self, *, invitation_accepted=None, conference_start=None, session_start=None
    ):
        """The due date for one instance, or None when the anchor is unknown.

        ``invitation_accepted`` adds the offset; the two start anchors
        subtract it (the offset is "days before").
        """
        if self.due_anchor == DueAnchor.INVITATION_ACCEPTED:
            base, sign = invitation_accepted, 1
        elif self.due_anchor == DueAnchor.CONFERENCE_START:
            base, sign = conference_start, -1
        elif self.due_anchor == DueAnchor.SESSION_START:
            base, sign = session_start, -1
        else:
            return None
        if base is None:
            return None
        if hasattr(base, "date"):
            base = base.date()
        return base + timedelta(days=sign * self.due_offset_days)


class ChecklistItem(TimestampedModel):
    """One instantiated checklist line (design §9.2).

    Presenter-scope items carry both ``presenter`` and ``session``;
    session-scope items only ``session``. ``template_item`` is null for
    one-off items organizers add by hand. Everything the template said is
    copied onto the instance so later template edits change nothing here
    unless an organizer back-fills them.
    """

    conference = models.ForeignKey(
        "portal.Conference",
        on_delete=models.PROTECT,
        related_name="checklist_items",
    )
    template_item = models.ForeignKey(
        ChecklistTemplateItem,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="instances",
    )
    presenter = models.ForeignKey(
        Presenter,
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="checklist_items",
    )
    session = models.ForeignKey(
        Session,
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="checklist_items",
    )
    order = models.PositiveSmallIntegerField(default=0)
    owner = models.CharField(max_length=16, choices=ItemOwner.choices)
    title = models.CharField(max_length=200)
    description_md = models.TextField(blank=True)
    status = models.CharField(
        max_length=16, choices=ItemStatus.choices, default=ItemStatus.TODO
    )
    due_date = models.DateField(null=True, blank=True)
    assignee = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="assigned_checklist_items",
    )
    team = models.ForeignKey(
        "volunteer.Team",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="checklist_items",
        help_text="An item is owned by a person or by a team, not both.",
    )
    completed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
    )
    completed_at = models.DateTimeField(null=True, blank=True)
    note = models.TextField(blank=True)
    is_required = models.BooleanField(default=False)
    auto_complete_rule = models.CharField(
        max_length=32, choices=AutoRule.choices, blank=True
    )
    requires_asset_kind = models.CharField(
        max_length=16, choices=MediaKind.choices, blank=True
    )
    requires_asset_language = models.CharField(max_length=10, blank=True)
    requires_handbook = models.SlugField(
        max_length=40, blank=True, default="", db_default=""
    )
    # Copied from the template line: what has to be true before anyone can
    # start this item, and what the speaker reads while it waits.
    ready_rule = models.CharField(
        max_length=32, choices=ReadyRule.choices, blank=True, default="", db_default=""
    )
    # The code the line named, and the gate it resolves to. The code is
    # what the item carries: a gate added later attaches to items that
    # already exist, and deleting a gate puts them back to waiting rather
    # than opening them.
    ready_gate_code = models.SlugField(
        max_length=40, blank=True, default="", db_default=""
    )
    ready_gate = models.ForeignKey(
        ReadinessGate,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="items",
    )
    waits_for_line = models.ForeignKey(
        ChecklistTemplateItem,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="blocked_instances",
        help_text="The line whose item this one waits for; resolved to the "
        "item itself once that item exists.",
    )
    waits_for = models.ForeignKey(
        "self",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="blocks",
    )
    template_waiting_note = models.CharField(
        max_length=120, blank=True, default="", db_default=""
    )
    # Written by the readiness pass, so the digests and the counts can ask
    # the database rather than every item.
    is_waiting = models.BooleanField(default=False, db_default=False)
    waiting_reason = models.CharField(
        max_length=200, blank=True, default="", db_default=""
    )
    ready_override = models.CharField(
        max_length=8,
        choices=ReadyOverride.choices,
        blank=True,
        default="",
        db_default="",
        help_text="An organizer's answer, which outranks every wait source.",
    )
    # Set when a line is added to or changed on an existing checklist; the
    # daily update email clears it (speakers/notices.py).
    pending_notice = models.CharField(
        max_length=8,
        choices=NoticeKind.choices,
        blank=True,
        default="",
        db_default="",
        editable=False,
    )
    pending_since = models.DateTimeField(null=True, blank=True, editable=False)

    class Meta:
        ordering = ["order", "id"]
        constraints = [
            # One instance per template line per presenter/session (and per
            # language for the translate items). Ad-hoc items are exempt.
            models.UniqueConstraint(
                fields=[
                    "template_item",
                    "presenter",
                    "session",
                    "requires_asset_language",
                ],
                name="speakers_item_once_per_target",
                condition=models.Q(template_item__isnull=False),
                nulls_distinct=False,
            ),
            models.CheckConstraint(
                condition=models.Q(presenter__isnull=False)
                | models.Q(session__isnull=False),
                name="speakers_item_has_target",
            ),
        ]

    def __str__(self):
        return self.title

    @property
    def is_automatic(self):
        return bool(self.auto_complete_rule)

    @property
    def guide_key(self):
        return self.requires_handbook or DEFAULT_GUIDE_KEY

    def flag_notice(self, kind):
        """Queue the item for the daily update email; NEW outranks CHANGED."""
        if self.pending_notice == NoticeKind.NEW:
            return
        self.pending_notice = kind
        self.pending_since = timezone.now()

    @property
    def owner_value(self):
        """What the person-or-team select posts for this item."""
        return format_owner(user=self.assignee_id, team=self.team_id)

    @property
    def owner_label(self):
        """Who is on the item: the person, else the team, else empty."""
        if self.assignee_id is not None:
            return self.assignee.get_full_name() or self.assignee.username
        if self.team_id is not None:
            return f"{self.team.short_name} team"
        return ""

    @property
    def is_open(self):
        return self.status in OPEN_ITEM_STATUSES

    @property
    def is_done(self):
        return self.status == ItemStatus.DONE

    @property
    def is_overdue(self):
        """Overdue only counts when someone could have done it: a waiting
        item is never chased."""
        return (
            self.is_open
            and not self.is_waiting
            and self.due_date is not None
            and self.due_date < today()
        )


# What the preview shows as plain text (design §8.8): transcripts, captions,
# notes. Small by nature; the cap keeps a mislabelled upload out of memory.
TEXT_PREVIEW_TYPES = frozenset(
    {"text/vtt", "text/plain", "application/x-subrip", "text/markdown", "text/csv"}
)
TEXT_PREVIEW_SUFFIXES = (".vtt", ".srt", ".txt", ".md", ".csv")
TEXT_PREVIEW_MAX_BYTES = 2 * 1024 * 1024


class MediaAsset(TimestampedModel):
    """A file moving through post-production (design §8.8). Shell for
    Stage 3b: the multipart upload and probing arrive with tasks 4.1-4.3."""

    conference = models.ForeignKey(
        "portal.Conference",
        on_delete=models.PROTECT,
        related_name="media_assets",
        editable=False,
    )
    session = models.ForeignKey(
        Session, on_delete=models.CASCADE, related_name="media_assets"
    )
    kind = models.CharField(max_length=16, choices=MediaKind.choices)
    language = models.CharField(
        max_length=10, blank=True, help_text="Transcripts and translations."
    )
    # Which of several files of one kind this is: promo materials come as
    # square, landscape, vertical, video, gif. Versions count per variant.
    variant = models.CharField(max_length=40, blank=True, default="", db_default="")
    # What the file is about, in a line ("Poster for the panel"). It belongs
    # to the line (kind and language on the session): asked once, copied
    # onto every later version and variant, edited everywhere at once.
    title = models.CharField(max_length=200, blank=True, default="", db_default="")
    # The team's files are theirs until they say otherwise: a shared file
    # shows on the speaker's session page and can be fetched by them.
    shared_with_speaker = models.BooleanField(default=False, db_default=False)
    # When the flag last went on; cleared when it goes off or the version is
    # withdrawn. What the file rows and the daily digest say (design §13.2).
    shared_at = models.DateTimeField(null=True, blank=True)
    version = models.PositiveIntegerField(default=1)
    status = models.CharField(
        max_length=16, choices=MediaStatus.choices, default=MediaStatus.UPLOADING
    )
    file = models.FileField(upload_to="speakers/media/", blank=True)
    # Multipart uploads land in the private media bucket under this key;
    # ``file`` stays for anything attached through the admin.
    # db_default as well as default: the release before this one keeps
    # inserting assets during the rolling deploy (README, "Columns and the
    # deploy window").
    storage_key = models.CharField(
        max_length=500, blank=True, default="", db_default=""
    )
    original_filename = models.CharField(
        max_length=255, blank=True, default="", db_default=""
    )
    content_type = models.CharField(
        max_length=100, blank=True, default="", db_default=""
    )
    size_bytes = models.BigIntegerField(null=True, blank=True)
    duration_seconds = models.PositiveIntegerField(null=True, blank=True)
    # Why the probe could not measure the file, shown on the file rows;
    # empty once it has (probe.py).
    probe_error = models.CharField(
        max_length=500, blank=True, default="", db_default=""
    )
    # Who or what made the file: empty for a person's upload, the engine
    # and model ("faster-whisper/small") for a machine draft, so the pages
    # never pass a draft off as reviewed work (transcription.py).
    generated_by = models.CharField(
        max_length=60, blank=True, default="", db_default=""
    )
    # A small JPEG of an image or a frame of a video, made by the media
    # worker next to the original (thumbnails.py); or why there is none.
    thumbnail_key = models.CharField(
        max_length=500, blank=True, default="", db_default=""
    )
    thumbnail_error = models.CharField(
        max_length=500, blank=True, default="", db_default=""
    )
    notes_md = models.TextField(blank=True, help_text="Reviewer notes. Markdown.")
    uploaded_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="uploaded_media_assets",
    )

    class Meta:
        ordering = ["-version", "-id"]

    def __str__(self):
        return f"{self.get_kind_display()} v{self.version} for {self.session}"

    def save(self, *args, **kwargs):
        self.conference_id = self.session.conference_id
        super().save(*args, **kwargs)

    @property
    def is_ready(self):
        return self.status == MediaStatus.READY

    def download_url(self, ttl=None):
        """A presigned link to the object, for whoever may see the asset; the
        bucket is private so this is the only way at the file."""
        from .media import MediaBucket

        if not self.storage_key:
            return self.file.url if self.file else ""
        return MediaBucket.from_settings().download_url(
            self.storage_key, self.original_filename or None, ttl=ttl
        )

    @property
    def media_type(self):
        """The file's type as best known: what the upload said, else what
        the name suggests."""
        if self.content_type and self.content_type != "application/octet-stream":
            return self.content_type
        guessed, _ = mimetypes.guess_type(
            self.original_filename or self.file.name or ""
        )
        return guessed or ""

    # The image types the preview fold shows. Concrete types, not the
    # family: image/svg+xml is an image that carries script, and served
    # inline from the bucket it would run wherever a browser opens it.
    PREVIEW_IMAGE_TYPES = frozenset(
        {"image/png", "image/jpeg", "image/gif", "image/webp", "image/avif"}
    )

    @property
    def preview_kind(self):
        """``"image"``, ``"video"`` or ``"audio"`` when the browser can show
        the file itself, ``"text"`` for a transcript or another small text
        file the portal shows as plain text (design §8.8, previews); empty
        otherwise. An allowlist: a few bitmap types, video, audio and the
        text types below. Anything else, an HTML file uploaded as "other"
        or an SVG say, is only ever downloaded."""
        media_type = self.media_type
        if media_type in self.PREVIEW_IMAGE_TYPES:
            return "image"
        prefix = media_type.split("/")[0]
        if prefix in ("video", "audio"):
            return prefix
        name = (self.original_filename or "").lower()
        is_text = media_type in TEXT_PREVIEW_TYPES or name.endswith(
            TEXT_PREVIEW_SUFFIXES
        )
        if is_text and (self.size_bytes or 0) <= TEXT_PREVIEW_MAX_BYTES:
            return "text"
        return ""

    @property
    def is_machine_made(self):
        return bool(self.generated_by)

    @property
    def has_thumbnail(self):
        return bool(self.thumbnail_key)

    def thumbnail_url(self, ttl=None):
        """A presigned link the browser shows inline, for the small image;
        empty when there is none yet."""
        from .media import MediaBucket

        if not self.thumbnail_key:
            return ""
        return MediaBucket.from_settings().download_url(
            self.thumbnail_key, ttl=ttl, inline=True, content_type="image/jpeg"
        )

    def preview_url(self, ttl=None):
        """A presigned link the browser shows inline, for the preview fold;
        empty when the file is not one it can show."""
        from .media import MediaBucket

        if self.preview_kind in ("", "text"):
            return ""
        if not self.storage_key:
            return self.file.url if self.file else ""
        return MediaBucket.from_settings().download_url(
            self.storage_key, ttl=ttl, inline=True, content_type=self.media_type
        )

    @classmethod
    def latest_ready(cls, session, kind, language=None, variant=None, shared=None):
        """The newest READY asset of ``kind`` on ``session`` (and language,
        variant, and whether it is shared with the speaker, when given)."""
        queryset = cls.objects.filter(
            session=session, kind=kind, status=MediaStatus.READY
        )
        if language:
            queryset = queryset.filter(language=language)
        if variant:
            queryset = queryset.filter(variant=variant)
        if shared is not None:
            queryset = queryset.filter(shared_with_speaker=shared)
        return queryset.order_by("-version", "-id").first()

    @property
    def label(self):
        """Kind, then the language or variant that tells it from its kin:
        "Transcript (en)", "Promo material (square)"."""
        qualifier = self.language or self.variant
        base = self.get_kind_display()
        return f"{base} ({qualifier})" if qualifier else base

    @property
    def display_title(self):
        """The title when there is one, else the label."""
        return self.title or self.label


class MediaUpload(TimestampedModel):
    """A multipart upload in flight (design §8.8, task 5.1).

    The browser uploads parts straight to the bucket with presigned URLs;
    this row is what the portal knows about it: the object key, the
    multipart id, how many parts to expect, who started it and when it
    stops being worth waiting for. Completing it makes the ``MediaAsset``.
    """

    conference = models.ForeignKey(
        "portal.Conference",
        on_delete=models.PROTECT,
        related_name="media_uploads",
        editable=False,
    )
    session = models.ForeignKey(
        Session, on_delete=models.CASCADE, related_name="media_uploads"
    )
    kind = models.CharField(max_length=16, choices=MediaKind.choices)
    language = models.CharField(max_length=10, blank=True, default="")
    variant = models.CharField(max_length=40, blank=True, default="", db_default="")
    title = models.CharField(max_length=200, blank=True, default="", db_default="")
    filename = models.CharField(max_length=255)
    content_type = models.CharField(max_length=100, default="application/octet-stream")
    size_bytes = models.BigIntegerField()
    part_size = models.PositiveIntegerField()
    parts_total = models.PositiveIntegerField()
    storage_key = models.CharField(max_length=500)
    upload_id = models.CharField(max_length=1024)
    status = models.CharField(
        max_length=16, choices=UploadStatus.choices, default=UploadStatus.STARTED
    )
    expires_at = models.DateTimeField()
    completed_at = models.DateTimeField(null=True, blank=True)
    started_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="media_uploads",
    )
    asset = models.OneToOneField(
        MediaAsset,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="upload",
    )

    class Meta:
        ordering = ["-id"]

    def __str__(self):
        return f"Upload {self.pk}: {self.filename} for {self.session}"

    def save(self, *args, **kwargs):
        self.conference_id = self.session.conference_id
        super().save(*args, **kwargs)

    @property
    def is_open(self):
        return self.status == UploadStatus.STARTED


class TranscriptionJob(TimestampedModel):
    """One run of the transcription engine on a video (design §8.8).

    The row is what the Files section shows while it runs and what
    "Retry" acts on; a failure keeps its reason here rather than in a
    log nobody reads. The transcript it made, when it did, is ``output``.
    """

    conference = models.ForeignKey(
        "portal.Conference",
        on_delete=models.PROTECT,
        related_name="transcription_jobs",
        editable=False,
    )
    asset = models.ForeignKey(
        MediaAsset, on_delete=models.CASCADE, related_name="transcription_jobs"
    )
    engine = models.CharField(max_length=60, blank=True, default="")
    language = models.CharField(max_length=10, blank=True, default="")
    status = models.CharField(
        max_length=16,
        choices=TranscriptionStatus.choices,
        default=TranscriptionStatus.QUEUED,
    )
    error = models.CharField(max_length=500, blank=True, default="")
    started_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="transcription_jobs",
    )
    started_at = models.DateTimeField(null=True, blank=True)
    finished_at = models.DateTimeField(null=True, blank=True)
    output = models.ForeignKey(
        MediaAsset,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="made_by_jobs",
    )

    class Meta:
        ordering = ["-id"]

    def __str__(self):
        return f"Transcription {self.pk} of {self.asset}"

    def save(self, *args, **kwargs):
        self.conference_id = self.asset.session.conference_id
        super().save(*args, **kwargs)

    @property
    def is_open(self):
        return self.status in (TranscriptionStatus.QUEUED, TranscriptionStatus.RUNNING)


class MediaExport(TimestampedModel):
    """One bulk download of an edition's files (design §8.8, task 5.6).

    The row is the scope a person chose and the audit of it: who, when,
    how many files, how many bytes, until when the links live. The links
    themselves are minted when the script, manifest or folder download
    asks for them, within ``expires_at``. A zip, when the selection is
    small enough, is built by the media worker into the bucket and its
    key kept here.
    """

    conference = models.ForeignKey(
        "portal.Conference", on_delete=models.PROTECT, related_name="media_exports"
    )
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="media_exports",
    )
    # {"kinds": [...], "language": "", "sessions": [slugs], "versions":
    # "latest"|"all", "since": iso or ""}
    scope = models.JSONField(default=dict, blank=True)
    file_count = models.PositiveIntegerField(default=0)
    total_bytes = models.BigIntegerField(default=0)
    expires_at = models.DateTimeField()
    zip_status = models.CharField(
        max_length=16, choices=ZipStatus.choices, blank=True, default=""
    )
    zip_key = models.CharField(max_length=500, blank=True, default="")
    zip_error = models.CharField(max_length=500, blank=True, default="")
    zip_built_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-id"]

    def __str__(self):
        return f"Export {self.pk} of {self.conference}"

    @property
    def is_expired(self):
        return self.expires_at <= timezone.now()

    def get_absolute_url(self):
        return reverse("speakers:media_export_detail", kwargs={"pk": self.pk})


class Handbook(TimestampedModel):
    """A guide, versioned (design §8.7).

    An edition can have several guides (``key``: speaker, workshop, keynote,
    performer...); a checklist line names the one it requires. The guide
    itself normally lives on the conference site (``url``); the portal keeps
    the version, an optional note, and who acknowledged reading it.
    """

    conference = models.ForeignKey(
        "portal.Conference",
        on_delete=models.PROTECT,
        related_name="handbooks",
    )
    key = models.SlugField(
        max_length=40,
        default=DEFAULT_GUIDE_KEY,
        db_default=DEFAULT_GUIDE_KEY,
        help_text="Short identifier checklist lines refer to, e.g. workshop.",
    )
    version = models.PositiveIntegerField(default=1)
    title = models.CharField(max_length=200, default="Speaker guide")
    url = models.URLField(
        blank=True,
        default="",
        db_default="",
        help_text="Where the guide lives, e.g. https://conference.pyladies.com/docs/",
    )
    body_md = models.TextField(
        blank=True, help_text="Optional note shown above the link. Markdown."
    )
    published_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-version"]
        constraints = [
            models.UniqueConstraint(
                fields=["conference", "key", "version"],
                name="speakers_handbook_version",
            )
        ]

    def __str__(self):
        return f"{self.title} v{self.version}"

    @classmethod
    def current(cls, conference, key=DEFAULT_GUIDE_KEY):
        """The newest published version of one guide, or None."""
        return (
            cls.objects.filter(
                conference=conference, key=key, published_at__isnull=False
            )
            .order_by("-version")
            .first()
        )

    @classmethod
    def draft(cls, conference, key=DEFAULT_GUIDE_KEY):
        """The unpublished version of one guide being written, or None."""
        return (
            cls.objects.filter(
                conference=conference, key=key, published_at__isnull=True
            )
            .order_by("-version")
            .first()
        )

    @classmethod
    def next_version(cls, conference, key=DEFAULT_GUIDE_KEY):
        latest = (
            cls.objects.filter(conference=conference, key=key)
            .order_by("-version")
            .first()
        )
        return latest.version + 1 if latest else 1

    @classmethod
    def keys(cls, conference):
        """The guides an edition has, as ``(key, latest title)`` pairs."""
        titles = {}
        for key, title in (
            cls.objects.filter(conference=conference)
            .order_by("key", "version")
            .values_list("key", "title")
        ):
            titles[key] = title
        return sorted(titles.items())

    @property
    def is_published(self):
        return self.published_at is not None

    def publish(self):
        """Make this version the current guide. Saving fires the
        ``handbook_read`` rule so prior readers' items re-open."""
        self.published_at = timezone.now()
        self.save()

    def record_read(self, presenter):
        """A presenter finished this version. Returns (receipt, created)."""
        return HandbookReadReceipt.objects.get_or_create(
            presenter=presenter, handbook=self
        )


class HandbookReadReceipt(TimestampedModel):
    """A presenter read one version of the guide."""

    conference = models.ForeignKey(
        "portal.Conference",
        on_delete=models.PROTECT,
        related_name="handbook_receipts",
        editable=False,
    )
    presenter = models.ForeignKey(
        Presenter, on_delete=models.CASCADE, related_name="handbook_receipts"
    )
    handbook = models.ForeignKey(
        Handbook, on_delete=models.CASCADE, related_name="receipts"
    )
    read_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["presenter", "handbook"], name="speakers_receipt_once"
            )
        ]

    def __str__(self):
        return f"{self.presenter} read {self.handbook}"

    def save(self, *args, **kwargs):
        self.conference_id = self.handbook.conference_id
        super().save(*args, **kwargs)


class ReminderLog(TimestampedModel):
    """One reminder sent for one item at one threshold (design §9.4).

    The unique constraint is what stops a digest repeating a reminder.
    """

    conference = models.ForeignKey(
        "portal.Conference",
        on_delete=models.PROTECT,
        related_name="reminder_logs",
        editable=False,
    )
    item = models.ForeignKey(
        ChecklistItem, on_delete=models.CASCADE, related_name="reminders"
    )
    threshold_days = models.PositiveSmallIntegerField()
    recipient = models.EmailField()
    sent_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["item", "threshold_days"], name="speakers_reminder_once"
            )
        ]

    def __str__(self):
        return f"{self.item} ({self.threshold_days}d) to {self.recipient}"

    def save(self, *args, **kwargs):
        self.conference_id = self.item.conference_id
        super().save(*args, **kwargs)


class SharedFileNotice(TimestampedModel):
    """One shared file told to one presenter, in their daily digest
    (design §13.2). The unique constraint is what keeps a file from being
    announced twice; a file with no row for the presenter is new to them.
    """

    conference = models.ForeignKey(
        "portal.Conference",
        on_delete=models.PROTECT,
        related_name="shared_file_notices",
        editable=False,
    )
    presenter = models.ForeignKey(
        Presenter, on_delete=models.CASCADE, related_name="file_notices"
    )
    asset = models.ForeignKey(
        MediaAsset, on_delete=models.CASCADE, related_name="notices"
    )
    recipient = models.EmailField()
    sent_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["presenter", "asset"], name="speakers_file_notice_once"
            )
        ]

    def __str__(self):
        return f"{self.asset.display_title} to {self.recipient}"

    def save(self, *args, **kwargs):
        self.conference_id = self.asset.conference_id
        super().save(*args, **kwargs)
