import pytest
from django.contrib.auth.models import User
from django.contrib.messages import get_messages
from django.urls import reverse
from pytest_django.asserts import assertRedirects

from portal.models import Conference
from volunteer.constants import Region
from volunteer.forms import VolunteerProfileForm
from volunteer.models import (
    ApplicationStatus,
    Language,
    PyladiesChapter,
    Role,
    Team,
    VolunteerProfile,
)


@pytest.mark.django_db
class TestVolunteer:

    def test_volunteer_view_requires_login(self, client):
        response = client.get(reverse("volunteer:index"))
        assertRedirects(response, reverse("account_login") + "?next=/volunteer/")

    def test_volunteer_profile_view_no_profile(self, client, portal_user):
        client.force_login(portal_user)
        response = client.get(reverse("volunteer:index"))
        assert response.status_code == 200
        assert response.context["profile"] is None

    def test_hub_shows_contextual_resources(self, client, portal_user, conference):
        # The hub shows the volunteering and speaking resource cards, not the
        # sitewide footer (that stays on the logged-out landing only).
        client.force_login(portal_user)
        content = client.get(reverse("volunteer:index")).content.decode()
        assert "Volunteer resources" in content
        assert "Team descriptions" in content
        assert "Speaker resources" in content
        assert "Keynote speaker guide" in content
        assert "Portal documentation" not in content  # footer-only marker

    def test_volunteer_profile_view_with_profile(self, client, portal_user, conference):
        profile = VolunteerProfile(user=portal_user, conference=conference)
        profile.save()

        client.force_login(portal_user)
        response = client.get(reverse("volunteer:index"))

        assert response.context["profile"] == profile
        assert response.status_code == 200

    def test_pending_applied_teams_marked_under_review(
        self, client, portal_user, conference
    ):
        profile = VolunteerProfile.objects.create(
            user=portal_user,
            conference=conference,
            application_status=ApplicationStatus.PENDING,
        )
        team = Team.objects.create(
            short_name="Comms", description="d", conference=conference
        )
        profile.teams.add(team)
        client.force_login(portal_user)
        content = client.get(reverse("volunteer:index")).content.decode()
        assert "Teams you applied to" in content
        assert "Under review" in content

    def test_approved_teams_shown_as_member(self, client, portal_user, conference):
        profile = VolunteerProfile.objects.create(
            user=portal_user,
            conference=conference,
            application_status=ApplicationStatus.APPROVED,
        )
        team = Team.objects.create(
            short_name="Comms", description="d", conference=conference
        )
        profile.teams.add(team)
        client.force_login(portal_user)
        content = client.get(reverse("volunteer:index")).content.decode()
        assert "Member" in content
        assert "Under review" not in content

    def test_cancelled_volunteer_not_shown_under_review(
        self, client, portal_user, conference
    ):
        # After cancelling, the hub reflects the withdrawal, not "under review".
        VolunteerProfile.objects.create(
            user=portal_user,
            conference=conference,
            application_status=ApplicationStatus.CANCELLED,
        )
        client.force_login(portal_user)
        content = client.get(reverse("volunteer:index")).content.decode()
        assert "Application cancelled" in content
        assert "Application under review" not in content
        assert "Teams you applied to" not in content

    def test_cancelled_hub_offers_volunteer_again(
        self, client, portal_user, conference
    ):
        profile = VolunteerProfile.objects.create(
            user=portal_user,
            conference=conference,
            application_status=ApplicationStatus.CANCELLED,
        )
        client.force_login(portal_user)
        content = client.get(reverse("volunteer:index")).content.decode()
        assert "Volunteer again" in content
        assert (
            reverse("volunteer:reapply_volunteering", kwargs={"pk": profile.pk})
            in content
        )

    def test_reapply_reactivates_cancelled_application(
        self, client, portal_user, conference
    ):
        profile = VolunteerProfile.objects.create(
            user=portal_user,
            conference=conference,
            application_status=ApplicationStatus.CANCELLED,
        )
        client.force_login(portal_user)
        response = client.post(
            reverse("volunteer:reapply_volunteering", kwargs={"pk": profile.pk})
        )
        # Sent to the form to pick teams again; status is pending once more.
        assertRedirects(
            response,
            reverse("volunteer:volunteer_profile_edit", kwargs={"pk": profile.pk}),
        )
        profile.refresh_from_db()
        assert profile.application_status == ApplicationStatus.PENDING

    def test_reapply_is_a_noop_when_not_cancelled(
        self, client, portal_user, conference
    ):
        profile = VolunteerProfile.objects.create(
            user=portal_user,
            conference=conference,
            application_status=ApplicationStatus.APPROVED,
        )
        client.force_login(portal_user)
        response = client.post(
            reverse("volunteer:reapply_volunteering", kwargs={"pk": profile.pk})
        )
        assertRedirects(response, reverse("volunteer:index"))
        profile.refresh_from_db()
        assert profile.application_status == ApplicationStatus.APPROVED

    def test_reapply_missing_profile_redirects(self, client, admin_user):
        # An admin clears the owner-or-admin gate even for a missing pk.
        client.force_login(admin_user)
        response = client.post(
            reverse("volunteer:reapply_volunteering", kwargs={"pk": 99999})
        )
        assertRedirects(response, reverse("volunteer:index"))

    def test_volunteer_profile_update_own_profile(
        self, client, portal_user, conference
    ):
        profile = VolunteerProfile(user=portal_user, conference=conference)
        profile.save()
        client.force_login(portal_user)
        response = client.get(
            reverse("volunteer:volunteer_profile_edit", kwargs={"pk": profile.id})
        )
        assert response.status_code == 200

    def test_volunteer_profile_cannot_edit_other_profile(
        self, client, portal_user, django_user_model, conference
    ):
        another_user = django_user_model.objects.create_user(
            username="other",
        )
        another_profile = VolunteerProfile.objects.create(
            user=another_user, conference=conference
        )

        client.force_login(portal_user)
        response = client.get(
            reverse(
                "volunteer:volunteer_profile_edit", kwargs={"pk": another_profile.id}
            )
        )
        assertRedirects(response, reverse("volunteer:index"))

    def test_volunteer_profile_edit_nonexistent_profile(self, client, portal_user):
        client.force_login(portal_user)
        response = client.get(
            reverse("volunteer:volunteer_profile_edit", kwargs={"pk": 99999})
        )
        assertRedirects(response, reverse("volunteer:index"))

    def test_volunteer_profile_create(self, client, portal_user):
        client.force_login(portal_user)
        response = client.get(reverse("volunteer:volunteer_profile_new"))
        assert response.status_code == 200

    def test_create_blocked_without_active_conference(
        self, client, portal_user, conference
    ):
        # A profile is tied to the active edition; with none active, don't offer
        # (or accept) the form — redirect back to the hub instead of 500-ing.
        conference.is_active = False
        conference.save()
        client.force_login(portal_user)
        response = client.get(reverse("volunteer:volunteer_profile_new"), follow=True)
        assert response.status_code == 200
        assert response.request["PATH_INFO"] == reverse("volunteer:index")
        assert not VolunteerProfile.objects.filter(user=portal_user).exists()

    def test_hub_hides_create_button_without_active_conference(
        self, client, portal_user, conference
    ):
        conference.is_active = False
        conference.save()
        client.force_login(portal_user)
        content = client.get(reverse("volunteer:index")).content.decode()
        assert "Volunteer sign-ups open once" in content
        assert reverse("volunteer:volunteer_profile_new") not in content

    def test_volunteer_profile_teams_available(self, client, portal_user, conference):
        """Display team list if there are teams that are still accepting new members."""

        team = Team(
            short_name="Test Team",
            description="Test Description",
            open_to_new_members=True,
            conference=conference,
        )
        team.save()

        client.force_login(portal_user)
        response = client.get(reverse("volunteer:volunteer_profile_new"))
        assert response.status_code == 200

        assert team.short_name in str(response.content)
        assert "You will be waitlisted." not in str(response.content)

    def test_volunteer_profile_teams_not_available(
        self, client, portal_user, conference
    ):
        """Display a warning message that we are on waitlist mode.

        If there is a team but is not accepting new member, then the team is not available.
        If there is no teams at all, or all the teams are not accepting new members,
        then display the warning message.
        """

        team = Team(
            short_name="Test Team",
            description="Test Description",
            open_to_new_members=False,
            conference=conference,
        )
        team.save()

        client.force_login(portal_user)
        response = client.get(reverse("volunteer:volunteer_profile_new"))
        assert response.status_code == 200

        assert team.short_name not in str(response.content)
        assert "You will be waitlisted." in str(response.content)

    def test_volunteer_profile_cannot_create_if_exists(
        self, client, portal_user, conference
    ):
        profile = VolunteerProfile(user=portal_user, conference=conference)
        profile.region = Region.NORTH_AMERICA
        profile.save()

        client.force_login(portal_user)
        response = client.get(reverse("volunteer:volunteer_profile_new"))
        assertRedirects(response, reverse("volunteer:index"))

    def test_volunteer_profile_cannot_view_other_profile(
        self, client, portal_user, django_user_model, conference
    ):
        another_user = django_user_model.objects.create_user(
            username="other",
        )
        another_profile = VolunteerProfile(user=another_user, conference=conference)
        another_profile.region = Region.NORTH_AMERICA
        another_profile.save()

        client.force_login(portal_user)
        response = client.get(
            reverse(
                "volunteer:volunteer_profile_detail", kwargs={"pk": another_profile.id}
            )
        )
        assertRedirects(response, reverse("volunteer:index"))

    def test_volunteer_profile_view_own_profile(self, client, portal_user, conference):
        profile = VolunteerProfile(user=portal_user, conference=conference)
        profile.region = Region.NORTH_AMERICA
        profile.save()
        client.force_login(portal_user)
        response = client.get(
            reverse("volunteer:volunteer_profile_detail", kwargs={"pk": profile.id})
        )
        assert response.status_code == 200
        profile_result = response.context["volunteerprofile"]
        assert profile_result == profile

    def test_volunteer_profile_view_nonexistent_profile(self, client, portal_user):
        client.force_login(portal_user)
        response = client.get(
            reverse("volunteer:volunteer_profile_detail", kwargs={"pk": 99999})
        )
        assertRedirects(response, reverse("volunteer:index"))

    def test_volunteer_profile_view_staff_can_view_other_profile(
        self, client, portal_user, django_user_model, conference
    ):
        another_user = django_user_model.objects.create_user(
            username="other",
        )
        another_profile = VolunteerProfile(user=another_user, conference=conference)
        another_profile.region = Region.NORTH_AMERICA
        another_profile.save()

        # Make portal_user staff
        portal_user.is_staff = True
        portal_user.save()

        client.force_login(portal_user)
        response = client.get(
            reverse(
                "volunteer:volunteer_profile_detail", kwargs={"pk": another_profile.id}
            )
        )
        assert response.status_code == 200
        profile_result = response.context["volunteerprofile"]
        assert profile_result == another_profile

    def test_new_volunteer_profile_form_submit(self, client, portal_user):
        client.force_login(portal_user)
        chapter = PyladiesChapter.objects.create(
            chapter_name="vancouver", chapter_description="Vancouver, Canada"
        )
        assert VolunteerProfile.objects.filter(user=portal_user).count() == 0
        language = Language.objects.create(code="en", name="English")
        data = {
            "language": language.id,
            "timezone": "UTC",
            "github_username": "test-github",
            "discord_username": "testdiscord1234",
            "instagram_username": "test_instagram",
            "bluesky_username": "test.bsky.social",
            "mastodon_url": "https://mastodon.social/@test",
            "x_username": "test_x",
            "linkedin_url": "https://www.linkedin.com/in/test",
            "chapter": chapter.id,
            "additional_comments": "Blablabla",
            "availability_hours_per_week": 10,
            "region": Region.NORTH_AMERICA,
        }
        response = client.post(reverse("volunteer:volunteer_profile_new"), data=data)
        assert response.status_code == 302

        profile = VolunteerProfile.objects.get(user=portal_user)
        assert profile.language.first() == language
        assert profile.region == Region.NORTH_AMERICA
        assert profile.chapter == chapter
        assert profile.discord_username == data["discord_username"]
        assert profile.github_username == data["github_username"]
        assert profile.bluesky_username == data["bluesky_username"]
        assert profile.mastodon_url == data["mastodon_url"]
        assert profile.x_username == data["x_username"]
        assert profile.linkedin_url == data["linkedin_url"]
        assert profile.instagram_username == data["instagram_username"]
        assert profile.additional_comments == data["additional_comments"]
        assert (
            profile.availability_hours_per_week == data["availability_hours_per_week"]
        )

    def test_edit_volunteer_profile_form_submit(self, client, portal_user, conference):
        language = Language.objects.create(code="en", name="English")
        client.force_login(portal_user)
        chapter = PyladiesChapter.objects.create(
            chapter_name="vancouver", chapter_description="Vancouver, Canada"
        )
        profile = VolunteerProfile(user=portal_user, conference=conference)
        profile.region = Region.NORTH_AMERICA
        profile.discord_username = "blabla"
        profile.availability_hours_per_week = 20
        profile.save()
        profile.language.add(language)

        data = {
            "language": language.id,
            "timezone": "UTC",
            "github_username": "test-github",
            "discord_username": "testdiscord1234",
            "instagram_username": "test_instagram",
            "bluesky_username": "test.bsky.social",
            "mastodon_url": "https://mastodon.social/@test",
            "x_username": "test_x",
            "linkedin_url": "https://www.linkedin.com/in/test",
            "chapter": chapter.id,
            "additional_comments": "Blablabla",
            "availability_hours_per_week": 40,
            "region": Region.ASIA,
        }
        response = client.post(
            reverse("volunteer:volunteer_profile_edit", kwargs={"pk": profile.id}),
            data=data,
        )
        assert response.status_code == 302

        profile = VolunteerProfile.objects.get(user=portal_user)
        assert profile.language.first() == language
        assert profile.region == Region.ASIA
        assert profile.chapter == chapter
        assert profile.discord_username == data["discord_username"]
        assert profile.github_username == data["github_username"]
        assert profile.bluesky_username == data["bluesky_username"]
        assert profile.mastodon_url == data["mastodon_url"]
        assert profile.x_username == data["x_username"]
        assert profile.linkedin_url == data["linkedin_url"]
        assert profile.instagram_username == data["instagram_username"]
        assert profile.additional_comments == data["additional_comments"]
        assert (
            profile.availability_hours_per_week == data["availability_hours_per_week"]
        )

    def test_redirect_when_teams_exist(self, client, portal_user, conference):
        profile = VolunteerProfile(user=portal_user, conference=conference)
        profile.save()
        portal_user.is_superuser = True
        portal_user.save()

        team = Team(
            short_name="Test Team",
            description="Test Description",
            conference=conference,
        )
        team.save()
        team.team_leads.add(profile)

        client.force_login(portal_user)
        response = client.get(reverse("team_detail", kwargs={"pk": team.id}))

        response_data = response.context["team"]

        assert response.status_code == 200
        assert response_data.short_name == team.short_name

    def test_redirect_when_teams_does_not_exist(self, client, portal_user, conference):
        profile = VolunteerProfile(user=portal_user, conference=conference)
        profile.save()
        portal_user.is_superuser = True
        portal_user.save()

        client.force_login(portal_user)
        response = client.get(reverse("team_detail", kwargs={"pk": 123}))

        assertRedirects(response, reverse("teams"))


