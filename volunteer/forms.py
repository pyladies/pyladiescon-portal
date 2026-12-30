import re

from django import forms
from django.core.exceptions import ValidationError
from django.db.models import Q
from django.forms import ModelForm
from django.forms.widgets import SelectMultiple
from django.utils.safestring import mark_safe

from common.tasks import enqueue
from portal.models import Conference
from portal.validators import validate_discord_username, validate_linked_in_pattern
from speakers.shared import presenter_discord_username

from .constants import ApplicationStatus
from .models import Language, Role, Team, VolunteerProfile
from .tasks import (
    send_internal_volunteer_onboarding_email_task,
    send_volunteer_onboarding_email_task,
)


class SelectMultipleWidget(SelectMultiple):
    """
    A custom widget for selecting multiple values with autocomplete.
    """

    def __init__(self, attrs=None, choices=()):
        default_attrs = {
            "class": "form-control select2-multiple",
            "data-placeholder": "Start typing to select ...",
        }
        if attrs:
            default_attrs.update(attrs)
        super().__init__(default_attrs, choices)


class VolunteerProfileForm(ModelForm):

    github_username = forms.CharField(
        required=True,
        max_length=50,
        help_text="Required - Your GitHub username (e.g., username). We'll grant read access to PyLadiesCon repos to our volunteers.",
        label="GitHub Username",
        error_messages={"required": "GitHub username is required."},
    )
    additional_comments = forms.CharField(widget=forms.Textarea, required=False)
    teams = forms.ModelMultipleChoiceField(
        required=False,
        queryset=Team.objects.filter(open_to_new_members=True),
        widget=forms.CheckboxSelectMultiple,
        help_text=mark_safe(
            "See <a href='https://conference.pyladies.com/docs/' "
            "target='_blank' rel='noopener'>the committee page</a> "
            "for information on each one."
            "<br>Only teams that are open to new members, and the teams you are "
            "already on, are shown. If the team is not listed, it means that it is now full and no longer accepting new members."
        ),
        label="Which teams are you interested in joining?",
    )

    class Meta:
        model = VolunteerProfile
        # conference is not shown in the form: new profiles are tied to the
        # active conference automatically in save().
        exclude = [
            "user",
            "application_status",
            "roles",
            "languages_spoken",
            "conference",
        ]
        help_texts = {
            "github_username": "Required - Your GitHub username (e.g., username). We'll grant read access to PyLadiesCon repos to our volunteers.",
            "discord_username": "Required - Your Discord username for team communication (e.g., username or username#1234)",
            "instagram_username": "Instagram username without @ (e.g., username)",
            "bluesky_username": "Bluesky username (e.g., username or username.bsky.social)",
            "mastodon_url": "Mastodon handle (e.g., @username@instance.tld or https://instance.tld/@username)",
            "x_username": "X/Twitter username without @ (e.g., username)",
            "linkedin_url": "LinkedIn URL (e.g., linkedin.com/in/username)",
            "region": mark_safe(
                "Which region do you normally reside in? "
                "See <a href='https://docs.google.com/document/"
                "d/1LTx1dhT0aUCk-_bWWKDaMx6c6bPkuFnZko39-rX_Utc/"
                "edit?tab=t.0#heading=h.whpl50rtq0dg' target='_blank' "
                "rel='noopener'>PSF’s D&amp;I Workgroup Membership handbook</a> "
                "under “Which region should I be representing?” for guidance."
            ),
            "chapter": "What PyLadies chapter are you a part of? If you are not part of any chapter leave this blank.",
            "availability_hours_per_week": "Our volunteers are expected to commit at least 1 hour per week until the conference day."
            "By sharing your availability, we can better match you with tasks and teams.",
        }
        labels = {
            "availability_hours_per_week": "What is your volunteering availability?",
            "chapter": "PyLadies Chapter",
        }

    def clean_github_username(self):
        github_username = self.cleaned_data.get("github_username")
        if github_username:  # Only validate format if field has value
            self.validate_github_username(github_username)
        return github_username

    def validate_github_username(self, value):
        if not re.match(r"^[a-zA-Z0-9](?:[a-zA-Z0-9]|-(?=[a-zA-Z0-9])){0,38}$", value):
            raise ValidationError(
                "GitHub username can only contain alphanumeric characters and hyphens, "
                "cannot start or end with a hyphen, and must be between 1-39 characters."
            )

    def clean_discord_username(self):
        discord_username = self.cleaned_data.get("discord_username")
        if discord_username:
            validate_discord_username(discord_username)
        return discord_username

    def clean_instagram_username(self):
        instagram_username = self.cleaned_data.get("instagram_username")
        if instagram_username:
            self.validate_instagram_username(instagram_username)
        return instagram_username

    def validate_instagram_username(self, value):
        if not re.match(r"^[a-zA-Z0-9._]{1,30}$", value):
            raise ValidationError(
                "Instagram username can only contain alphanumeric characters, "
                "periods, and underscores, and must be between 1-30 characters."
            )

    def clean_bluesky_username(self):
        bluesky_username = self.cleaned_data.get("bluesky_username")
        if bluesky_username:
            self.validate_bluesky_username(bluesky_username)
        return bluesky_username

    def validate_bluesky_username(self, value):
        if not re.match(
            r"^[a-zA-Z0-9][a-zA-Z0-9.-]{0,28}[a-zA-Z0-9](\.[a-zA-Z0-9][\w.-]*\.[a-zA-Z]{2,})?$",
            value,
        ):
            raise ValidationError(
                "Invalid Bluesky username format. "
                "Should be either a simple username or a full handle (e.g., username.bsky.social)."
            )

    def clean_mastodon_url(self):
        mastodon_url = self.cleaned_data.get("mastodon_url")
        if mastodon_url:
            self.validate_mastodon_url(mastodon_url)
        return mastodon_url

    def validate_mastodon_url(self, value):
        mastodon_pattern1 = r"^@[a-zA-Z0-9_]+@[a-zA-Z0-9][a-zA-Z0-9.-]+\.[a-zA-Z]{2,}$"
        mastodon_pattern2 = (
            r"^https?://[a-zA-Z0-9][a-zA-Z0-9.-]+\.[a-zA-Z]{2,}/@[a-zA-Z0-9_]+$"
        )

        if not (
            re.match(mastodon_pattern1, value) or re.match(mastodon_pattern2, value)
        ):
            raise ValidationError(
                "Invalid Mastodon URL format. "
                "Should be either @username@instance.tld or https://instance.tld/@username."
            )

    def clean_x_username(self):
        x_username = self.cleaned_data.get("x_username")
        if x_username:
            self.validate_x_username(x_username)
        return x_username

    def validate_x_username(self, value):
        if not re.match(r"^[a-zA-Z0-9_]{1,15}$", value):
            raise ValidationError(
                "X/Twitter username can only contain alphanumeric characters and underscores, "
                "and must be between 1-15 characters."
            )

    def clean_linkedin_url(self):
        linkedin_url = self.cleaned_data.get("linkedin_url")
        if linkedin_url:
            if not linkedin_url.startswith(("http://", "https://")):
                linkedin_url = "https://" + linkedin_url
            self.validate_linkedin_url(linkedin_url)
        return linkedin_url

    def validate_linkedin_url(self, value):
        if not validate_linked_in_pattern(value):
            raise ValidationError(
                "Invalid LinkedIn URL format. "
                "Example: linkedin.com/in/username or https://www.linkedin.com/in/username."
            )

    def clean(self):
        cleaned_data = super().clean()
        return cleaned_data

    def __init__(self, *args, **kwargs):
        self.user = kwargs.pop("user", None)
        super().__init__(*args, **kwargs)
        languages = [
            (lang.id, lang.name) for lang in Language.objects.all().order_by("name")
        ]

        self.fields["discord_username"].required = True
        self.fields["language"].widget = SelectMultipleWidget(
            choices=languages,
            attrs={
                "data-placeholder": "Start typing to select languages...",
            },
        )
        # Teams are conference-scoped: a new application is offered the
        # active edition's open teams, and a profile only ever its own
        # edition's, so one edition's profile never joins another's team.
        edition = (
            self.instance.conference if self.instance.pk else Conference.get_active()
        )
        offered = Q(open_to_new_members=True)
        if self.instance.pk:
            # Saving replaces the whole list, so a team that has closed since
            # they joined stays on offer to its own members.
            offered |= Q(pk__in=self.instance.teams.values("pk"))
        self.fields["teams"].queryset = Team.objects.filter(offered, conference=edition)

        # Returning volunteers: pre-fill a brand-new application from their most
        # recent prior profile so they only review and adjust. The new row still
        # goes through the form and resets application_status to PENDING.
        if self.user and not (self.instance and self.instance.pk):
            self._prefill_from_prior_profile()

    PREFILL_FIELDS = (
        "github_username",
        "discord_username",
        "instagram_username",
        "bluesky_username",
        "mastodon_url",
        "x_username",
        "linkedin_url",
        "region",
        "chapter",
        "availability_hours_per_week",
    )

    def _prefill_from_prior_profile(self):
        prior = (
            VolunteerProfile.objects.filter(user=self.user)
            .exclude(conference=Conference.get_active())
            .order_by("-conference__year")
            .first()
        )
        if prior is not None:
            for field in self.PREFILL_FIELDS:
                self.initial.setdefault(field, getattr(prior, field))
            self.initial.setdefault("language", list(prior.language.all()))
        # Someone who spoke before volunteering gave their Discord username
        # on the speaker side; a prior volunteer profile still wins.
        from_speaking = presenter_discord_username(self.user)
        if from_speaking:
            self.initial.setdefault("discord_username", from_speaking)

    def save(self, commit=True):
        # A new application is the applicant's. An existing profile keeps
        # its owner, whoever saves the form.
        if self.user and not self.instance.pk:
            self.instance.user = self.user

        # A new application belongs to the active conference edition.
        if self.instance.conference_id is None:
            self.instance.conference = Conference.get_active()

        volunteer_profile = super().save(commit)
        return volunteer_profile


