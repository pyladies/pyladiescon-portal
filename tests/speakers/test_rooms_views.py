"""The Rooms settings page: organizers add and retire rooms without the admin."""

from datetime import datetime, timezone

import pytest
from django.contrib.auth.models import User
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from pytest_django.asserts import assertRedirects

from portal.models import Conference
from speakers.constants import RoomKind, SessionStatus
from speakers.models import ActivityLog, Room

from .factories import (
    make_published_slot,
    make_room,
    make_session,
    make_settings,
    make_slot,
)

PAGE = reverse("speakers:room_list")
ADD = reverse("speakers:room_create")


@pytest.fixture
def enabled(conference):
    return make_settings(conference)


@pytest.fixture
def other_edition(db):
    return Conference.objects.create(year=2024, name="Old", slug="2024")


@pytest.fixture
def organizer(db):
    """Staff, deliberately not a superuser and with no model permissions."""
    return User.objects.create_user(
        username="org", email="org@example.com", is_staff=True
    )


def edit_url(room):
    return reverse("speakers:room_edit", args=[room.pk])


@pytest.mark.django_db
class TestAccess:
    def test_organizer_only(self, client, portal_user, organizer, enabled, conference):
        room = make_room(conference)
        for url in (PAGE, ADD, edit_url(room)):
            client.force_login(portal_user)
            assert client.get(url).status_code == 403
            client.force_login(organizer)
            assert client.get(url).status_code == 200

    def test_staff_without_admin_permission_can_add(
        self, client, organizer, enabled, conference
    ):
        assert not organizer.has_perm("speakers.add_room")
        client.force_login(organizer)
        response = client.post(
            ADD, {"name": "sprint-django", "kind": "TEXT", "is_active": "on"}
        )
        assertRedirects(response, PAGE)
        room = Room.objects.get(conference=conference, name="sprint-django")
        assert room.is_active  # a room the schedule can use, not a retired one

    def test_rail_and_editor_link_here(self, client, organizer, enabled):
        client.force_login(organizer)
        content = client.get(reverse("speakers:schedule_editor")).content.decode()
        assert f'href="{PAGE}"' in content  # the rail
        assert content.count(ADD) == 2  # the toolbar and the no-rooms note
        assert "added in the admin" not in content

    def test_another_editions_room_is_not_found(
        self, client, organizer, enabled, other_edition
    ):
        other = make_room(other_edition)
        client.force_login(organizer)
        assert client.get(edit_url(other)).status_code == 404


@pytest.mark.django_db
class TestListing:
    def test_shows_rooms_with_what_is_placed(
        self, client, organizer, enabled, conference
    ):
        stage = make_room(
            conference,
            name="main-stage",
            url="https://discord.com/channels/1/2",
            discord_id="123456",
        )
        make_room(conference, name="old-room", is_active=False)
        make_slot(make_session(conference, status=SessionStatus.CONFIRMED), room=stage)
        cancelled = make_session(conference, status=SessionStatus.CANCELLED)
        make_slot(
            cancelled,
            room=stage,
            start_utc=datetime(2026, 12, 6, 14, 0, tzinfo=timezone.utc),
        )
        make_published_slot(cancelled)
        client.force_login(organizer)
        response = client.get(PAGE)
        content = response.content.decode()
        assert "main-stage" in content and "123456" in content
        assert "https://discord.com/channels/1/2" in content
        assert "retired" in content
        counts = {
            room.name: (room.placed, room.confirmed)
            for room in response.context["rooms"]
        }
        # A cancelled session keeps both its slots as a record; it counts
        # in neither column.
        assert counts == {"main-stage": (1, 0), "old-room": (0, 0)}

    def test_counts_what_speakers_were_told_apart_from_the_grid(
        self, client, organizer, enabled, conference
    ):
        """A session published in one room and since moved on the grid:
        the old room is empty on the grid and still in speakers' schedule."""
        stage, other = make_room(conference, name="stage"), make_room(
            conference, name="other"
        )
        moved = make_session(conference, status=SessionStatus.CONFIRMED)
        slot = make_slot(moved, room=stage)
        make_published_slot(moved)
        slot.room = other
        slot.save()
        # Two more in "other", so a join that multiplied rows would show.
        for hour in (16, 18):
            session = make_session(conference, status=SessionStatus.CONFIRMED)
            make_slot(
                session,
                room=other,
                start_utc=datetime(2026, 12, 5, hour, 0, tzinfo=timezone.utc),
            )
            make_published_slot(session)
        client.force_login(organizer)
        rooms = client.get(PAGE).context["rooms"]
        assert {r.name: (r.placed, r.confirmed) for r in rooms} == {
            "stage": (0, 1),
            "other": (3, 2),
        }

    def test_listed_by_name(self, client, organizer, enabled, conference):
        for name in ("zeta", "alpha", "mid"):
            make_room(conference, name=name)
        client.force_login(organizer)
        rooms = client.get(PAGE).context["rooms"]
        assert [room.name for room in rooms] == ["alpha", "mid", "zeta"]

    def test_empty(self, client, organizer, enabled):
        client.force_login(organizer)
        assert "No rooms yet" in client.get(PAGE).content.decode()

    def test_query_count_does_not_grow_with_rooms(
        self, client, organizer, enabled, conference
    ):
        client.force_login(organizer)
        make_room(conference)
        with CaptureQueriesContext(connection) as few:
            client.get(PAGE)
        for _ in range(5):
            room = make_room(conference)
            make_slot(
                make_session(conference, status=SessionStatus.CONFIRMED), room=room
            )
        with CaptureQueriesContext(connection) as many:
            client.get(PAGE)
        assert len(many) == len(few)


