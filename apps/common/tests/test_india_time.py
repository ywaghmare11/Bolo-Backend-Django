"""Day boundaries, schedules and API dates follow India time (settings.TIME_ZONE).

India is 5h30 ahead of UTC, so from 00:00 to 05:29 in India the UTC date is still the
previous day -- that window is where these tests pin the clock. A due date picked without
a time reaches the API as midnight India time.
"""
import copy
import json
import re
from datetime import datetime, timedelta
from datetime import timezone as dt_timezone
from pathlib import Path

import httpx
import pytest
from django.conf import settings as django_settings
from django.core import mail
from django.db import connection
from django.utils import timezone
from rest_framework.test import APIClient

from apps.auth.repositories import RefreshTokenRepository
from apps.auth.services import AuthService
from apps.auth.tokens import issue_access_token, issue_refresh_token
from apps.broadcasts.models import BroadcastNotice
from apps.common import ai_provider
from apps.common.datetimes import api_datetime
from apps.common.enums import AcceptanceStatus, TaskStatus
from apps.common.exceptions import AppError
from apps.labels.models import ProjectLabel
from apps.notifications.models import Notification
from apps.notifications.nudge_rules import due_proximity_bucket
from apps.search import ai_classify
from apps.search.repositories import resolve_due_range
from apps.sticky_notes.models import StickyNote
from apps.sticky_notes.tasks import sticky_note_reminder_sweep, sticky_note_retention_sweep
from apps.tasks.factories import TaskFactory
from apps.tasks.services import TaskService
from apps.tasks.tasks import task_due_proximity_sweep
from apps.tenants.factories import TenantFactory, TenantMembershipFactory
from apps.users.factories import UserFactory
from config.celery import app as celery_app

DATE_ONLY = "2026-12-26 00:00"
WITH_TIME = "2026-12-26 17:30"
# Around India midnight, inside the window where UTC is a day behind, and at its end.
BOUNDARY_TIMES = ["00:00", "02:00", "05:29", "05:30"]


def ist(text) -> datetime:
    return datetime.fromisoformat(f"{text}+05:30")


@pytest.fixture
def clock(monkeypatch):
    """clock("2026-12-26 02:00") pins timezone.now() to that India time."""
    def _set(text):
        monkeypatch.setattr(timezone, "now", lambda: ist(text).astimezone(dt_timezone.utc))
    return _set


@pytest.fixture
def tenant():
    return TenantFactory()


@pytest.fixture
def alice(tenant):
    return UserFactory(tenant=tenant, name="Alice Rao")


@pytest.fixture
def bob(tenant):
    return UserFactory(tenant=tenant, name="Bob Iyer")


@pytest.fixture
def client(tenant, alice):
    api = APIClient()
    api.cookies["token"] = issue_access_token(alice.id, tenant.id, "MID")
    return api


def _task(alice, bob, due, **kwargs):
    defaults = {"status": TaskStatus.IN_PROGRESS, "acceptance_status": AcceptanceStatus.ACCEPTED}
    task = TaskFactory(assigner=alice, assignee=bob, due_date=ist(due), **defaults | kwargs)
    task.refresh_from_db()  # as production reads it: a UTC value from the database
    return task


