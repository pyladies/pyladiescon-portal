"""The calendar feeds (task 4.4, design §11.3), reading published slots."""

from datetime import datetime, timedelta, timezone

import pytest
from django.contrib.auth.models import User
from django.core.exceptions import ValidationError
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from portal.models import Conference
from speakers.constants import PremiereLocation, ProgramVisibility
from speakers.feeds import (
    escape_text,
    fold,
    presenter_feed_token,
    subscribe_links,
)
from speakers.schedule import publish_schedule

from .factories import (
    add_presenter,
    make_presenter,
    make_published_slot,
    make_room,
    make_session,
    make_settings,
    make_slot,
)

FEED = reverse("speakers:schedule_feed")
T0 = datetime(2026, 12, 5, 14, 0, tzinfo=timezone.utc)


@pytest.fixture
def enabled(conference):
    # The public feeds read the public program (design §11.5), which is
    # empty until the master switch is on; test_public_program covers it.
    return make_settings(conference, program_visibility=ProgramVisibility.PUBLISHED)


@pytest.fixture
def organizer(db):
    return User.objects.create_user(
        username="organizer", email="org@example.com", is_staff=True
    )


def public_session(
    conference, title="Public panel", presenter=None, room=None, start=T0
):
    session = make_session(conference, title=title, kind="PANEL")
    add_presenter(session, presenter or make_presenter(conference), confirmed=True)
    session.confirm()
    make_slot(session, room=room, start_utc=start)
    make_published_slot(session)
    session.schedule()
    session.publish()
    return session


class TestWriter:
    def test_escaping(self):
        assert escape_text("a,b;c\nd\\e") == ("a\\,b" + "\\" + ";c\\nd\\\\e")

    def test_folding(self):
        lines = fold("S" * 80)
        assert lines[0] == "S" * 75
        assert lines[1] == " " + "S" * 5
        assert fold("short") == ["short"]

    def test_a_bare_carriage_return_cannot_start_a_line(self):
        """Review of #463: a lone CR reads as a line break to some apps,
        so "Evil\\rBEGIN:VEVENT" could smuggle in an event."""
        escaped = escape_text("Evil\rBEGIN:VEVENT\r\nSUMMARY:Injected")
        assert "\r" not in escaped
        assert escaped == "Evil\\nBEGIN:VEVENT\\nSUMMARY:Injected"

    def test_continuation_lines_stay_within_75_octets(self):
        """Review of #463: the leading space counts, so a continuation
        carries 74 octets of content."""
        lines = fold("S" * 200)
        assert [len(line.encode("utf-8")) for line in lines] == [75, 75, 52]
        assert "".join(line.removeprefix(" ") for line in lines) == "S" * 200

    def test_subscribe_links_cover_every_app(self):
        links = subscribe_links(
            "https://portal.example/speakers/feeds/t0k/calendar.ics",
            "PyLadiesCon: your sessions",
        )
        assert links["webcal"].startswith("webcal://portal.example/")
        assert links["google"].startswith(
            "https://calendar.google.com/calendar/r?cid=webcal%3A%2F%2F"
        )
        assert "addfromweb?url=https%3A%2F%2F" in links["outlook"]
        assert "name=PyLadiesCon%3A%20your%20sessions" in links["outlook"]
        assert links["office"].startswith("https://outlook.office.com/")
        assert links["url"].startswith("https://")

    def test_folding_never_splits_a_utf8_sequence(self):
        """38 two-byte characters put the 75-octet cut mid-sequence; the
        fold backs off to the character boundary."""
        lines = fold("é" * 38)
        assert lines[0] == "é" * 37
        assert lines[1] == " é"
        assert all(line.encode("utf-8") for line in lines)


