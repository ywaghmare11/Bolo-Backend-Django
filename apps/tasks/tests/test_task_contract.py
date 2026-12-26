"""The task request/response contract bolo-web relies on, and who an update notifies."""
from datetime import timedelta

import pytest
from django.utils import timezone
from rest_framework.test import APIClient

from apps.auth.tokens import issue_access_token
from apps.common.enums import EvidenceType, NotificationType, TaskStatus
from apps.evidence.models import Evidence
from apps.labels.models import ProjectLabel
from apps.notifications.models import Notification
from apps.tasks.factories import TaskFactory
from apps.tasks.models import Task, VoiceRecording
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
def other(tenant):
    return UserFactory(tenant=tenant)


@pytest.fixture
def make_task(tenant, assigner, assignee):
    def _make(status=TaskStatus.OPEN, **kwargs):
        due = None if status == TaskStatus.DRAFT else timezone.now() + timedelta(days=5)
        defaults = {
            "tenant_id": tenant.id, "assigner": assigner, "assignee": assignee,
            "status": status, "due_date": due, "priority": "P1",
        }
        return TaskFactory(**{**defaults, **kwargs})
    return _make


def _client(user):
    client = APIClient()
    client.cookies["token"] = issue_access_token(user.id, user.tenant_id, "EXECUTOR")
    return client


def _patch(user, task, body, **kwargs):
    return _client(user).patch(f"/api/v1/tasks/{task.id}", body, **{"format": "json", **kwargs})


def _due(days=5):
    return (timezone.now() + timedelta(days=days)).isoformat()


def _types(user):
    return list(Notification.objects.filter(recipient=user).values_list("type", flat=True))


class TestUpdateEmptyValues:
    @pytest.mark.parametrize("fmt", ["json", "multipart"])
    @pytest.mark.parametrize("status", [TaskStatus.OPEN, TaskStatus.IN_PROGRESS, TaskStatus.OVERDUE])
    def test_empty_due_date_keeps_the_existing_one(self, make_task, assigner, status, fmt):
        task = make_task(status)
        resp = _patch(assigner, task, {"dueDate": "", "description": "After"}, format=fmt)
        assert resp.status_code == 200
        before = task.due_date
        task.refresh_from_db()
        assert (task.due_date, task.status, task.description) == (before, status, "After")

    @pytest.mark.parametrize("empty", ["", None])
    def test_empty_due_date_on_a_draft_leaves_it_a_draft(self, make_task, assigner, assignee, empty):
        # The task page's full body for a draft with neither a label nor a priority.
        task = make_task(TaskStatus.DRAFT)
        resp = _patch(assigner, task, {
            "assigneeId": str(assignee.id), "mainLabelId": None, "dueDate": empty, "priority": None,
        })
        assert resp.status_code == 200
        task.refresh_from_db()
        assert (task.status, task.due_date, task.priority) == (TaskStatus.DRAFT, None, "P1")

    def test_null_due_date_still_clears_it(self, make_task, assigner):
        task = make_task()
        assert _patch(assigner, task, {"dueDate": None}).data["data"]["status"] == "DRAFT"
        task.refresh_from_db()
        assert task.due_date is None

    @pytest.mark.parametrize("body", [{"priority": None}, {"priority": ""}, {}])
    def test_empty_or_omitted_priority_is_no_change(self, make_task, assigner, body):
        task = make_task()
        resp = _patch(assigner, task, {**body, "description": "After"})
        assert resp.data["data"]["priority"] == "P1"

    @pytest.mark.parametrize("body", [
        {"priority": "P9"}, {"priority": 1}, {"dueDate": " "}, {"dueDate": "soon"}, {"dueDate": 0},
        {"assigneeId": ""}, {"evidenceRequired": None}, {"mainLabelId": ""}, {"description": None},
    ])
    def test_other_invalid_values_are_still_rejected(self, make_task, assigner, body):
        assert _patch(assigner, make_task(), body).status_code == 400