@pytest.mark.django_db
class TestManageVolunteers:

    def test_manage_volunteers_view_forbidden_if_not_superuser(
        self, client, portal_user
    ):

        client.force_login(portal_user)
        response = client.get(reverse("volunteer:volunteer_profile_list"))
        assert response.status_code == 403

    def test_manage_volunteers_view_is_superuser(
        self, client, portal_user, django_user_model, conference
    ):
        another_user = django_user_model.objects.create_user(
            username="other",
        )
        another_profile = VolunteerProfile(user=another_user, conference=conference)
        another_profile.save()

        portal_user.is_superuser = True
        portal_user.save()

        client.force_login(portal_user)
        url = reverse("volunteer:volunteer_profile_list")
        response = client.get(url)
        assert response.status_code == 200

    def test_manage_volunteers_view_is_staff(
        self, client, portal_user, django_user_model, conference
    ):
        another_user = django_user_model.objects.create_user(
            username="other",
        )
        another_profile = VolunteerProfile(user=another_user, conference=conference)
        another_profile.save()

        portal_user.is_staff = True
        portal_user.save()

        client.force_login(portal_user)
        url = reverse("volunteer:volunteer_profile_list")
        response = client.get(url)
        assert response.status_code == 200

    def test_manage_volunteers_table(
        self, client, portal_user, django_user_model, conference
    ):
        from volunteer.views import (
            VolunteerProfileTable,
        )

        profile = VolunteerProfile(user=portal_user, conference=conference)
        profile.save()

        another_user = django_user_model.objects.create_user(
            username="other",
        )
        another_profile = VolunteerProfile(user=another_user, conference=conference)
        another_profile.save()

        team = Team(
            short_name="Test Team",
            description="Test Team Description",
            conference=conference,
        )
        team.save()
        team.team_leads.add(another_profile)

        another_profile.teams.add(team)
        another_profile.save()

        role = Role(short_name="Test Role", description="Test Role Description")
        role.save()
        another_profile.roles.add(role)

        portal_user.is_superuser = True
        portal_user.save()

        client.force_login(portal_user)
        url = reverse("volunteer:volunteer_profile_list")
        response = client.get(url)

        assert response.status_code == 200
        assert isinstance(response.context["table"], VolunteerProfileTable)

        volunteer_table = response.context["table"]
        team_render = volunteer_table.render_teams(team, another_profile)
        expected_team_url = reverse("team_detail", kwargs={"pk": team.pk})
        expected_team_render = f'<a href="{expected_team_url}" class="badge bg-secondary">{team.short_name}</a> '
        assert team_render == expected_team_render

        name_render = volunteer_table.render_name(None, another_profile)
        assert name_render == another_user.get_full_name()

        render_username_for_superuser = volunteer_table.render_username(
            portal_user, profile
        )
        assert "fa-user-secret" in render_username_for_superuser

        render_username_not_superuser = volunteer_table.render_username(
            another_user, another_profile
        )
        assert "fa-user-secret" not in render_username_not_superuser

        render_application_status = volunteer_table.render_application_status(
            ApplicationStatus.APPROVED
        )
        assert ApplicationStatus.APPROVED in render_application_status
        assert "bg-success" in render_application_status

        render_application_status = volunteer_table.render_application_status(
            ApplicationStatus.REJECTED
        )
        assert ApplicationStatus.REJECTED in render_application_status
        assert "bg-danger" in render_application_status

        render_application_status = volunteer_table.render_application_status(
            ApplicationStatus.CANCELLED
        )
        assert ApplicationStatus.CANCELLED in render_application_status
        assert "bg-secondary" in render_application_status

        render_application_status = volunteer_table.render_application_status(
            ApplicationStatus.PENDING
        )
        assert ApplicationStatus.PENDING in render_application_status
        assert "bg-warning" in render_application_status

        another_profile.application_status = ApplicationStatus.PENDING
        another_profile.save()
        action_button = volunteer_table.render_actions("", another_profile)
        assert "btn-primary" in action_button
        # Icon and word: an unlabelled icon was read as anything but Review.
        assert (
            "fa-clipboard-list" in action_button and "</i> Review</a>" in action_button
        )
        # The word is visible, so no title repeats it.
        assert "title=" not in action_button

        another_profile.application_status = ApplicationStatus.APPROVED
        another_profile.save()
        action_button = volunteer_table.render_actions("", another_profile)
        assert "btn-info" in action_button
        assert "Manage" in action_button

    def test_render_teams_with_multiple_teams(
        self, client, portal_user, django_user_model, conference
    ):
        """Test that multiple teams are rendered correctly with links."""
        profile = VolunteerProfile(user=portal_user, conference=conference)
        profile.save()

        another_user = django_user_model.objects.create_user(
            username="other",
        )
        another_profile = VolunteerProfile(user=another_user, conference=conference)
        another_profile.save()

        # Create multiple teams
        team1 = Team(
            short_name="Team 1", description="First Team", conference=conference
        )
        team1.save()
        team2 = Team(
            short_name="Team 2", description="Second Team", conference=conference
        )
        team2.save()

        # Add both teams to profile
        another_profile.teams.add(team1, team2)
        another_profile.save()

        portal_user.is_superuser = True
        portal_user.save()

        client.force_login(portal_user)
        url = reverse("volunteer:volunteer_profile_list")
        response = client.get(url)

        volunteer_table = response.context["table"]
        team_render = volunteer_table.render_teams(None, another_profile)

        # Check that both teams are rendered with links
        team1_url = reverse("team_detail", kwargs={"pk": team1.pk})
        team2_url = reverse("team_detail", kwargs={"pk": team2.pk})

        assert (
            f'<a href="{team1_url}" class="badge bg-secondary">Team 1</a>'
            in team_render
        )
        assert (
            f'<a href="{team2_url}" class="badge bg-secondary">Team 2</a>'
            in team_render
        )

    def test_render_teams_with_no_teams(self, client, portal_user, conference):
        """Test that profiles with no teams render empty string."""
        profile = VolunteerProfile(user=portal_user, conference=conference)
        profile.save()

        portal_user.is_superuser = True
        portal_user.save()

        client.force_login(portal_user)
        url = reverse("volunteer:volunteer_profile_list")
        response = client.get(url)

        volunteer_table = response.context["table"]
        team_render = volunteer_table.render_teams(None, profile)

        # Should return empty string when no teams
        assert team_render == ""

    def test_team_badge_links_are_clickable(self, client, portal_user, conference):
        """Test that team badges contain proper href attributes."""
        profile = VolunteerProfile(user=portal_user, conference=conference)
        profile.save()

        team = Team(
            short_name="Test Team",
            description="Test Description",
            conference=conference,
        )
        team.save()
        profile.teams.add(team)
        profile.save()

        portal_user.is_superuser = True
        portal_user.save()

        client.force_login(portal_user)
        url = reverse("volunteer:volunteer_profile_list")
        response = client.get(url)

        volunteer_table = response.context["table"]
        team_render = volunteer_table.render_teams(None, profile)

        # Check that the rendered HTML contains href attribute
        assert reverse("teams") in team_render
        assert reverse("team_detail", kwargs={"pk": team.pk}) in team_render
        assert "badge bg-secondary" in team_render

    def test_filter_volunteers_table(
        self, client, portal_user, django_user_model, conference
    ):
        # importing here inline instead of top of the file because it needs the mark.django_db decorator
        from volunteer.views import VolunteerProfileFilter

        language = Language.objects.create(code="en", name="English")

        profile = VolunteerProfile(user=portal_user, conference=conference)
        profile.save()
        profile.language.add(language)

        another_user = django_user_model.objects.create_user(
            username="other",
        )
        another_profile = VolunteerProfile(user=another_user, conference=conference)
        another_profile.save()
        another_profile.language.add(language)

        portal_user.is_superuser = True
        portal_user.save()

        client.force_login(portal_user)
        url = reverse("volunteer:volunteer_profile_list")
        response = client.get(url)

        # assert response.status_code == 200
        assert isinstance(response.context["filter"], VolunteerProfileFilter)

        filter = response.context["filter"]
        filter_queryset = filter.qs
        search_by_name = filter.search_fulltext(filter_queryset, "", "")
        assert search_by_name.count() == 2

        # Test search with actual search term
        search_with_term = filter.search_fulltext(
            filter_queryset, "", portal_user.username
        )
        assert search_with_term.count() == 1

        # qs = filter.filter_language(filter_queryset, "", "es")
        # assert qs.count() == 0  # no matching languages
        #
        # qs = filter.filter_language(filter_queryset, "", language.code)
        # assert qs.count() == 2  # both profiles match the language