@pytest.mark.django_db
class TestPublicFeed:
    def test_structure_and_visibility(self, client, enabled, conference):
        room = make_room(conference, name="main-stage")
        public_session(conference, title="Shown, loudly", room=room)
        hidden = make_session(conference, title="Hidden draft", kind="PANEL")
        add_presenter(hidden, make_presenter(conference), confirmed=True)
        hidden.confirm()
        make_slot(hidden, start_utc=T0 + timedelta(hours=2))
        make_published_slot(hidden)
        response = client.get(FEED)
        assert response["Content-Type"].startswith("text/calendar")
        assert response["Cache-Control"] == "max-age=300"
        text = response.content.decode()
        assert "BEGIN:VCALENDAR\r\n" in text
        assert "SUMMARY:Shown\\, loudly" in text
        assert "DTSTART:20261205T140000Z" in text
        assert "LOCATION:main-stage" in text
        assert "SEQUENCE:0" in text
        assert "Hidden draft" not in text
        assert "UID:session-" in text and "@2025.pyladiescon-portal" in text

    def test_filters(self, client, enabled, conference):
        room = make_room(conference)
        panel = public_session(conference, title="Filtered panel", room=room)
        public_session(conference, title="Other panel", room=make_room(conference))
        assert (
            "Other panel"
            not in client.get(FEED, {"sessions": panel.slug}).content.decode()
        )
        assert "Filtered panel" in client.get(FEED, {"kind": "PANEL"}).content.decode()
        text = client.get(FEED, {"room": room.pk}).content.decode()
        assert "Filtered panel" in text and "Other panel" not in text

    def test_a_mangled_room_answers_400(self, client, enabled, conference):
        """Review of #463: this used to be a public 500."""
        public_session(conference)
        assert client.get(FEED, {"room": "abc"}).status_code == 400

    def test_sequence_bumps_when_a_publish_moves(
        self, client, enabled, conference, organizer
    ):
        session = public_session(conference)
        session.slot.start_utc = T0 + timedelta(hours=1)
        session.slot.end_utc = None
        session.slot.save()
        publish_schedule(conference, organizer, notify=False)
        text = client.get(FEED).content.decode()
        assert "SEQUENCE:1" in text
        assert "DTSTART:20261205T150000Z" in text

    def test_cancelled_keeps_its_uid_and_says_so(self, client, enabled, conference):
        session = public_session(conference, title="Called off")
        session.cancel()
        text = client.get(FEED).content.decode()
        assert "Called off" not in text  # no longer public
        # Their own calendar still hears of it through the personal feed.
        presenter = session.session_presenters.get().presenter
        token = presenter_feed_token(presenter)
        personal = client.get(
            reverse("speakers:presenter_feed", args=[token])
        ).content.decode()
        assert "Called off" in personal
        assert "STATUS:CANCELLED" in personal

    def test_youtube_premiere_is_the_location(self, client, enabled, conference):
        session = make_session(conference, title="PyJam set", kind="PYJAM")
        add_presenter(session, make_presenter(conference), confirmed=True)
        session.confirm()
        session.youtube_url = "https://youtube.com/watch?v=x"
        session.premiere_location = PremiereLocation.YOUTUBE
        session.save()
        make_slot(session, start_utc=T0)
        make_published_slot(session)
        session.schedule()
        session.publish()
        text = client.get(FEED).content.decode()
        assert "LOCATION:https://youtube.com/watch?v=x" in text

    def test_module_off_is_404(self, client):
        assert client.get(FEED).status_code == 404


def unfolded(response):
    """A feed's text with its folded lines joined back together."""
    return response.content.decode().replace("\r\n ", "")