class TestLabelsInResponses:
    @pytest.fixture
    def task(self, tenant, make_task, assigner, assignee):
        main = ProjectLabel.objects.create(tenant=tenant, created_by=assigner, name="NAAC")
        private = ProjectLabel.objects.create(tenant=tenant, created_by=assignee, name="Private")
        return make_task(main_label=main, assignee_label=private)

    @staticmethod
    def _bodies(user, task, view):
        client = _client(user)
        rows = client.get(f"/api/v1/tasks?view={view}").data["data"]
        return [client.get(f"/api/v1/tasks/{task.id}").data["data"], *rows]

    @pytest.mark.parametrize("view", ["assigned", "open", "needs_attention"])
    def test_assignee_sees_both_labels(self, task, assignee, view):
        bodies = self._bodies(assignee, task, view)
        assert len(bodies) == 2
        for body in bodies:
            assert body["mainLabelName"] == body["projectLabelName"] == "NAAC"
            assert body["assigneeLabel"] == {"id": str(task.assignee_label_id), "name": "Private"}

    @pytest.mark.parametrize("view", ["delegated", "open", "needs_attention"])
    def test_assigner_never_sees_the_private_label(self, task, assigner, view):
        bodies = self._bodies(assigner, task, view)
        assert len(bodies) == 2
        for body in bodies:
            assert body["mainLabelName"] == "NAAC"
            assert body["assigneeLabel"] is None
            assert "Private" not in str(body)
            assert str(task.assignee_label_id) not in str(body)

    def test_unlabelled_task_returns_nulls(self, make_task, assignee):
        for body in self._bodies(assignee, make_task(), "assigned"):
            assert body["mainLabelName"] is body["projectLabelName"] is body["assigneeLabel"] is None

    def test_list_query_count_is_flat_with_private_labels(
        self, tenant, make_task, assignee, django_assert_num_queries,
    ):
        for n in range(4):
            label = ProjectLabel.objects.create(tenant=tenant, created_by=assignee, name=f"L{n}")
            make_task(assignee_label=label)
        with django_assert_num_queries(4):
            assert len(_client(assignee).get("/api/v1/tasks?view=assigned").data["data"]) == 4

    def test_detail_stays_closed_to_others(self, task, other):
        assert _client(other).get(f"/api/v1/tasks/{task.id}").status_code == 403
        outsider = UserFactory(tenant=TenantFactory())
        assert _client(outsider).get(f"/api/v1/tasks/{task.id}").status_code == 404


class TestCarryVoiceRecording:
    @staticmethod
    def _create(assigner, assignee, **extra):
        return _client(assigner).post("/api/v1/tasks", {
            "title": "Voice task", "assigneeId": str(assignee.id), "dueDate": _due(), **extra,
        }, format="json")

    @pytest.mark.parametrize(("extra", "expected"), [
        ({"carryVoiceRecording": True}, True), ({"carryVoiceRecording": False}, False), ({}, False),
    ])
    def test_stored_and_returned(self, assigner, assignee, extra, expected):
        resp = self._create(assigner, assignee, voiceRecording={"rawTranscript": "hello"}, **extra)
        assert resp.status_code == 201
        task_id = resp.data["data"]["id"]
        assert VoiceRecording.objects.get(task_id=task_id).carry_voice_recording is expected
        detail = _client(assignee).get(f"/api/v1/tasks/{task_id}").data["data"]
        assert detail["voiceRecording"]["carryVoiceRecording"] is expected

    def test_ignored_without_a_voice_recording(self, assigner, assignee):
        assert self._create(assigner, assignee, carryVoiceRecording=True).status_code == 201
        assert not VoiceRecording.objects.exists()

    def test_invalid_value_creates_nothing(self, assigner, assignee):
        resp = self._create(
            assigner, assignee, voiceRecording={"rawTranscript": "hello"}, carryVoiceRecording="maybe",
        )
        assert resp.status_code == 400
        assert not Task.objects.exists()


class TestSubtaskCreation:
    @pytest.fixture
    def create(self, make_task, assignee, other):
        def _create(parent=None, **extra):
            parent = parent or make_task(TaskStatus.IN_PROGRESS)
            return _client(assignee).post(f"/api/v1/tasks/{parent.id}/subtasks", {
                "title": "Sub", "assigneeId": str(other.id), "dueDate": _due(2), **extra,
            }, format="json")
        return _create

    @pytest.mark.parametrize(("extra", "expected"), [
        ({}, "P3"), ({"priority": None}, "P3"), ({"priority": ""}, "P3"), ({"priority": "P2"}, "P2"),
    ])
    def test_priority_defaults_to_p3(self, create, extra, expected):
        resp = create(**extra)
        assert resp.status_code == 201
        assert Task.objects.get(id=resp.data["data"]["id"]).priority == expected

    def test_unknown_priority_is_rejected(self, create):
        assert create(priority="urgent").status_code == 400

    def test_evidence_required_is_stored_and_enforced(self, create, other):
        resp = create(evidenceRequired=True)
        assert resp.data["data"]["evidenceRequired"] is True
        sub = Task.objects.get(id=resp.data["data"]["id"])
        url = f"/api/v1/tasks/{sub.parent_task_id}/subtasks/{sub.id}"
        client = _client(other)
        client.post(f"{url}/accept")
        # Evidence on the parent does not count for the subtask.
        Evidence.objects.create(
            task=sub.parent_task, uploader=other, file_name="a.pdf", file_type=EvidenceType.PDF,
            file_size=10, file_url="evidence/a.pdf",
        )
        assert client.post(f"{url}/done-a").data["error"]["code"] == "EVIDENCE_REQUIRED"
        Evidence.objects.create(
            task=sub, uploader=other, file_name="b.pdf", file_type=EvidenceType.PDF,
            file_size=10, file_url="evidence/b.pdf",
        )
        assert client.post(f"{url}/done-a").status_code == 200

    def test_evidence_required_is_not_inherited_from_the_parent(self, create, make_task):
        resp = create(parent=make_task(TaskStatus.IN_PROGRESS, evidence_required=True))
        assert resp.data["data"]["evidenceRequired"] is False

    def test_parent_restrictions_still_apply(self, create, make_task):
        assert create(parent=make_task(TaskStatus.OPEN), evidenceRequired=True).status_code == 400
        assert create(dueDate=_due(30)).data["error"]["code"] == "SUBTASK_DUE_DATE_INVALID"


