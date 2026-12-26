"""PATCH /tasks/:id -- draft publishing, reassignment detection and terminal states.

Bodies mirror what bolo-web sends: assigneeId is present on every edit, changed or not.
"""
import uuid
from datetime import timedelta

import pytest
from django.utils import timezone
from rest_framework.test import APIClient

from apps.auth.tokens import issue_access_token
from apps.common.enums import AcceptanceStatus, EvidenceType, NotificationType, TaskStatus
from apps.evidence.models import Evidence
from apps.labels.models import ProjectLabel
from apps.notifications.models import Notification
from apps.tasks.factories import TaskFactory
from apps.tenants.factories import TenantFactory
from apps.users.factories import UserFactory

pytestmark = pytest.mark.django_db

EDITABLE = [
    TaskStatus.DRAFT, TaskStatus.OPEN, TaskStatus.IN_PROGRESS, TaskStatus.OVERDUE, TaskStatus.DONE_A,
]
TERMINAL = [TaskStatus.DONE_D, TaskStatus.CANCELLED]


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
def private_label(tenant, assignee):
    return ProjectLabel.objects.create(tenant=tenant, created_by=assignee, name="Private")


@pytest.fixture
def make_task(tenant, assigner, assignee):
    def _make(status=TaskStatus.OPEN, **kwargs):
        due = None if status == TaskStatus.DRAFT else timezone.now() + timedelta(days=5)
        defaults = {
            "tenant_id": tenant.id, "assigner": assigner, "assignee": assignee,
            "status": status, "due_date": due, "description": "Before",
        }
        return TaskFactory(**{**defaults, **kwargs})
    return _make


def _client(user):
    client = APIClient()
    client.cookies["token"] = issue_access_token(user.id, user.tenant_id, "EXECUTOR")
    return client


def _patch(user, task, body):
    return _client(user).patch(f"/api/v1/tasks/{task.id}", body, format="json")


def _due(days=5):
    return (timezone.now() + timedelta(days=days)).isoformat()


def _types(user):
    return list(Notification.objects.filter(recipient=user).values_list("type", flat=True))


class TestDraftPublishing:
    def test_due_date_opens_the_draft_and_notifies_the_assignee(self, make_task, assigner, assignee):
        task = make_task(TaskStatus.DRAFT)

        resp = _patch(assigner, task, {"dueDate": _due()})

        assert resp.status_code == 200
        assert resp.data["data"]["status"] == "OPEN"
        task.refresh_from_db()
        assert task.status == TaskStatus.OPEN
        assert task.acceptance_status == AcceptanceStatus.PENDING
        assert _types(assignee) == [NotificationType.TASK_ASSIGNED]
        assert _types(assigner) == []

    def test_assignee_can_see_and_accept_the_published_task(self, make_task, assigner, assignee):
        task = make_task(TaskStatus.DRAFT)
        client = _client(assignee)
        assert client.get("/api/v1/tasks?view=assigned").data["data"] == []
        client.get("/api/v1/tasks/counts")  # fills the count cache

        _patch(assigner, task, {"dueDate": _due()})

        assert [t["id"] for t in client.get("/api/v1/tasks?view=assigned").data["data"]] == [str(task.id)]
        assert client.get("/api/v1/tasks/counts").data["data"]["open"] == 1
        assert client.post(f"/api/v1/tasks/{task.id}/accept").data["data"]["status"] == "IN_PROGRESS"

    @pytest.mark.parametrize("body", [{"description": "After"}, {"dueDate": None}])
    def test_draft_without_a_due_date_stays_a_draft(self, make_task, assigner, assignee, body):
        task = make_task(TaskStatus.DRAFT)
        assert _patch(assigner, task, body).data["data"]["status"] == "DRAFT"
        assert NotificationType.TASK_ASSIGNED not in _types(assignee)

    def test_invalid_due_date_is_rejected_and_changes_nothing(self, make_task, assigner):
        task = make_task(TaskStatus.DRAFT)
        resp = _patch(assigner, task, {"dueDate": "not-a-date", "description": "After"})
        assert resp.status_code == 400
        task.refresh_from_db()
        assert (task.status, task.description) == (TaskStatus.DRAFT, "Before")

    def test_publishing_and_reassigning_together_notifies_the_new_assignee(
        self, tenant, make_task, assigner, assignee,
    ):
        task = make_task(TaskStatus.DRAFT)
        other = UserFactory(tenant=tenant)

        resp = _patch(assigner, task, {"assigneeId": str(other.id), "dueDate": _due()})

        assert resp.data["data"]["status"] == "OPEN"
        assert _types(other) == [NotificationType.TASK_ASSIGNED]
        assert _types(assignee) == []

    @pytest.mark.parametrize("status", [TaskStatus.OPEN, TaskStatus.IN_PROGRESS, TaskStatus.DONE_A])
    def test_new_due_date_does_not_move_other_statuses(self, make_task, assigner, assignee, status):
        task = make_task(status)
        assert _patch(assigner, task, {"dueDate": _due(9)}).data["data"]["status"] == status
        assert _types(assignee) == [NotificationType.TASK_EDITED]