@pytest.mark.django_db
class TestDescription:
    def test_a_session_says_whose_event_it_is_and_what_it_is_about(
        self, client, enabled, conference
    ):
        room = make_room(
            conference, name="Workshop 1", url="https://discord.example/channels/1/2"
        )
        ada = make_presenter(conference, display_name="Ada Lovelace")
        session = public_session(
            conference, title="Typed Python", presenter=ada, room=room
        )
        add_presenter(
            session, make_presenter(conference, display_name="Not yet"), role="PANELIST"
        )
        session.summary_md = "Learn types, step by step.\r\n\r\nBring a laptop."
        session.youtube_url = "https://youtube.com/watch?v=x"
        session.save()
        enabled.session_page_url = "https://2026.example.org/session/{slug}/"
        enabled.save()
        text = unfolded(client.get(FEED))
        assert (
            f"DESCRIPTION:{conference.name}: Panel\\n"
            "Presented by: Ada Lovelace\\n"
            "Room: Workshop 1 (https://discord.example/channels/1/2)\\n"
            "YouTube: https://youtube.com/watch?v=x\\n"
            f"Details: https://2026.example.org/session/{session.slug}/\\n"
            "\\n"
            "Learn types\\, step by step.\\n\\nBring a laptop.\r\n"
        ) in text
        # The edition is named in the description only.
        assert "SUMMARY:Typed Python\r\n" in text
        assert "Not yet" not in text

    def test_a_program_item_carries_the_edition_alone(
        self, client, enabled, conference
    ):
        """A break has no presenters, no summary and maybe no room."""
        pause = make_session(conference, title="Break", kind="BREAK")
        make_slot(pause, start_utc=T0)
        make_published_slot(pause)
        text = unfolded(client.get(FEED))
        assert f"DESCRIPTION:{conference.name}\r\n" in text

    def test_the_session_page_is_linked_once_the_edition_says_where(
        self, client, enabled, conference
    ):
        session = public_session(conference, title="Typed Python")
        assert "Details:" not in unfolded(client.get(FEED))
        enabled.session_page_url = "https://2026.example.org/session/{slug}/"
        enabled.full_clean()
        enabled.save()
        assert (
            f"\\nDetails: https://2026.example.org/session/{session.slug}/\r\n"
            in unfolded(client.get(FEED))
        )

    def test_a_session_the_website_has_no_page_for_is_not_linked(
        self, client, enabled, conference
    ):
        """A presenter's own feed carries sessions that are not public yet
        and cancelled ones; the website builds no page for either."""
        enabled.session_page_url = "https://2026.example.org/session/{slug}/"
        enabled.save()
        ada = make_presenter(conference, display_name="Ada Lovelace")
        hidden = make_session(conference, title="Not public yet", kind="PANEL")
        add_presenter(hidden, ada, confirmed=True)
        hidden.confirm()
        make_slot(hidden, start_utc=T0)
        make_published_slot(hidden)
        called_off = public_session(
            conference,
            title="Called off",
            presenter=ada,
            start=T0 + timedelta(hours=2),
        )
        called_off.cancel()
        shown = public_session(
            conference, title="Shown", presenter=ada, start=T0 + timedelta(hours=4)
        )
        text = unfolded(
            client.get(
                reverse("speakers:presenter_feed", args=[presenter_feed_token(ada)])
            )
        )
        assert "Not public yet" in text and "Called off" in text
        assert text.count("Details:") == 1
        assert f"Details: https://2026.example.org/session/{shown.slug}/" in text

    def test_a_cancelled_program_item_is_not_linked(self, client, enabled, conference):
        """A program item is public without an organizer's tick, so only
        its being cancelled keeps the link off."""
        enabled.session_page_url = "https://2026.example.org/session/{slug}/"
        enabled.save()
        ada = make_presenter(conference, display_name="Ada Lovelace")
        opening = make_session(conference, title="Opening", kind="OPENING")
        add_presenter(opening, ada, confirmed=True, role="HOST")
        make_slot(opening, start_utc=T0)
        make_published_slot(opening)
        url = reverse("speakers:presenter_feed", args=[presenter_feed_token(ada)])
        assert "Details:" in unfolded(client.get(url))
        opening.cancel()
        text = unfolded(client.get(url))
        assert "STATUS:CANCELLED" in text
        assert "Details:" not in text

    def test_nothing_is_linked_while_the_program_is_internal(
        self, client, enabled, conference
    ):
        ada = make_presenter(conference, display_name="Ada Lovelace")
        public_session(conference, title="Ready early", presenter=ada)
        enabled.session_page_url = "https://2026.example.org/session/{slug}/"
        enabled.program_visibility = ProgramVisibility.INTERNAL
        enabled.save()
        text = unfolded(
            client.get(
                reverse("speakers:presenter_feed", args=[presenter_feed_token(ada)])
            )
        )
        assert "Ready early" in text
        assert "Details:" not in text

    @pytest.mark.parametrize(
        "value",
        [
            "https://2026.example.org/session/",
            "2026.example.org/session/{slug}/",
            "https://exa mple.org/{slug}/",
            "https://2026.example.org/{slug}/{id}/",
            "https://2026.example.org/session/{slug}}/",
        ],
    )
    def test_the_session_page_address_needs_a_scheme_and_the_slug(self, enabled, value):
        enabled.session_page_url = value
        with pytest.raises(ValidationError):
            enabled.full_clean()

    def test_a_room_without_a_link_is_named(self, client, enabled, conference):
        public_session(conference, room=make_room(conference, name="Main Stage"))
        assert "\\nRoom: Main Stage\r\n" in unfolded(client.get(FEED))

    def test_presenters_cost_no_query_per_session(self, client, enabled, conference):
        enabled.session_page_url = "https://2026.example.org/session/{slug}/"
        enabled.save()
        public_session(conference, room=make_room(conference))
        with CaptureQueriesContext(connection) as one:
            client.get(FEED)
        for _ in range(3):
            public_session(conference, room=make_room(conference))
        with CaptureQueriesContext(connection) as four:
            client.get(FEED)
        assert len(four) == len(one)

    def test_the_personal_feed_describes_events_too(self, client, enabled, conference):
        ada = make_presenter(conference, display_name="Ada Lovelace")
        public_session(conference, presenter=ada)
        response = client.get(
            reverse("speakers:presenter_feed", args=[presenter_feed_token(ada)])
        )
        assert "Presented by: Ada Lovelace" in unfolded(response)

    def test_the_personal_feed_costs_no_query_per_session(
        self, client, enabled, conference
    ):
        enabled.session_page_url = "https://2026.example.org/session/{slug}/"
        enabled.save()
        ada = make_presenter(conference, display_name="Ada Lovelace")
        url = reverse("speakers:presenter_feed", args=[presenter_feed_token(ada)])
        public_session(conference, presenter=ada, room=make_room(conference))
        with CaptureQueriesContext(connection) as one:
            client.get(url)
        for hour in range(2, 8, 2):
            session = public_session(
                conference,
                presenter=ada,
                room=make_room(conference),
                start=T0 + timedelta(hours=hour),
            )
            add_presenter(session, make_presenter(conference), confirmed=True)
        with CaptureQueriesContext(connection) as four:
            response = client.get(url)
        assert unfolded(response).count("BEGIN:VEVENT") == 4
        assert len(four) == len(one)