@pytest.mark.django_db
class TestDueDateSweep:
    @pytest.mark.parametrize("due", [DATE_ONLY, WITH_TIME, "2026-12-26 05:29", "2026-12-26 23:59"])
    def test_each_notice_goes_out_on_the_right_india_day(self, clock, alice, bob, due):
        task = _task(alice, bob, due)
        sent = {}
        for day in (24, 25, 26, 27, 28):
            clock(f"2026-12-{day} 07:00")
            mail.outbox.clear()
            task_due_proximity_sweep()
            task.refresh_from_db()
            sent[day] = ({m.subject.split('" ')[1] for m in mail.outbox}, task.status)
        assert sent == {
            24: (set(), TaskStatus.IN_PROGRESS),
            25: ({"is due tomorrow"}, TaskStatus.IN_PROGRESS),
            26: ({"is due today"}, TaskStatus.IN_PROGRESS),
            27: ({"is overdue"}, TaskStatus.OVERDUE),
            28: (set(), TaskStatus.OVERDUE),
        }

    @pytest.mark.parametrize("due", [DATE_ONLY, WITH_TIME])
    def test_becomes_overdue_at_midnight_and_not_before(self, clock, alice, bob, due):
        task = _task(alice, bob, due)
        clock("2026-12-26 23:59")
        task_due_proximity_sweep()
        task.refresh_from_db()
        assert task.status == TaskStatus.IN_PROGRESS

        clock("2026-12-27 00:00")
        task_due_proximity_sweep()
        task.refresh_from_db()
        assert task.status == TaskStatus.OVERDUE

    @pytest.mark.parametrize("at", BOUNDARY_TIMES)
    def test_due_today_and_tomorrow_at_the_day_boundary(self, clock, alice, bob, at):
        today = _task(alice, bob, DATE_ONLY)
        tomorrow = _task(alice, bob, "2026-12-27 00:00")
        yesterday = _task(alice, bob, "2026-12-25 23:59")
        clock(f"2026-12-26 {at}")
        task_due_proximity_sweep()
        types = dict(Notification.objects.filter(recipient=bob).values_list("entity_id", "type"))
        assert types == {
            str(today.id): "TASK_DUE_TODAY",
            str(tomorrow.id): "TASK_DUE_TOMORROW",
            str(yesterday.id): "TASK_OVERDUE",
        }

    @pytest.mark.parametrize(("new_due", "expected"), [
        ("2026-12-25 23:59", TaskStatus.OVERDUE),
        (DATE_ONLY, TaskStatus.IN_PROGRESS),
        (WITH_TIME, TaskStatus.IN_PROGRESS),
    ])
    @pytest.mark.parametrize("at", BOUNDARY_TIMES)
    def test_moving_the_due_date_to_today_clears_overdue(self, clock, tenant, alice, bob, at, new_due, expected):
        task = _task(alice, bob, "2026-12-20 12:00", status=TaskStatus.OVERDUE)
        clock(f"2026-12-26 {at}")
        # The same moment expressed in UTC, to prove the comparison does not depend on it.
        in_utc = ist(new_due).astimezone(dt_timezone.utc)
        TaskService.update_task(alice, tenant.id, task.id, {"due_date": in_utc})
        task.refresh_from_db()
        assert task.status == expected


@pytest.mark.django_db
class TestNudgeDueToday:
    @pytest.mark.parametrize("due", [DATE_ONLY, WITH_TIME])
    def test_only_on_the_india_due_day(self, clock, alice, bob, due):
        task = _task(alice, bob, due)
        for at, expected in [
            ("2026-12-25 23:59", None),
            *((f"2026-12-26 {t}", "due_today") for t in BOUNDARY_TIMES),
            ("2026-12-26 23:59", "due_today"),
            ("2026-12-27 00:00", None),
        ]:
            clock(at)
            assert due_proximity_bucket(task) == expected, at


@pytest.mark.django_db
class TestWeekAndSearchBoundaries:
    @pytest.mark.parametrize("at", BOUNDARY_TIMES)
    def test_due_this_week_starts_on_monday_in_india(self, clock, client, alice, bob, at):
        for title, due in [
            ("last sunday", "2026-12-27 23:59"), ("monday", "2026-12-28 00:00"),
            ("sunday", "2027-01-03 23:59"), ("next monday", "2027-01-04 00:00"),
        ]:
            _task(alice, bob, due, title=title)
        clock(f"2026-12-28 {at}")  # a Monday
        resp = client.get("/api/v1/tasks/?view=due_this_week")
        assert {t["title"] for t in resp.data["data"]} == {"monday", "sunday"}
        assert client.get("/api/v1/tasks/counts/").data["data"]["dueThisWeek"] == 2

    @pytest.mark.parametrize("at", BOUNDARY_TIMES)
    @pytest.mark.parametrize(("due_filter", "start", "last_day"), [
        ("today", "2026-12-26", "2026-12-26"),
        ("tomorrow", "2026-12-27", "2026-12-27"),
        ("this_week", "2026-12-26", "2026-12-27"),  # Saturday to Sunday
    ])
    def test_search_ranges(self, clock, at, due_filter, start, last_day):
        clock(f"2026-12-26 {at}")
        assert resolve_due_range(due_filter) == (ist(f"{start} 00:00"), ist(f"{last_day} 23:59:59.999999"))

    def test_search_due_today_finds_only_todays_tasks(self, clock, client, alice, bob, settings, monkeypatch):
        settings.OPENAI_API_KEY = "sk-fake-for-test"
        monkeypatch.setattr(ai_classify, "call_openai_classify", lambda *a, **k: {
            "resolvedKeywords": ["report"], "filters": {"due": "today"},
        })
        for title, due in [
            ("report yesterday", "2026-12-25 23:59"), ("report date only", DATE_ONLY),
            ("report late", "2026-12-26 23:59"), ("report tomorrow", "2026-12-27 00:00"),
        ]:
            _task(alice, bob, due, title=title)
        clock("2026-12-26 02:00")
        resp = client.get("/api/v1/search/tasks/?q=report")
        assert {t["title"] for t in resp.data["data"]} == {"report date only", "report late"}