@pytest.mark.django_db
class TestManageVolunteerApplications:

    def test_review_volunteers_view_forbidden_if_not_superuser(
        self, client, portal_user, django_user_model, conference
    ):
        another_user = django_user_model.objects.create_user(
            username="other",
        )
        another_profile = VolunteerProfile(user=another_user, conference=conference)
        another_profile.save()

        client.force_login(portal_user)
        response = client.get(
            reverse(
                "volunteer:volunteer_profile_manage", kwargs={"pk": another_profile.id}
            )
        )
        assert response.status_code == 403

    def test_review_volunteers_view_is_superuser(
        self, client, portal_user, django_user_model, conference
    ):
        another_user = django_user_model.objects.create_user(
            username="other",
        )
        another_profile = VolunteerProfile(user=another_user, conference=conference)
        another_profile.save()

        portal_user.is_superuser = True
        portal_user.save()

        client.force_login(portal_user)
        response = client.get(
            reverse(
                "volunteer:volunteer_profile_manage", kwargs={"pk": another_profile.id}
            )
        )
        assert response.status_code == 200

    def test_review_page_shows_prior_year_history(
        self, client, admin_user, django_user_model, conference
    ):
        past = Conference.objects.create(
            year=2024, name="PyLadiesCon 2024", slug="2024"
        )
        applicant = django_user_model.objects.create_user(username="returning")
        role = Role.objects.create(short_name="Developer", description="d")
        prior = VolunteerProfile.objects.create(
            user=applicant,
            conference=past,
            discord_username="d",
            application_status=ApplicationStatus.APPROVED,
        )
        prior.roles.add(role)
        current = VolunteerProfile.objects.create(
            user=applicant, conference=conference, discord_username="d2"
        )

        client.force_login(admin_user)
        response = client.get(
            reverse("volunteer:volunteer_profile_manage", kwargs={"pk": current.id})
        )

        assert response.status_code == 200
        history = list(response.context["volunteer_history"])
        assert prior in history
        assert current not in history
        assert role.short_name in response.content.decode()

    def test_manage_volunteers_view_is_staff(
        self, client, portal_user, django_user_model, conference
    ):
        another_user = django_user_model.objects.create_user(
            username="other",
        )
        another_profile = VolunteerProfile(user=another_user, conference=conference)
        another_profile.save()

        portal_user.is_staff = True
        portal_user.save()

        client.force_login(portal_user)
        response = client.get(
            reverse(
                "volunteer:volunteer_profile_manage", kwargs={"pk": another_profile.id}
            )
        )
        assert response.status_code == 200

    def test_approve_volunteer_profile_valid_data(
        self, client, portal_user, django_user_model, conference
    ):
        profile = VolunteerProfile(user=portal_user, conference=conference)
        profile.save()

        another_user = django_user_model.objects.create_user(
            username="other",
        )
        another_profile = VolunteerProfile(user=another_user, conference=conference)
        another_profile.save()

        portal_user.is_superuser = True
        portal_user.save()

        team = Team(
            short_name="Test Team",
            description="Test Description",
            conference=conference,
        )
        team.save()
        team.team_leads.add(profile)

        role = Role(short_name="Test Role", description="Test Role Description")
        role.save()
        another_profile.roles.add(role)

        client.force_login(portal_user)
        response = client.post(
            reverse(
                "volunteer:volunteer_profile_manage", kwargs={"pk": another_profile.id}
            ),
            data={"teams": [team.id], "roles": [role.id]},
        )

        assert response.status_code == 302
        another_profile.refresh_from_db()
        assert another_profile.application_status == ApplicationStatus.APPROVED

        assert another_profile.teams.count() == 1
        assert another_profile.teams.first().short_name == team.short_name

        assert another_profile.roles.count() == 1
        assert another_profile.roles.first().short_name == role.short_name

    def test_approve_volunteer_profile_data_not_valid(
        self, client, portal_user, django_user_model, conference
    ):
        profile = VolunteerProfile(user=portal_user, conference=conference)
        profile.save()

        another_user = django_user_model.objects.create_user(
            username="other",
        )
        another_profile = VolunteerProfile(user=another_user, conference=conference)
        another_profile.save()

        portal_user.is_superuser = True
        portal_user.save()

        client.force_login(portal_user)

        # no such team or role
        response = client.post(
            reverse(
                "volunteer:volunteer_profile_manage", kwargs={"pk": another_profile.id}
            ),
            data={"teams": [111]},
        )

        # stays in the same page because of errors
        assert response.status_code == 200
        another_profile.refresh_from_db()

        # application status remains pending and no teams or roles are assigned
        assert another_profile.application_status == ApplicationStatus.PENDING
        assert another_profile.teams.count() == 0
        assert another_profile.roles.count() == 0

    def test_resend_onboarding_email_if_approved(
        self, client, portal_user, django_user_model, conference
    ):
        language = Language.objects.create(code="en", name="English")
        profile = VolunteerProfile(user=portal_user, conference=conference)
        profile.save()
        profile.language.add(language)

        another_user = django_user_model.objects.create_user(
            username="other",
        )
        another_profile = VolunteerProfile(user=another_user, conference=conference)
        another_profile.application_status = ApplicationStatus.APPROVED
        another_profile.save()
        another_profile.language.add(language)

        portal_user.is_superuser = True
        portal_user.save()

        client.force_login(portal_user)
        response = client.post(
            reverse(
                "volunteer:resend_onboarding_email", kwargs={"pk": another_profile.id}
            ),
        )

        # redirected to the manage volunteer page because it was successful
        messages = list(get_messages(response.wsgi_request))
        assert len(messages) == 1
        assert "Onboarding email was sent successfully." in messages[0].message

    @pytest.mark.parametrize(
        "application_status",
        [
            ApplicationStatus.CANCELLED,
            ApplicationStatus.REJECTED,
            ApplicationStatus.PENDING,
        ],
    )
    def test_resend_onboarding_email_not_sent_if_not_approved(
        self, client, portal_user, django_user_model, application_status, conference
    ):
        language = Language.objects.create(code="en", name="English")
        profile = VolunteerProfile(user=portal_user, conference=conference)
        profile.save()
        profile.language.add(language)

        another_user = django_user_model.objects.create_user(
            username="other",
        )
        another_profile = VolunteerProfile(user=another_user, conference=conference)
        another_profile.application_status = application_status
        another_profile.save()
        another_profile.language.add(language)

        portal_user.is_superuser = True
        portal_user.save()

        client.force_login(portal_user)
        response = client.post(
            reverse(
                "volunteer:resend_onboarding_email", kwargs={"pk": another_profile.id}
            ),
        )
        messages = list(get_messages(response.wsgi_request))
        assert len(messages) == 1
        assert (
            "Onboarding email can only be sent to approved volunteers."
            in messages[0].message
        )

    def test_resend_onboarding_email_not_sent_if_no_such_object(
        self, client, portal_user
    ):

        portal_user.is_superuser = True
        portal_user.save()

        client.force_login(portal_user)

        response = client.post(
            reverse("volunteer:resend_onboarding_email", kwargs={"pk": 123456}),
        )
        messages = list(get_messages(response.wsgi_request))
        assert len(messages) == 1
        assert "Volunteer profile not found." in messages[0].message