class VolunteerProfileReviewForm(ModelForm):

    additional_comments = forms.CharField(widget=forms.Textarea, required=False)
    teams = forms.ModelMultipleChoiceField(
        required=True,
        # Scoped to the reviewed profile's edition in __init__; an empty default
        # avoids ever offering another year's teams.
        queryset=Team.objects.none(),
        widget=forms.CheckboxSelectMultiple,
        error_messages={"required": "Please assign at least one team."},
    )
    roles = forms.ModelMultipleChoiceField(
        required=True,
        queryset=Role.objects.all(),
        widget=forms.CheckboxSelectMultiple,
        error_messages={"required": "Please assign at least one role."},
    )

    class Meta:
        model = VolunteerProfile
        fields = ["teams", "roles"]

    def __init__(self, *args, **kwargs):
        self.user = kwargs.pop("user", None)
        super().__init__(*args, **kwargs)
        # Assign only teams belonging to the profile's own conference edition.
        if self.instance and self.instance.conference_id:
            self.fields["teams"].queryset = Team.objects.filter(
                conference_id=self.instance.conference_id
            )

    def clean(self):
        cleaned_data = super().clean()
        return cleaned_data

    def save(self, commit=True):
        newly_approved = False
        if self.instance.application_status in (
            ApplicationStatus.PENDING,
            ApplicationStatus.WAITLISTED,
        ):
            self.instance.application_status = ApplicationStatus.APPROVED
            newly_approved = True
        volunteer_profile = super().save(commit)

        if newly_approved:
            enqueue(send_volunteer_onboarding_email_task, volunteer_profile.id)
            enqueue(send_internal_volunteer_onboarding_email_task, volunteer_profile.id)
        return volunteer_profile


