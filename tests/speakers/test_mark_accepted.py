"""An organizer marks a presenter as accepted: the service, the button on
the session page, and the two ways in through the Django admin."""

from datetime import datetime, timezone

import pytest
from django.contrib.auth.models import Permission, User
from django.contrib.messages import get_messages
from django.core import mail
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from pytest_django.asserts import assertRedirects

from speakers.constants import SessionStatus
from speakers.models import (
    ActivityLog,
    ChecklistItem,
    InvitationStatus,
    SessionPresenter,
)
from speakers.seeds import seed_checklists
from speakers.services import (
    AcceptanceError,
    _refuse_off_schedule,
    accept_invitation,
    decline_invitation,
    mark_presenter_accepted,
    send_invitation,
)
from volunteer.constants import ApplicationStatus
from volunteer.models import VolunteerProfile

from .factories import (
    add_presenter,
    make_invitation,
    make_presenter,
    make_session,
    make_settings,
    make_slot,
)


@pytest.fixture
def enabled(conference):
    settings = make_settings(conference)
    seed_checklists(conference)
    return settings


@pytest.fixture
def organizer(db):
    return User.objects.create_user(
        username="organizer", email="org@example.com", is_staff=True
    )


@pytest.fixture
def session(conference, enabled):
    return make_session(conference, title="Django 101", kind="TALK")


@pytest.fixture
def link(conference, session):
    ada = make_presenter(conference, display_name="Ada", email="ada@example.com")
    return add_presenter(session, ada)


def _messages(response):
    return [str(message) for message in get_messages(response.wsgi_request)]


def _accept_url(link):
    return reverse("speakers:session_mark_accepted", args=[link.session.slug, link.pk])


def _form_data(response):
    """What the browser would post back from an admin change page as it
    was rendered: the main form and every inline row."""
    forms = [response.context["adminform"].form]
    for inline in response.context["inline_admin_formsets"]:
        forms.append(inline.formset.management_form)
        forms.extend(inline.formset.forms)
    data = {}
    for form in forms:
        for bound in form:
            value = bound.value()
            if value is None or value is False or value == "":
                continue
            if hasattr(bound.field.widget, "decompress"):
                parts = bound.field.widget.decompress(value)
                for index, part in enumerate(parts):
                    if part is not None:
                        data[f"{bound.html_name}_{index}"] = str(part)
                continue
            data[bound.html_name] = "on" if value is True else value
    return data


@pytest.mark.django_db
class TestMarkPresenterAccepted:
    def test_takes_the_acceptance_path(self, link, organizer, send):
        invitation = make_invitation(link.presenter, link.session)
        send(invitation)
        mail.outbox.clear()

        assert mark_presenter_accepted(link, actor=organizer) is True

        link.refresh_from_db()
        link.session.refresh_from_db()
        assert link.is_confirmed
        assert link.session.status == SessionStatus.CONFIRMED
        assert ChecklistItem.objects.filter(
            presenter=link.presenter, session=link.session
        ).exists()
        entry = ActivityLog.for_target(link.session).get(
            action="session.presenter_confirmed"
        )
        assert entry.actor == organizer
        assert entry.message == "Ada marked as accepted by an organizer"
        assert entry.data == {"presenter_id": link.presenter_id, "on_behalf": True}
        # Nobody proved the address, so no account; nothing is emailed; and
        # the invitation they never answered is still theirs to use.
        link.presenter.refresh_from_db()
        assert link.presenter.user is None
        assert mail.outbox == []
        invitation.refresh_from_db()
        assert invitation.status == InvitationStatus.SENT

    def test_their_link_still_signs_them_in_afterwards(self, link, organizer):
        invitation = make_invitation(link.presenter, link.session)
        send_invitation(invitation)
        mark_presenter_accepted(link, actor=organizer)
        confirmed_at = link.confirmed_at

        user = accept_invitation(invitation)

        link.refresh_from_db()
        link.presenter.refresh_from_db()
        assert link.presenter.user == user
        assert link.confirmed_at == confirmed_at

    def test_a_later_decline_leaves_them_confirmed(self, link, organizer):
        invitation = make_invitation(link.presenter, link.session)
        send_invitation(invitation)
        mark_presenter_accepted(link, actor=organizer)

        decline_invitation(invitation)

        link.refresh_from_db()
        link.session.refresh_from_db()
        assert invitation.status == InvitationStatus.DECLINED
        assert link.is_confirmed
        assert link.session.status == SessionStatus.CONFIRMED

    def test_uses_the_moment_it_is_given(self, link):
        when = datetime(2026, 11, 1, 9, 30, tzinfo=timezone.utc)
        mark_presenter_accepted(link, when=when)
        link.refresh_from_db()
        assert link.confirmed_at == when

    def test_session_waits_for_the_other_required_presenter(self, conference, link):
        add_presenter(link.session, make_presenter(conference))
        assert mark_presenter_accepted(link) is False
        link.session.refresh_from_db()
        assert link.session.status == SessionStatus.DRAFT

    def test_refuses_someone_already_confirmed(self, link):
        mark_presenter_accepted(link)
        with pytest.raises(AcceptanceError, match="already confirmed"):
            mark_presenter_accepted(link)

    def test_refuses_a_stale_copy_of_a_confirmed_row(self, link):
        stale = SessionPresenter.objects.get(pk=link.pk)
        mark_presenter_accepted(link)
        with pytest.raises(AcceptanceError, match="already confirmed"):
            mark_presenter_accepted(stale)
        assert (
            ActivityLog.for_target(link.session)
            .filter(action="session.presenter_confirmed")
            .count()
            == 1
        )

    def test_locks_the_presenter_row_then_the_session(self, link):
        with CaptureQueriesContext(connection) as queries:
            mark_presenter_accepted(link)
        locked = [q["sql"] for q in queries if "FOR UPDATE" in q["sql"]]
        assert len(locked) == 2
        assert '"speakers_sessionpresenter"' in locked[0]
        assert '"speakers_session"' in locked[1]

    def test_takes_no_lock_on_a_session_it_refuses(self, link):
        link.session.status = SessionStatus.PROPOSED
        link.session.save(update_fields=["status"])
        with CaptureQueriesContext(connection) as queries:
            with pytest.raises(AcceptanceError, match="proposed"):
                mark_presenter_accepted(link)
        assert not [q for q in queries if "FOR UPDATE" in q["sql"]]

    def test_refuses_a_session_cancelled_behind_its_back(self, link, monkeypatch):
        """The status read under the lock is the one that decides."""
        seen = iter([SessionStatus.DRAFT, SessionStatus.CANCELLED])
        monkeypatch.setattr(
            "speakers.services._refuse_off_schedule",
            lambda link, status: _refuse_off_schedule(link, next(seen)),
        )
        with pytest.raises(AcceptanceError, match="cancelled"):
            mark_presenter_accepted(link)
        link.refresh_from_db()
        assert not link.is_confirmed

    def test_refuses_a_cancelled_session(self, link):
        link.session.status = SessionStatus.CANCELLED
        link.session.save(update_fields=["status"])
        with pytest.raises(AcceptanceError, match="cancelled"):
            mark_presenter_accepted(link)
        link.refresh_from_db()
        assert not link.is_confirmed