@pytest.mark.django_db
class TestCancelVolunteering:

    def test_cancel_volunteering_by_volunteer_themselves(
        self, client, portal_user, django_user_model, conference
    ):
        """Test that volunteers can cancel their own application."""
        profile = VolunteerProfile(user=portal_user, conference=conference)
        profile.application_status = ApplicationStatus.APPROVED
        profile.save()

        # Create a team and add volunteer to it
        team = Team(
            short_name="Test Team",
            description="Test Description",
            conference=conference,
        )
        team.save()
        profile.teams.add(team)

        client.force_login(portal_user)
        response = client.post(
            reverse("volunteer:cancel_volunteering", kwargs={"pk": profile.id})
        )

        # Check redirect
        assertRedirects(response, reverse("volunteer:index"))

        # Check profile was updated
        profile.refresh_from_db()
        assert profile.application_status == ApplicationStatus.CANCELLED
        assert profile.teams.count() == 0

        # Check success message
        messages = list(get_messages(response.wsgi_request))
        assert len(messages) == 1
        assert (
            "Your volunteer application has been cancelled successfully."
            in messages[0].message
        )

    def test_a_cancelled_lead_no_longer_leads(
        self, client, portal_user, django_user_model, conference, mailoutbox
    ):
        """Leading a team opens its dashboard and its applicants, so it ends
        with the rest, for a team they lead without being a member too."""
        lead = VolunteerProfile.objects.create(
            user=portal_user,
            conference=conference,
            application_status=ApplicationStatus.APPROVED,
        )
        co_lead = VolunteerProfile.objects.create(
            user=django_user_model.objects.create_user(
                username="colead", email="colead@example.com"
            ),
            conference=conference,
            application_status=ApplicationStatus.APPROVED,
        )
        applicant = VolunteerProfile.objects.create(
            user=django_user_model.objects.create_user(username="applicant"),
            conference=conference,
        )
        member_of = Team.objects.create(
            short_name="Comms", description="d", conference=conference
        )
        lead_only = Team.objects.create(
            short_name="Design", description="d", conference=conference
        )
        lead.teams.add(member_of)
        for team in (member_of, lead_only):
            team.team_leads.add(lead, co_lead)
        client.force_login(portal_user)
        dashboard = reverse("team_dashboard", kwargs={"pk": lead_only.pk})
        assert client.get(dashboard).status_code == 200
        mailoutbox.clear()

        client.post(reverse("volunteer:cancel_volunteering", kwargs={"pk": lead.pk}))

        assert not lead.team_leads.exists()
        assert client.get(dashboard).status_code == 403
        add = reverse(
            "team_add_applicant",
            kwargs={"pk": lead_only.pk, "profile_pk": applicant.pk},
        )
        assert client.post(add).status_code == 403
        assert not applicant.teams.exists()
        # The other lead hears about each team once; the one who left does not.
        notices = [m for m in mailoutbox if "Team Member Cancelled" in m.subject]
        assert [m.to for m in notices] == [["colead@example.com"]] * 2

    def test_cancel_volunteering_by_staff(
        self, client, portal_user, django_user_model, conference
    ):
        """Test that staff can cancel volunteer applications."""
        volunteer_user = django_user_model.objects.create_user(username="volunteer")
        profile = VolunteerProfile(user=volunteer_user, conference=conference)
        profile.application_status = ApplicationStatus.APPROVED
        profile.save()

        # Create a team and add volunteer to it
        team = Team(
            short_name="Test Team",
            description="Test Description",
            conference=conference,
        )
        team.save()
        profile.teams.add(team)

        # Make portal_user staff
        portal_user.is_staff = True
        portal_user.save()

        client.force_login(portal_user)
        response = client.post(
            reverse("volunteer:cancel_volunteering", kwargs={"pk": profile.id})
        )

        # Check redirect
        assertRedirects(response, reverse("volunteer:volunteer_profile_list"))

        # Check profile was updated
        profile.refresh_from_db()
        assert profile.application_status == ApplicationStatus.CANCELLED
        assert profile.teams.count() == 0

    def test_cancel_volunteering_permission_denied(
        self, client, portal_user, django_user_model, conference
    ):
        """Test that users cannot cancel other users' applications without permission."""
        volunteer_user = django_user_model.objects.create_user(username="volunteer")
        profile = VolunteerProfile(user=volunteer_user, conference=conference)
        profile.application_status = ApplicationStatus.APPROVED
        profile.save()

        client.force_login(portal_user)
        response = client.post(
            reverse("volunteer:cancel_volunteering", kwargs={"pk": profile.id})
        )
        assert response.status_code == 403

        # Check profile was NOT updated
        profile.refresh_from_db()
        assert profile.application_status == ApplicationStatus.APPROVED

    def test_cancel_already_cancelled_application(
        self, client, portal_user, conference
    ):
        """Test that cancelling an already cancelled application shows warning."""
        profile = VolunteerProfile(user=portal_user, conference=conference)
        profile.application_status = ApplicationStatus.CANCELLED
        profile.save()

        client.force_login(portal_user)
        response = client.post(
            reverse("volunteer:cancel_volunteering", kwargs={"pk": profile.id})
        )

        # Check redirect
        assertRedirects(
            response,
            reverse("volunteer:volunteer_profile_detail", kwargs={"pk": profile.id}),
        )

        # Check warning message
        messages = list(get_messages(response.wsgi_request))
        assert len(messages) == 1
        assert "This volunteer application is already cancelled." in messages[0].message

    def test_cancel_volunteering_nonexistent_profile(self, client, portal_user):
        """Test cancelling a non-existent profile returns error."""
        client.force_login(portal_user)
        response = client.post(
            reverse("volunteer:cancel_volunteering", kwargs={"pk": 99999})
        )
        assert response.status_code == 403

    def test_cancel_volunteering_with_team_leads(
        self, client, portal_user, django_user_model, conference
    ):
        """Test that cancelling volunteering sends notifications to team leads."""
        # Create volunteer
        profile = VolunteerProfile(user=portal_user, conference=conference)
        profile.application_status = ApplicationStatus.APPROVED
        profile.save()

        # Create team lead
        team_lead_user = django_user_model.objects.create_user(
            username="teamlead", email="teamlead@example.com"
        )
        team_lead_profile = VolunteerProfile(user=team_lead_user, conference=conference)
        team_lead_profile.save()

        # Create team with lead
        team = Team(
            short_name="Test Team",
            description="Test Description",
            conference=conference,
        )
        team.save()
        team.team_leads.add(team_lead_profile)
        profile.teams.add(team)

        client.force_login(portal_user)
        client.post(reverse("volunteer:cancel_volunteering", kwargs={"pk": profile.id}))

        # Check that the cancellation was successful
        profile.refresh_from_db()
        assert profile.application_status == ApplicationStatus.CANCELLED
        assert profile.teams.count() == 0

    def test_cancel_volunteering_generic_exception(
        self, client, portal_user, monkeypatch, conference
    ):
        """Test the generic exception handler in cancel volunteering."""
        profile = VolunteerProfile(user=portal_user, conference=conference)
        profile.application_status = ApplicationStatus.APPROVED
        profile.save()

        # Mock the save method to raise an exception
        def mock_save(*args, **kwargs):
            raise Exception("Database error")

        monkeypatch.setattr(VolunteerProfile, "save", mock_save)

        client.force_login(portal_user)
        response = client.post(
            reverse("volunteer:cancel_volunteering", kwargs={"pk": profile.id})
        )

        # Should redirect to profile detail page on exception
        assertRedirects(
            response,
            reverse("volunteer:volunteer_profile_detail", kwargs={"pk": profile.id}),
        )

        # Check error message
        messages = list(get_messages(response.wsgi_request))
        assert len(messages) == 1
        assert "An error occurred while cancelling:" in messages[0].message

    def test_volunteer_table_render_actions_approved_branch(
        self, portal_user, django_user_model, conference
    ):
        """Test the render_actions method specifically for APPROVED status to ensure branch coverage."""
        import uuid

        from volunteer.views import VolunteerProfileTable

        # Create a profile with APPROVED status
        another_user = django_user_model.objects.create_user(
            username=f"testuser_{uuid.uuid4().hex[:8]}"
        )
        profile = VolunteerProfile(user=another_user, conference=conference)
        profile.application_status = ApplicationStatus.APPROVED
        profile.save()

        # Ensure we're testing the right status
        assert profile.application_status == ApplicationStatus.APPROVED

        # Create table instance and call render_actions directly
        table = VolunteerProfileTable([])
        result = table.render_actions("", profile)

        # Verify the APPROVED branch was executed and we get expected result
        assert result is not None
        assert "btn-info" in result
        assert "Manage" in result
        assert "volunteer_profile_manage" in result

    def test_volunteer_table_render_actions_edge_cases(
        self, portal_user, django_user_model, conference
    ):
        """Test render_actions with different application statuses to ensure full branch coverage."""
        import uuid

        from volunteer.views import VolunteerProfileTable

        table = VolunteerProfileTable([])

        # Test with REJECTED status (should return empty string)
        user1 = django_user_model.objects.create_user(
            username=f"user_rejected_{uuid.uuid4().hex[:8]}"
        )
        profile1 = VolunteerProfile(user=user1, conference=conference)
        profile1.application_status = ApplicationStatus.REJECTED
        profile1.save()

        result1 = table.render_actions("", profile1)
        assert result1 == ""

        # Test with CANCELLED status (should return empty string)
        user2 = django_user_model.objects.create_user(
            username=f"user_cancelled_{uuid.uuid4().hex[:8]}"
        )
        profile2 = VolunteerProfile(user=user2, conference=conference)
        profile2.application_status = ApplicationStatus.CANCELLED
        profile2.save()

        result2 = table.render_actions("", profile2)
        assert result2 == ""