@pytest.mark.django_db
class TestForms:
    def test_add_a_room(self, client, organizer, enabled, conference):
        client.force_login(organizer)
        response = client.post(
            ADD,
            {
                "name": "  sprint-cpython ",
                "kind": "FORUM",
                "url": "https://discord.com/channels/1/3",
                "discord_id": "987654321",
                "is_active": "on",
            },
            follow=True,
        )
        assertRedirects(response, PAGE)
        assert "Saved sprint-cpython." in response.content.decode()
        room = Room.objects.get(conference=conference, name="sprint-cpython")
        assert room.kind == RoomKind.FORUM
        assert room.discord_id == "987654321" and room.is_active
        entry = ActivityLog.objects.get(action="room.created")
        assert entry.actor == organizer and entry.target == room

    def test_save_and_add_another(self, client, organizer, enabled, conference):
        client.force_login(organizer)
        response = client.post(
            ADD,
            {"name": "sprint-a", "kind": "TEXT", "is_active": "on", "add_another": "1"},
        )
        assertRedirects(response, ADD)
        assert Room.objects.get(conference=conference, name="sprint-a").is_active

    def test_duplicate_name_is_refused_whatever_the_case(
        self, client, organizer, enabled, conference
    ):
        make_room(conference, name="Main Stage")
        client.force_login(organizer)
        response = client.post(ADD, {"name": "main stage", "kind": "STAGE"})
        assert response.status_code == 200
        assert "A room with this name already exists." in response.content.decode()
        assert Room.objects.filter(conference=conference).count() == 1

    def test_a_case_variant_pair_can_still_be_edited(
        self, client, organizer, enabled, conference
    ):
        """The admin allows "Sprint" beside "sprint"; neither is stuck."""
        room = make_room(conference, name="Sprint")
        make_room(conference, name="sprint")
        client.force_login(organizer)
        response = client.post(
            edit_url(room), {"name": "Sprint", "kind": "TEXT", "is_active": "on"}
        )
        assertRedirects(response, PAGE)
        room.refresh_from_db()
        assert room.kind == RoomKind.TEXT and room.is_active
        # Renaming onto the other one is still a clash.
        response = client.post(
            edit_url(room), {"name": "SPRINT", "kind": "TEXT", "is_active": "on"}
        )
        assert response.status_code == 200
        assert "A room with this name already exists." in response.content.decode()
        room.refresh_from_db()
        assert room.name == "Sprint"

    def test_same_name_in_another_edition_is_fine(
        self, client, organizer, enabled, conference, other_edition
    ):
        make_room(other_edition, name="main-stage")
        client.force_login(organizer)
        response = client.post(
            ADD, {"name": "main-stage", "kind": "STAGE", "is_active": "on"}
        )
        assertRedirects(response, PAGE)
        assert Room.objects.get(conference=conference, name="main-stage").is_active

    def test_link_without_a_scheme_is_https(
        self, client, organizer, enabled, conference
    ):
        client.force_login(organizer)
        client.post(
            ADD,
            {
                "name": "sprint-c",
                "kind": "TEXT",
                "url": "discord.com/channels/1/2",
                "is_active": "on",
            },
        )
        room = Room.objects.get(conference=conference, name="sprint-c")
        assert room.url == "https://discord.com/channels/1/2"

    def test_saving_without_a_change_logs_nothing(
        self, client, organizer, enabled, conference
    ):
        room = make_room(conference, name="sprint-a")
        client.force_login(organizer)
        response = client.post(
            edit_url(room), {"name": "sprint-a", "kind": "STAGE", "is_active": "on"}
        )
        assertRedirects(response, PAGE)
        assert not ActivityLog.objects.filter(action="room.updated").exists()

    def test_discord_id_must_be_numeric(self, client, organizer, enabled, conference):
        client.force_login(organizer)
        response = client.post(
            ADD, {"name": "sprint-b", "kind": "TEXT", "discord_id": "#sprint-b"}
        )
        assert response.status_code == 200
        assert not Room.objects.filter(conference=conference).exists()

    def test_edit_and_retire(self, client, organizer, enabled, conference):
        room = make_room(conference, name="sprint-a")
        client.force_login(organizer)
        # Saving under its own name is not a clash with itself.
        response = client.post(
            edit_url(room), {"name": "sprint-a", "kind": "VOICE"}, follow=True
        )
        assertRedirects(response, PAGE)
        room.refresh_from_db()
        assert room.kind == RoomKind.VOICE and not room.is_active
        entry = ActivityLog.objects.get(action="room.updated")
        assert set(entry.data["changed"]) == {"kind", "is_active"}
        content = response.content.decode()
        assert "retired" in content and "still in use" not in content

    def test_a_cancelled_session_does_not_keep_a_room_in_use(
        self, client, organizer, enabled, conference
    ):
        room = make_room(conference, name="stage")
        cancelled = make_session(conference, status=SessionStatus.CANCELLED)
        make_slot(cancelled, room=room)
        make_published_slot(cancelled)
        client.force_login(organizer)
        response = client.post(
            edit_url(room), {"name": "stage", "kind": "STAGE"}, follow=True
        )
        content = response.content.decode()
        assert "Saved stage." in content and "still in use" not in content

    def test_retiring_a_room_still_in_use_says_so(
        self, client, organizer, enabled, conference
    ):
        room = make_room(conference, name="stage")
        session = make_session(conference, status=SessionStatus.CONFIRMED)
        make_slot(session, room=room)
        make_published_slot(session)
        client.force_login(organizer)
        response = client.post(
            edit_url(room), {"name": "stage", "kind": "STAGE"}, follow=True
        )
        room.refresh_from_db()
        assert not room.is_active  # warned, not refused
        content = response.content.decode()
        assert "stage is retired but still in use" in content
        assert "1 session(s) on the grid and 1 in the schedule speakers have" in content