@pytest.mark.django_db
class TestSessionMarkAcceptedView:
    def test_button_confirms_the_presenter_and_the_session(
        self, client, organizer, link
    ):
        client.force_login(organizer)
        page = client.get(link.session.get_absolute_url()).content.decode()
        assert _accept_url(link) in page

        response = client.post(_accept_url(link))

        assertRedirects(response, link.session.get_absolute_url())
        assert _messages(response) == [
            "Ada is marked as accepted. The session is now confirmed."
        ]
        link.refresh_from_db()
        assert link.is_confirmed
        page = client.get(link.session.get_absolute_url()).content.decode()
        assert _accept_url(link) not in page
        assert "Confirmed, with no portal account yet" in page
        # With no account yet, an invitation is still how they get in.
        assert "Send invitation" in page

    def test_says_when_the_session_still_waits(
        self, client, organizer, conference, link
    ):
        add_presenter(link.session, make_presenter(conference))
        client.force_login(organizer)
        response = client.post(_accept_url(link))
        assert _messages(response) == [
            "Ada is marked as accepted. "
            "The session is still waiting on something else."
        ]

    def test_optional_presenter_on_a_confirmed_session(
        self, client, organizer, conference, link
    ):
        mark_presenter_accepted(link)
        grace = make_presenter(conference, display_name="Grace")
        late = add_presenter(link.session, grace, is_required=False)
        client.force_login(organizer)
        response = client.post(_accept_url(late))
        assert _messages(response) == ["Grace is marked as accepted."]
        late.refresh_from_db()
        assert late.is_confirmed

    def test_already_confirmed_is_an_error_message(self, client, organizer, link):
        mark_presenter_accepted(link)
        client.force_login(organizer)
        response = client.post(_accept_url(link))
        assertRedirects(response, link.session.get_absolute_url())
        assert _messages(response) == ["Ada is already confirmed on this session."]

    def test_cancelled_session_offers_no_button(self, client, organizer, link):
        link.session.status = SessionStatus.CANCELLED
        link.session.save(update_fields=["status"])
        client.force_login(organizer)
        page = client.get(link.session.get_absolute_url()).content.decode()
        assert _accept_url(link) not in page

    def test_liaison_cannot(self, client, conference, link):
        liaison = User.objects.create_user(username="liaison")
        VolunteerProfile.objects.create(
            user=liaison,
            conference=conference,
            application_status=ApplicationStatus.APPROVED,
        )
        client.force_login(liaison)
        assert client.post(_accept_url(link)).status_code == 403
        link.refresh_from_db()
        assert not link.is_confirmed