class TeamLeadChoiceField(forms.ModelMultipleChoiceField):
    """Label team-lead options by full name, falling back to username."""

    def label_from_instance(self, obj):
        name = obj.user.get_full_name()
        return f"{name} ({obj.user.username})" if name else obj.user.username


class TeamForm(ModelForm):
    """Create/edit a team through the portal (instead of Django admin)."""

    team_leads = TeamLeadChoiceField(
        queryset=VolunteerProfile.objects.none(),
        widget=forms.CheckboxSelectMultiple,
        required=False,
    )

    class Meta:
        model = Team
        fields = [
            "conference",
            "short_name",
            "description",
            "open_to_new_members",
            "team_leads",
        ]
        help_texts = {
            "description": (
                "Markdown supported: headings, lists, links, **bold**, "
                "and *italics*."
            ),
        }

    def __init__(self, *args, conference=None, **kwargs):
        super().__init__(*args, **kwargs)
        # The edition the team belongs to is now chosen on the form, so it works
        # even when no edition is active. Default a new team to the caller's hint
        # (the active edition).
        if not self.instance.pk and conference is not None:
            self.fields["conference"].initial = conference

        # Team leads must be volunteers of the *team's own* edition. Scope the
        # options to the conference in play: the submitted one on a bound form,
        # else the instance's, else the caller's hint.
        lead_conference = conference
        if self.is_bound:
            selected = self.data.get("conference")
            lead_conference = (
                Conference.objects.filter(pk=selected).first() if selected else None
            )
        elif self.instance.pk:
            lead_conference = self.instance.conference
        self.fields["team_leads"].queryset = VolunteerProfile.objects.filter(
            conference=lead_conference
        ).select_related("user")