@pytest.mark.django_db
class TestVolunteerListYearSwitcher:
    def test_defaults_to_active_and_switches_year(
        self, client, admin_user, django_user_model, conference
    ):
        past = Conference.objects.create(
            year=2024, name="PyLadiesCon 2024", slug="2024"
        )
        active_user = django_user_model.objects.create_user(
            "activevol", email="a@example.com"
        )
        past_user = django_user_model.objects.create_user(
            "pastvol", email="p@example.com"
        )
        active_profile = VolunteerProfile.objects.create(
            user=active_user, conference=conference, discord_username="a"
        )
        past_profile = VolunteerProfile.objects.create(
            user=past_user, conference=past, discord_username="p"
        )
        client.force_login(admin_user)
        url = reverse("volunteer:volunteer_profile_list")

        default_list = list(client.get(url).context["object_list"])
        assert active_profile in default_list
        assert past_profile not in default_list

        switched_list = list(
            client.get(f"{url}?conference={past.pk}").context["object_list"]
        )
        assert past_profile in switched_list
        assert active_profile not in switched_list


@pytest.mark.django_db
class TestMyConferences:
    def test_lists_users_editions_newest_first(self, client, portal_user, conference):
        past = Conference.objects.create(
            year=2024, name="PyLadiesCon 2024", slug="2024"
        )
        VolunteerProfile.objects.create(
            user=portal_user, conference=conference, discord_username="d"
        )
        VolunteerProfile.objects.create(
            user=portal_user, conference=past, discord_username="d"
        )
        client.force_login(portal_user)

        response = client.get(reverse("volunteer:my_conferences"))

        assert response.status_code == 200
        profiles = list(response.context["profiles"])
        assert [p.conference.year for p in profiles] == [2025, 2024]
        assert "Your Conferences" in response.content.decode()

    def test_only_shows_own_profiles(self, client, portal_user, conference):
        from django.contrib.auth.models import User

        other = User.objects.create_user("other", email="o@example.com")
        VolunteerProfile.objects.create(
            user=other, conference=conference, discord_username="d"
        )
        VolunteerProfile.objects.create(
            user=portal_user, conference=conference, discord_username="d"
        )
        client.force_login(portal_user)

        response = client.get(reverse("volunteer:my_conferences"))

        profiles = list(response.context["profiles"])
        assert len(profiles) == 1
        assert profiles[0].user == portal_user

    def test_requires_login(self, client):
        response = client.get(reverse("volunteer:my_conferences"))
        assert response.status_code == 302


@pytest.mark.django_db
class TestTeamList:
    def test_lists_active_edition_teams_with_switcher(
        self, client, admin_user, conference
    ):
        past = Conference.objects.create(
            year=2024, name="PyLadiesCon 2024", slug="2024"
        )
        active_team = Team.objects.create(
            short_name="Active Team", description="a", conference=conference
        )
        past_team = Team.objects.create(
            short_name="Past Team", description="p", conference=past
        )
        client.force_login(admin_user)
        url = reverse("teams")

        default_teams = list(client.get(url).context["teams"])
        assert active_team in default_teams
        assert past_team not in default_teams

        switched = list(client.get(f"{url}?conference={past.pk}").context["teams"])
        assert past_team in switched
        assert active_team not in switched

    def test_invalid_conference_falls_back_to_active(
        self, client, admin_user, conference
    ):
        active_team = Team.objects.create(
            short_name="Active Team", description="a", conference=conference
        )
        client.force_login(admin_user)
        teams = list(
            client.get(reverse("teams") + "?conference=99999").context["teams"]
        )
        assert active_team in teams

    def test_list_shows_edit_action(self, client, admin_user, conference):
        team = Team.objects.create(
            short_name="Comms", description="d", conference=conference
        )
        client.force_login(admin_user)
        response = client.get(reverse("teams"))
        assert reverse("team_edit", kwargs={"pk": team.pk}) in response.content.decode()

    def test_stats_header_zeroes_without_active_conference(
        self, client, admin_user, conference
    ):
        conference.is_active = False
        conference.save()
        client.force_login(admin_user)
        response = client.get(reverse("teams"))
        assert response.status_code == 200
        assert response.context["selected_conference"] is None
        assert response.context["onboarded_count"] == 0
        assert response.context["teams_count"] == 0
        assert response.context["languages_count"] == 0


