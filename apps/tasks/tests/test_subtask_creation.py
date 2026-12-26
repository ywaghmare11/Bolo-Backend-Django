"""POST /tasks/:id/subtasks -- parent state, due-date limit, access and side effects."""
from datetime import timedelta

import pytest
from django.utils import timezone
from rest_framework.test import APIClient

from apps.auth.tokens import issue_access_token
from apps.common.enums import NotificationType, TaskStatus
from apps.labels.models import ProjectLabel
from apps.notifications.models import Notification
from apps.tasks.factories import TaskFactory
from apps.tasks.models import Task
from apps.tenants.factories import TenantFactory
from apps.users.factories import UserFactory

pytestmark = pytest.mark.django_db


@pytest.fixture
def tenant():
    return TenantFactory()


@pytest.fixture
def assigner(tenant):
    return UserFactory(tenant=tenant)


@pytest.fixture
def assignee(tenant):
    return UserFactory(tenant=tenant)


@pytest.fixture
def sub_assignee(tenant):
    return UserFactory(tenant=tenant)


@pytest.fixture
def make_parent(tenant, assigner, assignee):
    def _make(status=TaskStatus.IN_PROGRESS, **kwargs):
        defaults = {"due_date": timezone.now() + timedelta(days=5)}
        return TaskFactory(
            tenant_id=tenant.id, assigner=assigner, assignee=assignee, status=status,
            **{**defaults, **kwargs},
        )
    return _make


def _client(user):
    client = APIClient()
    client.cookies["token"] = issue_access_token(user.id, user.tenant_id, "EXECUTOR")
    # Let an unhandled error come back as the 500 a real client would see.
    client.raise_request_exception = False
    return client


def _create(user, parent, sub_assignee, **extra):
    return _client(user).post(f"/api/v1/tasks/{parent.id}/subtasks", {
        "title": "Sub", "assigneeId": str(sub_assignee.id),
        "dueDate": (timezone.now() + timedelta(days=2)).isoformat(), **extra,
    }, format="json")


class TestParentWithoutDueDate:
    def test_subtask_is_created_after_the_parent_date_is_cleared(
        self, make_parent, assigner, assignee, sub_assignee,
    ):
        parent = make_parent()
        cleared = _client(assigner).patch(f"/api/v1/tasks/{parent.id}", {"dueDate": None}, format="json")
        assert cleared.data["data"]["status"] == "IN_PROGRESS"
        due = timezone.now() + timedelta(days=400)

        resp = _create(assignee, parent, sub_assignee, dueDate=due.isoformat())

        assert resp.status_code == 201
        sub = Task.objects.get(id=resp.data["data"]["id"])
        assert (sub.due_date, sub.status, sub.parent_task_id) == (due, TaskStatus.OPEN, parent.id)
        parent.refresh_from_db()
        assert (parent.due_date, parent.status) == (None, TaskStatus.IN_PROGRESS)

    @pytest.mark.parametrize("body", [{"dueDate": None}, {"dueDate": ""}])
    def test_the_subtask_still_needs_its_own_date(self, make_parent, assignee, sub_assignee, body):
        resp = _create(assignee, make_parent(due_date=None), sub_assignee, **body)
        assert resp.status_code == 400
        assert Task.objects.filter(parent_task__isnull=False).count() == 0

    def test_priority_evidence_label_and_notification_are_unchanged(
        self, tenant, make_parent, assigner, assignee, sub_assignee,
    ):
        label = ProjectLabel.objects.create(tenant=tenant, created_by=assigner, name="Main")
        parent = make_parent(due_date=None, main_label=label)

        resp = _create(assignee, parent, sub_assignee, priority="", evidenceRequired=True)

        sub = Task.objects.get(id=resp.data["data"]["id"])
        assert (sub.priority, sub.evidence_required, sub.main_label_id) == ("P3", True, label.id)
        sent = Notification.objects.get()
        assert (sent.recipient_id, sent.type) == (assigner.id, NotificationType.SUBTASK_CREATED)

    def test_parent_completion_still_waits_for_the_subtask(
        self, make_parent, assigner, assignee, sub_assignee,
    ):
        parent = make_parent(due_date=None)
        sub_id = _create(assignee, parent, sub_assignee).data["data"]["id"]
        _client(assignee).post(f"/api/v1/tasks/{parent.id}/done-a")
        url = f"/api/v1/tasks/{parent.id}/done-d"
        assert _client(assigner).post(url).status_code >= 400
        Task.objects.filter(id=sub_id).update(status=TaskStatus.DONE_D)
        assert _client(assigner).post(url).status_code == 200


class TestParentWithDueDate:
    def test_earlier_subtask_is_created(self, make_parent, assignee, sub_assignee):
        assert _create(assignee, make_parent(), sub_assignee).status_code == 201

    @pytest.mark.parametrize("days_after", [0, 1])
    def test_same_or_later_subtask_date_is_rejected(self, make_parent, assignee, sub_assignee, days_after):
        parent = make_parent()
        due = parent.due_date + timedelta(days=days_after)
        resp = _create(assignee, parent, sub_assignee, dueDate=due.isoformat())
        assert resp.status_code == 400
        assert resp.data["error"]["code"] == "SUBTASK_DUE_DATE_INVALID"


class TestRestrictions:
    # IN_PROGRESS is the only status that accepts subtasks.
    @pytest.mark.parametrize("has_date", [True, False])
    @pytest.mark.parametrize("status", [s for s in TaskStatus if s != TaskStatus.IN_PROGRESS])
    def test_other_parent_statuses_are_rejected(self, make_parent, assignee, sub_assignee, status, has_date):
        parent = make_parent(status, **({} if has_date else {"due_date": None}))
        assert _create(assignee, parent, sub_assignee).status_code == 400
        assert not parent.subtasks.exists()

    def test_only_the_parent_assignee_may_create(self, make_parent, assigner, sub_assignee):
        parent = make_parent(due_date=None)
        for user in (assigner, sub_assignee):
            assert _create(user, parent, sub_assignee).status_code == 403
        assert not parent.subtasks.exists()

    def test_assigning_back_to_the_parent_assigner_is_rejected(self, make_parent, assigner, assignee):
        resp = _create(assignee, make_parent(due_date=None), assigner)
        assert resp.data["error"]["code"] == "ASSIGNMENT_LOOP"

    def test_tenant_isolation(self, make_parent, assignee, sub_assignee):
        parent = make_parent(due_date=None)
        outsider = UserFactory(tenant=TenantFactory())
        assert _create(outsider, parent, sub_assignee).status_code == 404
        assert _create(assignee, parent, outsider).status_code == 400
        assert not parent.subtasks.exists()