@pytest.mark.django_db
class TestAiDayBoundaries:
    @pytest.mark.parametrize(("at", "today"), [
        ("2026-12-25 23:59", "2026-12-25"), *((f"2026-12-26 {t}", "2026-12-26") for t in BOUNDARY_TIMES),
    ])
    def test_extraction_prompt_uses_the_india_date(self, clock, client, settings, openai_transport, at, today):
        settings.OPENAI_API_KEY = "sk-fake-for-test"
        requests, _ = openai_transport(lambda request: httpx.Response(500))
        clock(at)
        client.post("/api/v1/tasks/extract/", {"text": "ask Bob to call tomorrow"}, format="json")
        system_prompt = json.loads(requests[0].content)["messages"][0]["content"]
        assert f"Today's date is {today}." in system_prompt

    def test_budget_resets_at_india_midnight_only(self, clock, settings):
        settings.AI_DAILY_LIMIT_PER_USER = 1
        clock("2026-12-25 23:59")
        ai_provider.check_ai_budget("t", "u", "f")
        with pytest.raises(AppError):
            ai_provider.check_ai_budget("t", "u", "f")

        clock("2026-12-26 00:00")
        ai_provider.check_ai_budget("t", "u", "f")
        for at in BOUNDARY_TIMES:  # no second reset at 05:30, when the UTC date changes
            clock(f"2026-12-26 {at}")
            with pytest.raises(AppError):
                ai_provider.check_ai_budget("t", "u", "f")


class TestSchedule:
    @staticmethod
    def _run_times(entry, day="2026-12-26"):
        """The India times at which Celery beat would start this job during one day."""
        schedule = copy.copy(celery_app.conf.beat_schedule[entry]["schedule"])
        schedule.app = celery_app
        now, end, runs = ist(f"{day} 00:00") - timedelta(seconds=1), ist(f"{day} 23:59:59"), []
        while True:
            schedule.nowfun = lambda now=now: now
            now = now + schedule.remaining_estimate(now)
            if now > end:
                return runs
            runs.append(timezone.localtime(now).strftime("%H:%M"))

    def test_due_date_emails_run_once_a_day_at_seven(self):
        assert self._run_times("task-due-proximity-sweep") == ["07:00"]

    def test_nudges_run_on_india_hours(self):
        assert self._run_times("ai-nudge-followup-sweep") == ["00:00", "06:00", "12:00", "18:00"]
        assert self._run_times("ai-nudge-due-proximity-sweep") == [f"{h:02}:00" for h in range(0, 24, 3)]


DATETIME = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(\.\d+)?(.*)")


def _offsets(value):
    """The UTC offset of every datetime string anywhere in a response."""
    if isinstance(value, dict):
        return [o for v in value.values() for o in _offsets(v)]
    if isinstance(value, list):
        return [o for v in value for o in _offsets(v)]
    match = DATETIME.fullmatch(value) if isinstance(value, str) else None
    return [match.group(2)] if match else []


@pytest.mark.django_db
class TestApiDates:
    def test_helper(self):
        assert api_datetime(None) is None
        assert api_datetime(datetime.fromisoformat("2026-12-25T18:30:00+00:00")) == "2026-12-26T00:00:00+05:30"
        assert api_datetime(ist(WITH_TIME)) == "2026-12-26T17:30:00+05:30"

    @pytest.mark.parametrize("sent", [
        "2026-12-25T18:30:00Z", "2026-12-26T00:00:00+05:30", "2026-12-26",
    ])
    def test_date_only_task_keeps_its_date_and_is_stored_in_utc(self, client, bob, sent):
        created = client.post(
            "/api/v1/tasks/", {"title": "x", "assigneeId": str(bob.id), "dueDate": sent}, format="json",
        ).data["data"]
        read = client.get(f"/api/v1/tasks/{created['id']}/").data["data"]
        assert created["dueDate"] == read["dueDate"] == "2026-12-26T00:00:00+05:30"
        assert created["createdAt"] == read["createdAt"]

        with connection.cursor() as cursor:
            cursor.execute("SHOW TIME ZONE")
            assert cursor.fetchone()[0] == "UTC"
            cursor.execute(
                "SELECT due_date AT TIME ZONE 'UTC' FROM tasks WHERE id = %s", [created["id"]],
            )
            assert cursor.fetchone()[0] == datetime(2026, 12, 25, 18, 30)

    def test_responses_never_mix_offsets(self, client, tenant, alice, bob):
        client.cookies["token"] = issue_access_token(alice.id, tenant.id, "TOP")  # tenant/ needs it
        parent = _task(bob, alice, WITH_TIME, accepted_at=timezone.now())
        TaskFactory(assigner=alice, assignee=bob, parent_task=parent, due_date=ist(DATE_ONLY))
        ProjectLabel.objects.create(tenant=tenant, created_by=alice, name="NAAC")
        StickyNote.objects.create(user=alice, text="report", due_at=ist(DATE_ONLY))
        BroadcastNotice.objects.create(
            tenant=tenant, sender=alice, status="PUBLISHED", message_html="x", message_json={},
            expires_at=timezone.now() + timedelta(days=1),
        )
        note = Notification.objects.create(
            tenant=tenant, recipient=alice, type="TASK_ASSIGNED", entity_type="task",
            entity_id=str(parent.id), message="x",
        )
        client.post(f"/api/v1/tasks/{parent.id}/comments/", {"text": "hello"}, format="json")

        for url in [
            "tasks/?view=assigned", f"tasks/{parent.id}/", f"tasks/{parent.id}/comments/",
            "labels/mine/", "sticky-notes/", "search/stickies/?q=report",
            "broadcast-notices/?view=sent", "notifications/", "tenant/",
        ]:
            resp = client.get(f"/api/v1/{url}")
            assert resp.status_code == 200, url
            assert set(_offsets(json.loads(resp.content))) == {"+05:30"}, url

        first = client.patch(f"/api/v1/notifications/{note.id}/read/").data["data"]["readAt"]
        assert first.endswith("+05:30")
        assert client.patch(f"/api/v1/notifications/{note.id}/read/").data["data"]["readAt"] == first

    def test_response_code_formats_datetimes_only_through_the_helper(self):
        """Covers the paths the test above does not call, and any added later."""
        apps_dir = Path(django_settings.BASE_DIR) / "apps"
        found = [
            f"{path.relative_to(apps_dir)}: {line.strip()}"
            for name in ("serializers", "views", "services")
            for path in apps_dir.glob(f"*/{name}.py")
            for line in path.read_text().splitlines() if ".isoformat()" in line
        ]
        # The AI-suggested due date is a plain date, not a datetime.
        assert found == [
            'tasks/serializers.py: "dueDate": result["due_date"].isoformat() if result["due_date"] else None,',
        ]