@pytest.mark.django_db
class TestTeamCRUD:
    def test_create_team(self, client, admin_user, conference):
        client.force_login(admin_user)
        response = client.post(
            reverse("team_new"),
            {
                "conference": conference.pk,
                "short_name": "Comms",
                "description": "Communications",
                "open_to_new_members": "on",
            },
            follow=True,
        )
        assert response.status_code == 200
        team = Team.objects.get(short_name="Comms")
        assert team.conference == conference  # the chosen edition
        assert team.open_to_new_members is True

    def test_team_form_notes_markdown_support(self, client, admin_user, conference):
        client.force_login(admin_user)
        response = client.get(reverse("team_new"))
        assert response.status_code == 200
        content = response.content.decode()
        assert "Markdown supported" in content
        # Required fields carry the wrapper class the stylesheet turns into "*".
        assert 'class="mb-3 required"' in content

    def test_update_team(self, client, admin_user, conference):
        team = Team.objects.create(
            short_name="Comms", description="old", conference=conference
        )
        client.force_login(admin_user)
        response = client.post(
            reverse("team_edit", kwargs={"pk": team.pk}),
            {
                "conference": conference.pk,
                "short_name": "Comms",
                "description": "new description",
            },
            follow=True,
        )
        assert response.status_code == 200
        team.refresh_from_db()
        assert team.description == "new description"
        assert team.open_to_new_members is False  # unchecked

    def test_create_team_for_a_chosen_non_active_conference(
        self, client, admin_user, conference
    ):
        past = Conference.objects.create(
            year=2020, name="PyLadiesCon 2020", slug="2020"
        )
        client.force_login(admin_user)
        client.post(
            reverse("team_new"),
            {"conference": past.pk, "short_name": "Comms", "description": "d"},
            follow=True,
        )
        assert Team.objects.get(short_name="Comms").conference == past

    def test_create_team_works_without_active_conference(
        self, client, admin_user, conference
    ):
        # The conference is chosen on the form, so team creation no longer
        # depends on an active edition existing.
        conference.is_active = False
        conference.save()
        client.force_login(admin_user)
        client.post(
            reverse("team_new"),
            {"conference": conference.pk, "short_name": "Infra", "description": "d"},
            follow=True,
        )
        assert Team.objects.get(short_name="Infra").conference == conference

    def test_team_form_shows_conference_selector(self, client, admin_user, conference):
        client.force_login(admin_user)
        content = client.get(reverse("team_new")).content.decode()
        assert 'name="conference"' in content

    def test_edit_team_form_renders_with_selector(self, client, admin_user, conference):
        team = Team.objects.create(
            short_name="Comms", description="d", conference=conference
        )
        client.force_login(admin_user)
        response = client.get(reverse("team_edit", kwargs={"pk": team.pk}))
        assert response.status_code == 200
        assert 'name="conference"' in response.content.decode()

    def test_delete_team(self, client, admin_user, conference):
        team = Team.objects.create(
            short_name="Comms", description="d", conference=conference
        )
        client.force_login(admin_user)
        response = client.post(
            reverse("team_delete", kwargs={"pk": team.pk}), follow=True
        )
        assert response.status_code == 200
        assert not Team.objects.filter(pk=team.pk).exists()

    def test_team_crud_requires_admin(self, client, portal_user, conference):
        team = Team.objects.create(
            short_name="Comms", description="d", conference=conference
        )
        client.force_login(portal_user)  # not staff/superuser
        urls = [
            reverse("team_new"),
            reverse("team_edit", kwargs={"pk": team.pk}),
            reverse("team_delete", kwargs={"pk": team.pk}),
        ]
        for url in urls:
            assert client.get(url).status_code in (302, 403)

    def test_detail_has_back_to_teams_link(self, client, admin_user, conference):
        team = Team.objects.create(
            short_name="Comms", description="d", conference=conference
        )
        client.force_login(admin_user)
        response = client.get(reverse("team_detail", kwargs={"pk": team.pk}))
        assert response.status_code == 200
        content = response.content.decode()
        assert reverse("teams") in content
        # Member rosters were removed (they live on the dashboard now).
        assert "Pending Members" not in content
        assert "Approved Members" not in content
        assert reverse("team_dashboard", kwargs={"pk": team.pk}) in content


@pytest.mark.django_db
class TestTeamDashboard:
    def _team(self, conference):
        return Team.objects.create(
            short_name="Comms", description="d", conference=conference
        )

    def test_admin_sees_dashboard_with_rosters(
        self, client, admin_user, conference, django_user_model
    ):
        team = self._team(conference)
        approved = VolunteerProfile.objects.create(
            user=django_user_model.objects.create_user("m1"),
            conference=conference,
            application_status=ApplicationStatus.APPROVED,
        )
        approved.teams.add(team)
        pending = VolunteerProfile.objects.create(
            user=django_user_model.objects.create_user("m2"),
            conference=conference,
            application_status=ApplicationStatus.PENDING,
        )
        pending.teams.add(team)
        client.force_login(admin_user)

        response = client.get(reverse("team_dashboard", kwargs={"pk": team.pk}))

        assert response.status_code == 200
        assert response.context["is_admin"] is True
        assert response.context["can_manage_members"] is True
        content = response.content.decode()
        # Admin sees the manage action into the volunteer review view.
        assert (
            reverse("volunteer:volunteer_profile_manage", kwargs={"pk": pending.pk})
            in content
        )
        # Roster status filter chips + filterable sections are present.
        assert "js-roster-filter" in content
        assert 'data-roster-section="pending"' in content

    def test_team_lead_sees_dashboard_without_admin_flag(
        self, client, portal_user, conference
    ):
        team = self._team(conference)
        lead = VolunteerProfile.objects.create(
            user=portal_user,
            conference=conference,
            application_status=ApplicationStatus.APPROVED,
        )
        team.team_leads.add(lead)
        client.force_login(portal_user)

        response = client.get(reverse("team_dashboard", kwargs={"pk": team.pk}))

        assert response.status_code == 200
        assert response.context["is_admin"] is False
        assert response.context["can_manage_members"] is True

    def test_dashboard_shows_volunteering_resources(
        self, client, admin_user, conference
    ):
        # Leads point new members at the team descriptions/responsibilities.
        team = self._team(conference)
        client.force_login(admin_user)
        content = client.get(
            reverse("team_dashboard", kwargs={"pk": team.pk})
        ).content.decode()
        assert "Volunteer resources" in content
        assert "Responsibilities" in content

    def test_non_lead_volunteer_denied(self, client, portal_user, conference):
        team = self._team(conference)
        VolunteerProfile.objects.create(
            user=portal_user,
            conference=conference,
            application_status=ApplicationStatus.APPROVED,
        )
        client.force_login(portal_user)
        response = client.get(reverse("team_dashboard", kwargs={"pk": team.pk}))
        assert response.status_code in (302, 403)

    def test_nonexistent_team_redirects_for_admin(self, client, admin_user):
        client.force_login(admin_user)
        response = client.get(reverse("team_dashboard", kwargs={"pk": 99999}))
        assert response.status_code == 302

    def test_nonexistent_team_denied_for_non_admin(self, client, portal_user):
        client.force_login(portal_user)
        response = client.get(reverse("team_dashboard", kwargs={"pk": 99999}))
        assert response.status_code in (302, 403)


@pytest.mark.django_db
class TestUnifiedRails:
    """One rule everywhere: rails are menus of sections + actions, never data
    rows. Organizer pages share the Organize rail; a non-staff lead never sees
    it (its links would 403 for them)."""

    def _profile(self, user, conference):
        return VolunteerProfile.objects.create(
            user=user,
            conference=conference,
            application_status=ApplicationStatus.APPROVED,
        )

    def _active_href(self, content, url):
        flat = " ".join(content.split())
        return f'active" href="{url}"' in flat

    def test_team_list_shows_organize_rail_teams_active(
        self, client, admin_user, conference
    ):
        Team.objects.create(short_name="Alpha", description="d", conference=conference)
        client.force_login(admin_user)
        content = client.get(reverse("teams")).content.decode()
        assert 'id="appSidebar"' in content
        # All four sections plus the sponsorship group are one click away.
        assert reverse("organizer_dashboard") in content
        assert reverse("volunteer:volunteers_list") in content
        assert reverse("conference_list") in content
        assert reverse("sponsorship:sponsorship_list") in content
        assert self._active_href(content, reverse("teams"))
        assert not self._active_href(content, reverse("organizer_dashboard"))

    def test_dashboard_rail_has_no_sibling_team_rows(
        self, client, admin_user, conference
    ):
        a = Team.objects.create(
            short_name="Alpha", description="d", conference=conference
        )
        b = Team.objects.create(
            short_name="Bravo", description="d", conference=conference
        )
        client.force_login(admin_user)
        content = client.get(
            reverse("team_dashboard", kwargs={"pk": a.pk})
        ).content.decode()
        assert 'id="appSidebar"' in content
        assert self._active_href(content, reverse("teams"))
        # The rail is a menu, not a master list: no sibling team rows anywhere.
        assert reverse("team_dashboard", kwargs={"pk": b.pk}) not in content
        assert "Bravo" not in content

    def test_lead_gets_personal_rail_not_organize_rail(
        self, client, portal_user, conference, django_user_model
    ):
        led = Team.objects.create(
            short_name="LedTeam", description="d", conference=conference
        )
        other = Team.objects.create(
            short_name="OtherTeam", description="d", conference=conference
        )
        led.team_leads.add(self._profile(portal_user, conference))
        other.team_leads.add(
            self._profile(django_user_model.objects.create_user("ol"), conference)
        )
        client.force_login(portal_user)
        response = client.get(reverse("team_dashboard", kwargs={"pk": led.pk}))
        assert response.status_code == 200
        content = response.content.decode()
        # A non-staff lead gets their personal rail, My teams current...
        assert 'id="appSidebar"' in content
        assert self._active_href(content, reverse("my_teams"))
        # ...never the Organize rail, whose links would 403 for them.
        assert reverse("volunteer:volunteers_list") not in content
        assert reverse("conference_list") not in content
        # Other teams' names still never leak onto the page.
        assert "OtherTeam" not in content

    def test_volunteers_list_and_review_show_rail_volunteers_active(
        self, client, admin_user, portal_user, conference
    ):
        profile = VolunteerProfile.objects.create(
            user=portal_user, conference=conference
        )
        client.force_login(admin_user)
        volunteers_url = reverse("volunteer:volunteers_list")
        for url in (
            volunteers_url,
            reverse("volunteer:volunteer_profile_manage", kwargs={"pk": profile.pk}),
        ):
            content = client.get(url).content.decode()
            assert 'id="appSidebar"' in content
            assert self._active_href(content, volunteers_url)

    def test_start_next_year_in_rail_on_every_organizer_page(
        self, client, admin_user, conference
    ):
        # autouse conference_date is in the past -> the action is available,
        # and the shared rail carries it even on pages that never passed the
        # flag themselves (the team list here).
        client.force_login(admin_user)
        content = client.get(reverse("teams")).content.decode()
        assert reverse("start_new_year") in content

    def test_start_next_year_hidden_while_edition_running(
        self, client, admin_user, conference
    ):
        conference.conference_date = None
        conference.save()
        client.force_login(admin_user)
        content = client.get(reverse("teams")).content.decode()
        assert reverse("start_new_year") not in content