class TestPrivateAssigneeLabel:
    @pytest.mark.parametrize("status", EDITABLE)
    def test_kept_when_the_assignee_is_sent_unchanged(
        self, make_task, assigner, assignee, private_label, status,
    ):
        task = make_task(status, assignee_label=private_label)

        resp = _patch(assigner, task, {"assigneeId": str(assignee.id), "description": "After"})

        assert resp.status_code == 200
        task.refresh_from_db()
        assert task.assignee_label_id == private_label.id
        assert task.assignee_id == assignee.id
        assert task.description == "After"

    def test_kept_when_the_assignee_is_omitted(self, make_task, assigner, private_label):
        task = make_task(assignee_label=private_label)
        assert _patch(assigner, task, {"priority": "P1"}).status_code == 200
        task.refresh_from_db()
        assert task.assignee_label_id == private_label.id

    def test_cleared_when_the_assignee_really_changes(self, tenant, make_task, assigner, private_label):
        task = make_task(assignee_label=private_label)
        other = UserFactory(tenant=tenant)
        assert _patch(assigner, task, {"assigneeId": str(other.id)}).status_code == 200
        task.refresh_from_db()
        assert task.assignee_id == other.id
        assert task.assignee_label_id is None

    @pytest.mark.parametrize("clear", [True, False])
    def test_assigner_cannot_change_it_through_this_endpoint(
        self, tenant, make_task, assigner, private_label, clear,
    ):
        task = make_task(assignee_label=private_label)
        own = ProjectLabel.objects.create(tenant=tenant, created_by=assigner, name="Mine")

        resp = _patch(assigner, task, {"assigneeLabelId": None if clear else str(own.id)})

        assert resp.status_code == 200
        assert str(private_label.id) not in str(resp.data)
        task.refresh_from_db()
        assert task.assignee_label_id == private_label.id

    def test_null_main_label_clears_only_the_main_label(self, tenant, make_task, assigner, private_label):
        main = ProjectLabel.objects.create(tenant=tenant, created_by=assigner, name="Main")
        task = make_task(main_label=main, assignee_label=private_label)

        _patch(assigner, task, {"description": "After"})
        task.refresh_from_db()
        assert task.main_label_id == main.id

        _patch(assigner, task, {"mainLabelId": None})
        task.refresh_from_db()
        assert task.main_label_id is None
        assert task.assignee_label_id == private_label.id


class TestReassignmentDetection:
    @pytest.fixture
    def parent(self, make_task, assigner, assignee):
        task = make_task(TaskStatus.IN_PROGRESS)
        make_task(parent_task=task, assigner=assignee, assignee=assigner)
        return task

    def test_unchanged_assignee_is_allowed_with_subtasks(self, parent, assigner, assignee):
        resp = _patch(assigner, parent, {
            "assigneeId": str(assignee.id), "mainLabelId": None, "dueDate": _due(9), "priority": "P1",
        })
        assert resp.status_code == 200
        parent.refresh_from_db()
        assert parent.priority == "P1"
        assert parent.status == TaskStatus.IN_PROGRESS
        assert parent.subtasks.get().status == TaskStatus.OPEN

    def test_changed_assignee_is_still_blocked_with_subtasks(self, tenant, parent, assigner, assignee):
        other = UserFactory(tenant=tenant)
        resp = _patch(assigner, parent, {"assigneeId": str(other.id), "description": "After"})
        assert resp.status_code == 409
        assert resp.data["error"]["code"] == "REASSIGN_BLOCKED"
        parent.refresh_from_db()
        assert (parent.assignee_id, parent.description) == (assignee.id, "Before")

    def test_null_assignee_is_rejected(self, make_task, assigner, assignee):
        task = make_task()
        assert _patch(assigner, task, {"assigneeId": None}).status_code == 400
        task.refresh_from_db()
        assert task.assignee_id == assignee.id

    def test_assignee_from_another_tenant_is_rejected(self, make_task, assigner, assignee):
        task = make_task()
        outsider = UserFactory(tenant=TenantFactory())
        assert _patch(assigner, task, {"assigneeId": str(outsider.id)}).status_code == 400
        task.refresh_from_db()
        assert task.assignee_id == assignee.id

    def test_subtask_edit_keeps_the_label_and_sends_subtask_edited(
        self, parent, make_task, assigner, assignee, private_label,
    ):
        sub = make_task(parent_task=parent, assignee_label=private_label)
        resp = _client(assigner).patch(
            f"/api/v1/tasks/{parent.id}/subtasks/{sub.id}",
            {"assigneeId": str(assignee.id), "description": "After"}, format="json",
        )
        assert resp.status_code == 200
        sub.refresh_from_db()
        assert sub.assignee_label_id == private_label.id
        assert _types(assignee) == [NotificationType.SUBTASK_EDITED]