class TestUpdateNotifications:
    @pytest.mark.parametrize("status", [TaskStatus.OPEN, TaskStatus.IN_PROGRESS, TaskStatus.DONE_A])
    def test_reassignment_tells_both_people_once(self, make_task, assigner, assignee, other, status):
        task = make_task(status)
        _patch(assigner, task, {"assigneeId": str(other.id), "description": "After", "dueDate": _due(9)})
        assert _types(assignee) == [NotificationType.TASK_REASSIGNED]
        assert _types(other) == [NotificationType.TASK_REASSIGNED]
        assert _types(assigner) == []
        messages = dict(Notification.objects.values_list("recipient_id", "message"))
        assert messages[assignee.id] != messages[other.id]
        assert other.name not in messages[assignee.id]

    def test_subtask_reassignment_tells_both_people(self, make_task, assigner, assignee, other):
        sub = make_task(parent_task=make_task(TaskStatus.IN_PROGRESS))
        _patch(assigner, sub, {"assigneeId": str(other.id)})
        assert _types(assignee) == _types(other) == [NotificationType.TASK_REASSIGNED]

    def test_unchanged_assignee_only_gets_the_edit(self, make_task, assigner, assignee):
        _patch(assigner, make_task(), {"assigneeId": str(assignee.id), "description": "After"})
        assert _types(assignee) == [NotificationType.TASK_EDITED]

    def test_blocked_reassignment_tells_nobody(self, make_task, assigner, other):
        parent = make_task(TaskStatus.IN_PROGRESS)
        make_task(parent_task=parent)
        assert _patch(assigner, parent, {"assigneeId": str(other.id)}).status_code == 409
        assert not Notification.objects.exists()

    def test_draft_edits_tell_nobody(self, make_task, assigner, other):
        task = make_task(TaskStatus.DRAFT)
        for body in ({"description": "After"}, {"dueDate": ""}, {"assigneeId": str(other.id)}):
            assert _patch(assigner, task, body).data["data"]["status"] == "DRAFT"
        assert not Notification.objects.exists()

    def test_reassigning_while_removing_the_date_tells_only_the_old_assignee(
        self, make_task, assigner, assignee, other,
    ):
        _patch(assigner, make_task(), {"assigneeId": str(other.id), "dueDate": None})
        assert _types(assignee) == [NotificationType.TASK_REASSIGNED]
        assert _types(other) == []

    @pytest.mark.parametrize("body", [{}, {"dueDate": "", "priority": None}, {"status": "DONE_D"}])
    def test_request_that_changes_nothing_tells_nobody(self, make_task, assigner, body):
        assert _patch(assigner, make_task(), body).status_code == 200
        assert not Notification.objects.exists()


class TestExistingDraftWithDueDate:
    """Older code could leave a DRAFT holding a due date. It opens on the next PATCH
    that sends the date, and only then."""

    @pytest.fixture
    def draft(self, make_task):
        return make_task(TaskStatus.DRAFT, due_date=timezone.now() + timedelta(days=3))

    def test_edit_without_the_date_leaves_it_alone(self, draft, assigner, assignee):
        assert _patch(assigner, draft, {"description": "After"}).data["data"]["status"] == "DRAFT"
        assert _types(assignee) == []

    def test_resending_the_same_date_opens_it(self, draft, assigner, assignee):
        body = {"dueDate": draft.due_date.isoformat(), "description": "After"}
        assert _patch(assigner, draft, body).data["data"]["status"] == "OPEN"
        assert _types(assignee) == [NotificationType.TASK_ASSIGNED]