@pytest.mark.django_db
class TestExactMomentsAreUnaffected:
    """These measure elapsed time, so the calendar date must play no part."""

    def test_sticky_reminder_fires_at_its_moment(self, clock, alice):
        note = StickyNote.objects.create(user=alice, text="call", due_at=ist("2026-12-26 02:00"))
        for at, fired in [("2026-12-26 01:59", False), ("2026-12-26 02:00", True)]:
            clock(at)
            sticky_note_reminder_sweep()
            note.refresh_from_db()
            assert note.reminder_fired is fired

    def test_sticky_note_is_deleted_after_exactly_three_days(self, clock, alice):
        StickyNote.objects.create(user=alice, text="call", due_at=ist("2026-12-23 02:00"))
        for at, remaining in [("2026-12-26 02:00", 1), ("2026-12-26 02:01", 0)]:
            clock(at)
            sticky_note_retention_sweep()
            assert StickyNote.objects.count() == remaining

    def test_broadcast_disappears_exactly_24_hours_after_publishing(self, clock, client, tenant, alice):
        TenantMembershipFactory(tenant=tenant, user=alice, can_broadcast=True)
        notice = BroadcastNotice.objects.create(
            tenant=tenant, sender=alice, message_html="x", message_json={},
        )
        clock("2026-12-26 02:00")
        assert client.post(f"/api/v1/broadcast-notices/{notice.id}/publish/").status_code == 200
        for at, visible in [("2026-12-27 01:59", 1), ("2026-12-27 02:00", 0)]:
            clock(at)
            resp = client.get("/api/v1/broadcast-notices/?view=received")
            assert len(resp.data["data"]) == visible

    @pytest.mark.parametrize(("at", "accepted"), [("2026-12-26 00:08", True), ("2026-12-26 00:10", False)])
    def test_login_code_lasts_ten_minutes_across_midnight(self, clock, tenant, alice, at, accepted):
        TenantMembershipFactory(tenant=tenant, user=alice)
        clock("2026-12-25 23:59")
        AuthService.request_otp(alice.email)
        code = re.search(r"\d{6}", mail.outbox[0].body).group()
        clock(at)
        if accepted:
            assert AuthService.verify_otp(alice.email, code)
        else:
            with pytest.raises(AppError) as exc:
                AuthService.verify_otp(alice.email, code)
            assert exc.value.code == "OTP_EXPIRED"

    @pytest.mark.parametrize(("at", "accepted"), [("2027-01-02 01:59", True), ("2027-01-02 02:01", False)])
    def test_session_lasts_exactly_seven_days(self, clock, tenant, alice, at, accepted):
        TenantMembershipFactory(tenant=tenant, user=alice)
        clock("2026-12-26 02:00")
        raw_token, token_hash, expires_at = issue_refresh_token()
        RefreshTokenRepository.create(alice, token_hash, expires_at)
        clock(at)
        if accepted:
            assert AuthService.refresh(raw_token)
        else:
            with pytest.raises(AppError):
                AuthService.refresh(raw_token)