class TestTerminalTasks:
    @pytest.mark.parametrize("status", TERMINAL)
    @pytest.mark.parametrize("field", ["assigneeId", "dueDate", "priority", "description", "evidenceRequired"])
    def test_every_edit_is_rejected(self, make_task, assigner, assignee, status, field):
        task = make_task(status)
        value = {
            "assigneeId": str(assignee.id), "dueDate": _due(9), "priority": "P1",
            "description": "After", "evidenceRequired": True,
        }[field]
        updated_at = task.updated_at

        resp = _patch(assigner, task, {field: value})

        assert resp.status_code == 409
        assert resp.data["error"]["code"] == "TASK_TERMINAL"
        task.refresh_from_db()
        assert (task.status, task.updated_at) == (status, updated_at)
        assert _types(assignee) == []

    @pytest.mark.parametrize("status", TERMINAL)
    def test_terminal_subtask_is_rejected_but_its_parent_is_not(self, make_task, assigner, status):
        parent = make_task(TaskStatus.IN_PROGRESS)
        sub = make_task(status, parent_task=parent)
        resp = _client(assigner).patch(
            f"/api/v1/tasks/{parent.id}/subtasks/{sub.id}", {"description": "After"}, format="json",
        )
        assert resp.data["error"]["code"] == "TASK_TERMINAL"
        assert _patch(assigner, parent, {"description": "After"}).status_code == 200

    @pytest.mark.parametrize("status", EDITABLE)
    def test_other_statuses_stay_editable(self, make_task, assigner, status):
        task = make_task(status)
        resp = _patch(assigner, task, {"description": "After"})
        assert resp.status_code == 200
        assert resp.data["data"]["status"] == status

    def test_lifecycle_endpoints_still_work(self, make_task, assigner):
        done = make_task(TaskStatus.DONE_A)
        assert _client(assigner).post(f"/api/v1/tasks/{done.id}/done-d").status_code == 200
        cancelled = make_task(TaskStatus.OPEN)
        assert _client(assigner).post(f"/api/v1/tasks/{cancelled.id}/cancel").status_code == 200
        assert _client(assigner).delete(f"/api/v1/tasks/{cancelled.id}").status_code == 200


class TestAccess:
    @pytest.mark.parametrize("status", [TaskStatus.OPEN, *TERMINAL])
    def test_only_the_assigner_may_edit(self, tenant, make_task, assignee, status):
        task = make_task(status)
        for user in (assignee, UserFactory(tenant=tenant)):
            assert _patch(user, task, {"description": "After"}).status_code == 403
        task.refresh_from_db()
        assert task.description == "Before"

    @pytest.mark.parametrize("status", [TaskStatus.OPEN, *TERMINAL])
    def test_another_tenant_gets_not_found(self, make_task, status):
        outsider = UserFactory(tenant=TenantFactory())
        assert _patch(outsider, make_task(status), {"description": "After"}).status_code == 404

    def test_missing_task_and_anonymous_caller(self, make_task, assigner):
        missing = f"/api/v1/tasks/{uuid.uuid4()}"
        assert _client(assigner).patch(missing, {"priority": "P1"}, format="json").status_code == 404
        anonymous = APIClient().patch(f"/api/v1/tasks/{make_task().id}", {"priority": "P1"}, format="json")
        assert anonymous.status_code == 401


class TestEvidence:
    def test_edit_keeps_evidence_and_the_completion_gate(self, make_task, assigner, assignee):
        task = make_task(TaskStatus.IN_PROGRESS)
        _patch(assigner, task, {"assigneeId": str(assignee.id), "evidenceRequired": True})

        blocked = _client(assignee).post(f"/api/v1/tasks/{task.id}/done-a")
        assert blocked.data["error"]["code"] == "EVIDENCE_REQUIRED"

        Evidence.objects.create(
            task=task, uploader=assignee, file_name="a.pdf", file_type=EvidenceType.PDF,
            file_size=10, file_url="evidence/a.pdf",
        )
        _patch(assigner, task, {"assigneeId": str(assignee.id), "description": "After"})
        assert task.evidence.count() == 1
        assert _client(assignee).post(f"/api/v1/tasks/{task.id}/done-a").status_code == 200