@pytest.mark.django_db
class TestAdminMarksAccepted:
    def _change_url(self, link):
        return reverse("admin:speakers_sessionpresenter_change", args=[link.pk])

    def test_filling_in_confirmed_at_is_an_acceptance(self, client, admin_user, link):
        client.force_login(admin_user)
        page = client.get(self._change_url(link))
        assert "Fill it in on a row that has none" in page.content.decode()
        data = _form_data(page)
        data.update(confirmed_at_0="2026-11-01", confirmed_at_1="09:30:00")

        response = client.post(self._change_url(link), data)

        assert response.status_code == 302, response.context["adminform"].errors
        link.refresh_from_db()
        link.session.refresh_from_db()
        assert link.confirmed_at.date().isoformat() == "2026-11-01"
        assert link.session.status == SessionStatus.CONFIRMED
        entry = ActivityLog.for_target(link.session).get(
            action="session.presenter_confirmed"
        )
        assert entry.actor == admin_user

    def test_any_other_edit_is_a_plain_save(self, client, admin_user, link):
        client.force_login(admin_user)
        data = _form_data(client.get(self._change_url(link)))
        data["order"] = 3
        assert client.post(self._change_url(link), data).status_code == 302
        link.refresh_from_db()
        assert link.order == 3
        assert not link.is_confirmed
        assert not ActivityLog.for_target(link.session).exists()

    def test_a_refusal_is_a_message_and_the_row_stays_unconfirmed(
        self, client, admin_user, link
    ):
        link.session.status = SessionStatus.CANCELLED
        link.session.save(update_fields=["status"])
        client.force_login(admin_user)
        data = _form_data(client.get(self._change_url(link)))
        data.update(confirmed_at_0="2026-11-01", confirmed_at_1="09:30:00")
        response = client.post(self._change_url(link), data)
        assert "A session that is cancelled has nobody to confirm." in _messages(
            response
        )
        link.refresh_from_db()
        assert not link.is_confirmed

    def test_action_marks_the_unconfirmed_rows(
        self, client, admin_user, conference, link
    ):
        done = add_presenter(
            make_session(conference), make_presenter(conference), confirmed=True
        )
        stamp = done.confirmed_at
        client.force_login(admin_user)
        url = reverse("admin:speakers_sessionpresenter_changelist")
        post = {"action": "mark_accepted", "_selected_action": [link.pk, done.pk]}

        response = client.post(url, post)

        assert _messages(response)[-1] == "1 presenter(s) marked as accepted."
        link.refresh_from_db()
        done.refresh_from_db()
        assert link.is_confirmed
        assert done.confirmed_at == stamp
        again = client.post(url, post)
        assert _messages(again)[-1] == "0 presenter(s) marked as accepted."

    def test_action_confirms_a_session_once_for_two_of_its_rows(
        self, client, admin_user, conference, link
    ):
        extra = add_presenter(
            link.session, make_presenter(conference), is_required=False
        )
        client.force_login(admin_user)
        client.post(
            reverse("admin:speakers_sessionpresenter_changelist"),
            {"action": "mark_accepted", "_selected_action": [link.pk, extra.pk]},
        )
        link.refresh_from_db()
        extra.refresh_from_db()
        assert link.is_confirmed and extra.is_confirmed
        log = ActivityLog.for_target(link.session)
        assert log.filter(action="session.confirmed").count() == 1
        assert log.filter(action="session.presenter_confirmed").count() == 2

    def test_action_needs_the_change_permission(self, client, link):
        viewer = User.objects.create_user(username="viewer", is_staff=True)
        viewer.user_permissions.add(
            Permission.objects.get(codename="view_sessionpresenter")
        )
        client.force_login(viewer)
        url = reverse("admin:speakers_sessionpresenter_changelist")
        assert "mark_accepted" not in client.get(url).content.decode()
        client.post(url, {"action": "mark_accepted", "_selected_action": [link.pk]})
        link.refresh_from_db()
        assert not link.is_confirmed

    def test_session_inline_takes_the_same_path(
        self, client, admin_user, conference, link
    ):
        gone = add_presenter(link.session, make_presenter(conference))
        make_slot(link.session)
        url = reverse("admin:speakers_session_change", args=[link.session.pk])
        client.force_login(admin_user)
        data = _form_data(client.get(url))
        rows = {data[f"session_presenters-{index}-id"]: index for index in range(2)}
        mine, theirs = rows[link.pk], rows[gone.pk]
        data[f"session_presenters-{mine}-confirmed_at_0"] = "2026-11-01"
        data[f"session_presenters-{mine}-confirmed_at_1"] = "09:30:00"
        data[f"session_presenters-{theirs}-DELETE"] = "on"

        response = client.post(url, data)

        assert response.status_code == 302, (
            response.context["adminform"].errors,
            [i.formset.errors for i in response.context["inline_admin_formsets"]],
        )
        link.refresh_from_db()
        link.session.refresh_from_db()
        assert link.is_confirmed
        assert link.session.status == SessionStatus.CONFIRMED
        assert not link.session.session_presenters.filter(pk=gone.pk).exists()
        assert ChecklistItem.objects.filter(
            presenter=link.presenter, session=link.session
        ).exists()