@pytest.mark.django_db
class TestSessionFeed:
    def test_public_session_serves_inline(self, client, enabled, conference):
        """A per-session feed is a subscription target, never a download:
        a saved copy is stale the moment a publish moves anything."""
        session = public_session(conference)
        response = client.get(reverse("speakers:session_feed", args=[session.slug]))
        assert response.status_code == 200
        assert "Content-Disposition" not in response
        assert response["Cache-Control"] == "max-age=300"

    def test_unpublished_is_404(self, client, enabled, conference):
        session = make_session(conference, kind="PANEL")
        make_slot(session, start_utc=T0)
        make_published_slot(session)
        response = client.get(reverse("speakers:session_feed", args=[session.slug]))
        assert response.status_code == 404


@pytest.mark.django_db
class TestPersonalFeed:
    def test_own_unpublished_included_others_excluded(
        self, client, enabled, conference
    ):
        user = User.objects.create_user(username="ada", email="a@example.com")
        ada = make_presenter(conference, user=user, display_name="Ada")
        mine = make_session(conference, title="Mine, early", kind="PANEL")
        add_presenter(mine, ada, confirmed=True)
        mine.confirm()
        make_slot(mine, room=make_room(conference), start_utc=T0)
        make_published_slot(mine)
        mine.schedule()
        public_session(conference, title="Someone publics", room=make_room(conference))
        theirs = make_session(conference, title="Theirs hidden", kind="PANEL")
        make_slot(theirs, start_utc=T0 + timedelta(hours=4))
        make_published_slot(theirs)
        token = presenter_feed_token(ada)
        text = client.get(
            reverse("speakers:presenter_feed", args=[token])
        ).content.decode()
        assert "Mine\\, early" in text
        assert "Theirs hidden" not in text
        assert "Someone publics" not in text

    def test_a_pending_invitation_stays_out_and_the_feed_is_private(
        self, client, enabled, conference
    ):
        """Review of #463: only sessions the presenter accepted reach their
        calendar, the #461 rule for the update email; and a personal feed
        must not sit in a shared cache."""
        user = User.objects.create_user(username="ada", email="a@example.com")
        ada = make_presenter(conference, user=user)
        accepted = public_session(
            conference,
            title="Accepted panel",
            presenter=ada,
            room=make_room(conference),
        )
        pending = public_session(
            conference, title="Pending panel", room=make_room(conference)
        )
        add_presenter(pending, ada, role="PANELIST")
        response = client.get(
            reverse("speakers:presenter_feed", args=[presenter_feed_token(ada)])
        )
        text = response.content.decode()
        assert accepted.title in text
        assert "Pending panel" not in text
        assert response["Cache-Control"] == "private, max-age=300"

    def test_the_sessions_filter_gives_one_session_its_own_feed(
        self, client, enabled, conference
    ):
        user = User.objects.create_user(username="ada", email="a@example.com")
        ada = make_presenter(conference, user=user)
        first = make_session(conference, title="First of mine", kind="PANEL")
        add_presenter(first, ada, confirmed=True)
        make_slot(first, room=make_room(conference), start_utc=T0)
        make_published_slot(first)
        second = make_session(conference, title="Second of mine", kind="PANEL")
        add_presenter(second, ada, confirmed=True)
        make_slot(second, start_utc=T0 + timedelta(hours=3))
        make_published_slot(second)
        token = presenter_feed_token(ada)
        url = reverse("speakers:presenter_feed", args=[token])
        text = client.get(url, {"sessions": first.slug}).content.decode()
        assert "First of mine" in text
        assert "Second of mine" not in text

    def test_bad_or_foreign_tokens_are_404(self, client, enabled, conference):
        other = Conference.objects.create(
            year=2024, name="PyLadiesCon 2024", slug="2024"
        )
        stranger = make_presenter(other)
        assert (
            client.get(reverse("speakers:presenter_feed", args=["garbage"])).status_code
            == 404
        )
        token = presenter_feed_token(stranger)
        assert (
            client.get(reverse("speakers:presenter_feed", args=[token])).status_code
            == 404
        )

    def test_the_schedule_page_links_the_feed(self, client, enabled, conference):
        user = User.objects.create_user(username="ada", email="a@example.com")
        ada = make_presenter(conference, user=user)
        session = make_session(conference, kind="PANEL")
        add_presenter(session, ada, confirmed=True)
        session.confirm()
        make_slot(session, start_utc=T0)
        make_published_slot(session)
        client.force_login(user)
        content = client.get(reverse("speakers:my_schedule")).content.decode()
        assert "webcal://" in content
        assert "%3Fsessions%3D" in content  # the per-session Google link
        assert "Download" not in content
        assert "/speakers/feeds/" in content
        assert "calendar.google.com/calendar/r?cid=webcal%3A" in content
        assert "outlook.live.com/calendar/0/addfromweb" in content
        assert "outlook.office.com/calendar/0/addfromweb" in content
        assert "Add to calendar" in content
        assert "calendar.ics" in content