@pytest.mark.django_db
class TestVolunteerRail:
    """The personal rail: identical on the hub, My teams, and My conferences."""

    def _active_href(self, content, url):
        flat = " ".join(content.split())
        return f'active" href="{url}"' in flat

    def _assert_personal_rail(self, content):
        assert 'id="appSidebar"' in content
        assert reverse("volunteer:index") in content
        assert reverse("my_teams") in content
        assert reverse("volunteer:my_conferences") in content

    def test_hub_shows_rail_overview_active(self, client, portal_user, conference):
        client.force_login(portal_user)
        content = client.get(reverse("volunteer:index")).content.decode()
        self._assert_personal_rail(content)
        assert self._active_href(content, reverse("volunteer:index"))
        # No profile yet -> no "My profile" item.
        assert "My profile" not in content

    def test_my_teams_shows_rail_teams_active(self, client, portal_user, conference):
        client.force_login(portal_user)
        content = client.get(reverse("my_teams")).content.decode()
        self._assert_personal_rail(content)
        assert self._active_href(content, reverse("my_teams"))

    def test_my_conferences_shows_rail_conferences_active(
        self, client, portal_user, conference
    ):
        client.force_login(portal_user)
        content = client.get(reverse("volunteer:my_conferences")).content.decode()
        self._assert_personal_rail(content)
        assert self._active_href(content, reverse("volunteer:my_conferences"))

    def test_own_profile_shows_rail_profile_active(
        self, client, portal_user, conference
    ):
        profile = VolunteerProfile.objects.create(
            user=portal_user, conference=conference
        )
        client.force_login(portal_user)
        detail_url = reverse(
            "volunteer:volunteer_profile_detail", kwargs={"pk": profile.pk}
        )
        content = client.get(detail_url).content.decode()
        self._assert_personal_rail(content)
        assert self._active_href(content, detail_url)

    def test_staff_viewing_other_profile_gets_organize_rail(
        self, client, admin_user, portal_user, conference
    ):
        profile = VolunteerProfile.objects.create(
            user=portal_user, conference=conference
        )
        client.force_login(admin_user)
        content = client.get(
            reverse("volunteer:volunteer_profile_detail", kwargs={"pk": profile.pk})
        ).content.decode()
        # Someone else's profile is not "my volunteering": the organizer is
        # reviewing volunteers, so the Organize rail is current there.
        assert 'id="appSidebar"' in content
        assert self._active_href(content, reverse("volunteer:volunteers_list"))
        assert reverse("my_teams") not in content

    def test_create_form_shows_rail_overview_active(
        self, client, portal_user, conference
    ):
        # No profile exists yet, so there is no My profile item to highlight;
        # the flow starts and returns at Overview.
        client.force_login(portal_user)
        content = client.get(
            reverse("volunteer:volunteer_profile_new")
        ).content.decode()
        self._assert_personal_rail(content)
        assert self._active_href(content, reverse("volunteer:index"))

    def test_edit_form_shows_rail_profile_active(self, client, portal_user, conference):
        profile = VolunteerProfile.objects.create(
            user=portal_user, conference=conference
        )
        client.force_login(portal_user)
        content = client.get(
            reverse("volunteer:volunteer_profile_edit", kwargs={"pk": profile.pk})
        ).content.decode()
        self._assert_personal_rail(content)
        assert self._active_href(
            content,
            reverse("volunteer:volunteer_profile_detail", kwargs={"pk": profile.pk}),
        )


@pytest.mark.django_db
class TestUnassignedApplicants:
    """Leads can see, and pull in, applicants who picked no team."""

    def _lead_team(self, portal_user, conference):
        team = Team.objects.create(
            short_name="Comms", description="d", conference=conference
        )
        lead = VolunteerProfile.objects.create(
            user=portal_user,
            conference=conference,
            application_status=ApplicationStatus.APPROVED,
        )
        team.team_leads.add(lead)
        return team

    def _applicant(self, django_user_model, username, conference, **kwargs):
        return VolunteerProfile.objects.create(
            user=django_user_model.objects.create_user(username),
            conference=conference,
            application_status=kwargs.get("status", ApplicationStatus.PENDING),
        )

    def test_lead_sees_unassigned_applicants(
        self, client, portal_user, conference, django_user_model
    ):
        team = self._lead_team(portal_user, conference)
        applicant = self._applicant(django_user_model, "app", conference)
        client.force_login(portal_user)
        response = client.get(reverse("team_dashboard", kwargs={"pk": team.pk}))
        assert applicant in list(response.context["unassigned_applicants"])
        content = response.content.decode()
        assert "Applicants without a team" in content
        assert (
            reverse(
                "team_add_applicant",
                kwargs={"pk": team.pk, "profile_pk": applicant.pk},
            )
            in content
        )

    def test_assigned_and_nonpending_are_excluded(
        self, client, portal_user, conference, django_user_model
    ):
        team = self._lead_team(portal_user, conference)
        other = Team.objects.create(
            short_name="Other", description="d", conference=conference
        )
        assigned = self._applicant(django_user_model, "assigned", conference)
        assigned.teams.add(other)
        approved = self._applicant(
            django_user_model,
            "appr",
            conference,
            status=ApplicationStatus.APPROVED,
        )
        client.force_login(portal_user)
        unassigned = list(
            client.get(reverse("team_dashboard", kwargs={"pk": team.pk})).context[
                "unassigned_applicants"
            ]
        )
        assert assigned not in unassigned  # already on a team
        assert approved not in unassigned  # not pending

    def test_lead_can_add_applicant_to_their_team(
        self, client, portal_user, conference, django_user_model
    ):
        team = self._lead_team(portal_user, conference)
        applicant = self._applicant(django_user_model, "app", conference)
        client.force_login(portal_user)
        response = client.post(
            reverse(
                "team_add_applicant",
                kwargs={"pk": team.pk, "profile_pk": applicant.pk},
            )
        )
        assertRedirects(response, reverse("team_dashboard", kwargs={"pk": team.pk}))
        assert team in applicant.teams.all()
        # ...and now shows in the team's pending roster.
        assert applicant in Team.objects.get(pk=team.pk).pending_members

    def test_non_lead_cannot_add(
        self, client, portal_user, conference, django_user_model
    ):
        team = Team.objects.create(
            short_name="Comms", description="d", conference=conference
        )
        applicant = self._applicant(django_user_model, "app", conference)
        client.force_login(portal_user)  # not a lead of this team
        response = client.post(
            reverse(
                "team_add_applicant",
                kwargs={"pk": team.pk, "profile_pk": applicant.pk},
            )
        )
        assert response.status_code in (302, 403)
        assert applicant.teams.count() == 0

    def test_add_rejects_already_assigned_applicant(
        self, client, admin_user, conference, django_user_model
    ):
        team = Team.objects.create(
            short_name="Comms", description="d", conference=conference
        )
        other = Team.objects.create(
            short_name="Other", description="d", conference=conference
        )
        applicant = self._applicant(django_user_model, "app", conference)
        applicant.teams.add(other)
        client.force_login(admin_user)
        client.post(
            reverse(
                "team_add_applicant",
                kwargs={"pk": team.pk, "profile_pk": applicant.pk},
            )
        )
        assert list(applicant.teams.all()) == [other]  # unchanged

    def test_add_missing_applicant_warns(self, client, admin_user, conference):
        team = Team.objects.create(
            short_name="Comms", description="d", conference=conference
        )
        client.force_login(admin_user)
        response = client.post(
            reverse("team_add_applicant", kwargs={"pk": team.pk, "profile_pk": 99999})
        )
        assertRedirects(response, reverse("team_dashboard", kwargs={"pk": team.pk}))

    def test_add_missing_team_redirects(
        self, client, admin_user, conference, django_user_model
    ):
        applicant = self._applicant(django_user_model, "app", conference)
        client.force_login(admin_user)
        response = client.post(
            reverse(
                "team_add_applicant", kwargs={"pk": 99999, "profile_pk": applicant.pk}
            )
        )
        assertRedirects(response, reverse("teams"))


@pytest.mark.django_db
class TestMyTeams:
    def _lead(self, user, conference):
        profile = VolunteerProfile.objects.create(
            user=user,
            conference=conference,
            application_status=ApplicationStatus.APPROVED,
        )
        team = Team.objects.create(
            short_name="Led Team", description="d", conference=conference
        )
        team.team_leads.add(profile)
        return team

    def test_requires_login(self, client):
        response = client.get(reverse("my_teams"))
        assert response.status_code == 302

    def test_lead_sees_only_their_teams(self, client, portal_user, conference):
        led = self._lead(portal_user, conference)
        other = Team.objects.create(
            short_name="Other Team", description="d", conference=conference
        )
        client.force_login(portal_user)
        response = client.get(reverse("my_teams"))
        assert response.status_code == 200
        teams = list(response.context["teams"])
        assert led in teams
        assert other not in teams

    def test_non_member_sees_empty_state(self, client, portal_user, conference):
        Team.objects.create(
            short_name="Some Team", description="d", conference=conference
        )
        client.force_login(portal_user)
        response = client.get(reverse("my_teams"))
        assert response.status_code == 200
        assert list(response.context["teams"]) == []
        assert "You're not on any team yet." in response.content.decode()

    def test_member_sees_their_teams_without_the_dashboard(
        self, client, portal_user, conference
    ):
        """Members see the teams they are on with their role; only leads get
        the dashboard link. A pending application shows as under review."""
        profile = VolunteerProfile.objects.create(
            user=portal_user,
            conference=conference,
            application_status=ApplicationStatus.APPROVED,
        )
        design = Team.objects.create(
            short_name="Design Team",
            description="Makes it pretty",
            conference=conference,
        )
        profile.teams.add(design)
        Team.objects.create(
            short_name="Not mine", description="d", conference=conference
        )
        client.force_login(portal_user)
        response = client.get(reverse("my_teams"))
        assert [r["team"] for r in response.context["rows"]] == [design]
        content = response.content.decode()
        assert "Design Team" in content and "Makes it pretty" in content
        assert "Member" in content and "Open dashboard" not in content
        assert reverse("team_dashboard", args=[design.id]) not in content
        assert "Not mine" not in content
        # Same person, pending on next year's edition.
        later = Conference.objects.create(year=2027, name="Next", slug="2027")
        pending = VolunteerProfile.objects.create(user=portal_user, conference=later)
        media = Team.objects.create(
            short_name="Media", description="d", conference=later
        )
        pending.teams.add(media)
        content = client.get(reverse("my_teams")).content.decode()
        assert "Under review" in content and "Media" in content
        # Lead of one team, member of another: both listed, one with the link.
        design.team_leads.add(profile)
        content = client.get(reverse("my_teams")).content.decode()
        assert reverse("team_dashboard", args=[design.id]) in content
        assert "Lead" in content and "Under review" in content

    def test_my_teams_is_reached_from_the_personal_rail_not_a_tab(
        self, client, portal_user, conference
    ):
        """A tab is a hub with a rail of its own. My teams is a page inside
        the volunteer rail, as Sponsors is, so it has no tab: the top nav
        carries it nowhere, and My volunteering carries it for everyone.
        """
        self._lead(portal_user, conference)
        client.force_login(portal_user)
        # A page with no personal rail: the top nav is all there is.
        html = client.get(reverse("chapters")).content.decode()
        assert reverse("my_teams") not in html
        # The rail has it, whether or not they lead anything.
        html = client.get(reverse("volunteer:index")).content.decode()
        assert reverse("my_teams") in html
        client.force_login(
            User.objects.create_user(username="member", email="member@example.com")
        )
        html = client.get(reverse("volunteer:index")).content.decode()
        assert reverse("my_teams") in html


@pytest.mark.django_db
class TestBreadcrumbs:
    def test_list_breadcrumb_links_home(self, client, admin_user, conference):
        client.force_login(admin_user)
        response = client.get(reverse("teams"))
        content = response.content.decode()
        assert 'aria-label="breadcrumb"' in content
        assert reverse("index") in content
        # The template comment must not leak into the rendered page.
        assert "Reusable breadcrumb" not in content

    def test_dashboard_breadcrumb_for_admin_points_to_teams(
        self, client, admin_user, conference
    ):
        team = Team.objects.create(
            short_name="Comms", description="d", conference=conference
        )
        client.force_login(admin_user)
        response = client.get(reverse("team_dashboard", kwargs={"pk": team.pk}))
        content = response.content.decode()
        assert 'aria-label="breadcrumb"' in content
        assert reverse("teams") in content

    def test_dashboard_breadcrumb_for_lead_points_to_my_teams(
        self, client, portal_user, conference
    ):
        team = Team.objects.create(
            short_name="Comms", description="d", conference=conference
        )
        lead = VolunteerProfile.objects.create(
            user=portal_user,
            conference=conference,
            application_status=ApplicationStatus.APPROVED,
        )
        team.team_leads.add(lead)
        client.force_login(portal_user)
        response = client.get(reverse("team_dashboard", kwargs={"pk": team.pk}))
        assert reverse("my_teams") in response.content.decode()


@pytest.mark.django_db
class TestTeamMarkdownDescription:
    def test_dashboard_renders_markdown(self, client, admin_user, conference):
        team = Team.objects.create(
            short_name="Comms", description="**Bold** intro", conference=conference
        )
        client.force_login(admin_user)
        content = client.get(
            reverse("team_dashboard", kwargs={"pk": team.pk})
        ).content.decode()
        assert "<strong>Bold</strong>" in content

    def test_long_description_allowed(self, conference):
        long_text = "x" * 2000  # beyond the old 1000-char CharField limit
        team = Team.objects.create(
            short_name="T", description=long_text, conference=conference
        )
        team.refresh_from_db()
        assert len(team.description) == 2000


def profile_payload(*teams):
    """A valid submission of the volunteer profile form."""
    language, _ = Language.objects.get_or_create(
        code="en", defaults={"name": "English"}
    )
    return {
        "language": [language.pk],
        "github_username": "veevee",
        "discord_username": "veevee",
        "availability_hours_per_week": 1,
        "region": Region.ASIA,
        "teams": [team.pk for team in teams],
    }


@pytest.mark.django_db
class TestAProfileIsItsOwners:
    """Only its owner edits a volunteer profile."""

    @pytest.fixture
    def team(self, conference):
        return Team.objects.create(
            short_name="Program", description="d", conference=conference
        )

    @pytest.fixture
    def member(self, django_user_model, conference, team):
        """An approved volunteer who leads a team."""
        profile = VolunteerProfile.objects.create(
            user=django_user_model.objects.create_user(username="mem"),
            conference=conference,
            application_status=ApplicationStatus.APPROVED,
        )
        profile.teams.add(team)
        team.team_leads.add(profile)
        return profile

    @pytest.fixture
    def stranger(self, django_user_model):
        return django_user_model.objects.create_user(username="mallory")

    def test_a_stranger_cannot_save_over_someone_elses_profile(
        self, client, member, team, stranger
    ):
        url = reverse("volunteer:volunteer_profile_edit", kwargs={"pk": member.pk})
        client.force_login(stranger)
        assert client.post(url, profile_payload(team)).status_code == 404
        member.refresh_from_db()
        assert member.user.username == "mem"
        assert member.github_username is None
        assert not team.team_leads.filter(user=stranger).exists()

    def test_saving_keeps_the_owner(self, client, member, team):
        url = reverse("volunteer:volunteer_profile_edit", kwargs={"pk": member.pk})
        client.force_login(member.user)
        assert client.post(url, profile_payload(team)).status_code == 302
        member.refresh_from_db()
        assert member.user.username == "mem"
        assert member.github_username == "veevee"

    def test_the_form_never_hands_a_profile_to_whoever_saves_it(
        self, member, team, stranger
    ):
        """The view finds only the owner's profile; the form holds the same
        line by itself."""
        form = VolunteerProfileForm(
            profile_payload(team), instance=member, user=stranger
        )
        assert form.is_valid(), form.errors
        form.save()
        member.refresh_from_db()
        assert member.user.username == "mem"

    def test_a_past_profile_cannot_join_the_active_editions_team(self, member, team):
        """An approval from another year is not an approval for this one."""
        past = Conference.objects.create(year=2001, name="Past", slug="past")
        past_team = Team.objects.create(
            short_name="Past team", description="d", conference=past
        )
        profile = VolunteerProfile.objects.create(
            user=member.user,
            conference=past,
            application_status=ApplicationStatus.APPROVED,
        )
        form = VolunteerProfileForm(
            profile_payload(team), instance=profile, user=member.user
        )
        assert list(form.fields["teams"].queryset) == [past_team]
        assert "teams" in form.errors

    def test_saving_keeps_a_team_that_has_closed(self, client, member, team):
        """Updating a handle does not take a lead off their own team."""
        Team.objects.filter(pk=team.pk).update(open_to_new_members=False)
        url = reverse("volunteer:volunteer_profile_edit", kwargs={"pk": member.pk})
        client.force_login(member.user)
        form = client.get(url).context["form"]
        assert list(form.fields["teams"].queryset) == [team]
        assert client.post(url, profile_payload(team)).status_code == 302
        assert list(member.teams.all()) == [team]

    def test_a_closed_team_is_not_offered_to_others(self, member, conference):
        closed = Team.objects.create(
            short_name="Closed",
            description="d",
            conference=conference,
            open_to_new_members=False,
        )
        form = VolunteerProfileForm(
            profile_payload(closed), instance=member, user=member.user
        )
        assert "teams" in form.errors

    def test_a_cancelled_profile_is_not_edited(self, client, member, team):
        """Reapplying is the way back, and it returns to pending review."""
        member.teams.clear()
        member.application_status = ApplicationStatus.CANCELLED
        member.save()
        url = reverse("volunteer:volunteer_profile_edit", kwargs={"pk": member.pk})
        client.force_login(member.user)
        assertRedirects(client.get(url), reverse("volunteer:index"))
        assert client.post(url, profile_payload(team)).status_code == 404
        assert not member.teams.exists()

    def test_applying_twice_goes_back_to_the_first_application(
        self, client, member, team
    ):
        client.force_login(member.user)
        response = client.post(
            reverse("volunteer:volunteer_profile_new"), profile_payload(team)
        )
        assertRedirects(response, reverse("volunteer:index"))
        assert VolunteerProfile.objects.get(user=member.user) == member
