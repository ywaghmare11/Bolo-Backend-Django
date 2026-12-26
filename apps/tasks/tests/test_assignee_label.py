"""PATCH /tasks/:id/assignee-label -- the assignee's own private label."""
import uuid
from datetime import timedelta

import pytest
from django.utils import timezone
from rest_framework.test import APIClient

from apps.audit.models import AuditLog
from apps.auth.tokens import issue_access_token
from apps.common.enums import TaskStatus
from apps.labels.models import ProjectLabel
from apps.notifications.models import Notification
from apps.tasks.factories import TaskFactory
from apps.tenants.factories import TenantFactory
from apps.users.factories import UserFactory


def _client(user, role_level="EXECUTOR"):
    client = APIClient()
    client.cookies["token"] = issue_access_token(user.id, user.tenant_id, role_level)
    return client


def _label(owner, name="Private"):
    return ProjectLabel.objects.create(tenant=owner.tenant, created_by=owner, name=name)


def _patch(client, task_id, body):
    return client.patch(f"/api/v1/tasks/{task_id}/assignee-label", body, format="json")


def _set(user, task, label, role_level="EXECUTOR"):
    label_id = str(label.id) if label else None
    return _patch(_client(user, role_level), task.id, {"assigneeLabelId": label_id})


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
def task(assigner, assignee):
    return TaskFactory(
        assigner=assigner, assignee=assignee, status=TaskStatus.IN_PROGRESS,
        due_date=timezone.now() + timedelta(days=3), main_label=_label(assigner, "Main"),
    )


@pytest.mark.django_db
class TestAssigneeSetsLabel:
    @pytest.mark.parametrize("role_level", ["TOP", "MID", "EXECUTOR"])
    def test_set(self, task, assignee, role_level):
        label = _label(assignee)
        resp = _set(assignee, task, label, role_level)

        assert resp.status_code == 200
        assert resp.data["data"]["id"] == str(task.id)
        assert resp.data["data"]["assigneeLabel"] == {"id": str(label.id), "name": "Private"}

        before = (task.status, task.priority, task.due_date, task.assignee_id, task.main_label_id)
        task.refresh_from_db()
        assert task.assignee_label_id == label.id
        assert before == (
            task.status, task.priority, task.due_date, task.assignee_id, task.main_label_id,
        )

    def test_replace_then_clear(self, task, assignee):
        _set(assignee, task, _label(assignee, "First"))
        second = _label(assignee, "Second")
        assert _set(assignee, task, second).data["data"]["assigneeLabel"]["name"] == "Second"

        assert _set(assignee, task, None).data["data"]["assigneeLabel"] is None
        task.refresh_from_db()
        assert task.assignee_label_id is None

    def test_works_on_a_subtask(self, task, assignee, tenant):
        sub_assignee = UserFactory(tenant=tenant)
        subtask = TaskFactory(
            assigner=assignee, assignee=sub_assignee, parent_task=task, status=TaskStatus.OPEN,
        )
        assert _set(sub_assignee, subtask, _label(sub_assignee)).status_code == 200

    def test_audited_by_id_only_and_assigner_not_notified(self, task, assignee):
        label = _label(assignee, "Boring work")
        _set(assignee, task, label)

        log = AuditLog.objects.get(entity_type="TASK", entity_id=str(task.id))
        assert log.action == "TASK_LABEL_CHANGED"
        assert str(log.actor_id) == str(assignee.id)
        assert log.before == {"assignee_label_id": None}
        assert log.after == {"assignee_label_id": str(label.id)}
        assert not Notification.objects.exists()

    def test_assigner_never_sees_it(self, task, assigner, assignee):
        label = _label(assignee, "Boring work")
        _set(assignee, task, label)
        client = _client(assigner)
        for url in (f"/api/v1/tasks/{task.id}", "/api/v1/tasks?view=delegated"):
            content = client.get(url).content.decode()
            assert "Boring work" not in content
            assert str(label.id) not in content


@pytest.mark.django_db
class TestRejected:
    def _assert_unchanged(self, task):
        task.refresh_from_db()
        assert task.assignee_label_id is None

    def test_unauthenticated(self, task):
        assert _patch(APIClient(), task.id, {"assigneeLabelId": None}).status_code == 401

    def test_assigner_forbidden_even_as_top(self, task, assigner):
        assert _set(assigner, task, _label(assigner), "TOP").status_code == 403
        self._assert_unchanged(task)

    def test_assigner_cannot_clear_it(self, task, assigner, assignee):
        label = _label(assignee)
        _set(assignee, task, label)
        assert _set(assigner, task, None).status_code == 403
        task.refresh_from_db()
        assert task.assignee_label_id == label.id

    def test_uninvolved_colleague_forbidden(self, task, tenant):
        colleague = UserFactory(tenant=tenant)
        assert _set(colleague, task, _label(colleague)).status_code == 403
        self._assert_unchanged(task)

    def test_other_tenant_gets_not_found(self, task):
        outsider = UserFactory()
        assert _set(outsider, task, _label(outsider), "TOP").status_code == 404
        self._assert_unchanged(task)

    def test_unknown_or_malformed_task_id(self, assignee):
        client = _client(assignee)
        assert _patch(client, uuid.uuid4(), {"assigneeLabelId": None}).status_code == 404
        assert _patch(client, "not-a-uuid", {"assigneeLabelId": None}).status_code == 404

    def test_labels_not_owned_look_the_same_as_missing_ones(self, task, assigner, assignee):
        """Otherwise the response would confirm that someone's private label exists."""
        same_user_other_tenant = ProjectLabel.objects.create(
            tenant=TenantFactory(), created_by=assignee, name="Wrong tenant",
        )
        ids = [
            _label(assigner, "Assigner's").id, _label(UserFactory(), "Outsider's").id,
            same_user_other_tenant.id, uuid.uuid4(),
        ]
        client = _client(assignee)
        responses = [_patch(client, task.id, {"assigneeLabelId": str(i)}) for i in ids]
        assert [r.status_code for r in responses] == [400] * 4
        assert all(r.data == responses[0].data for r in responses)
        self._assert_unchanged(task)

    @pytest.mark.parametrize("body", [{}, {"assigneeLabelId": "nope"}, {"assigneeLabelId": ""}])
    def test_missing_or_malformed_label_id_does_not_clear(self, task, assignee, body):
        label = _label(assignee)
        _set(assignee, task, label)
        assert _patch(_client(assignee), task.id, body).status_code == 400
        task.refresh_from_db()
        assert task.assignee_label_id == label.id

    @pytest.mark.parametrize("status", [TaskStatus.DONE_D, TaskStatus.CANCELLED])
    def test_finished_task(self, task, assignee, status):
        task.status = status
        task.save()
        resp = _set(assignee, task, _label(assignee))
        assert resp.status_code == 409
        assert resp.data["error"]["code"] == "TASK_TERMINAL"
        self._assert_unchanged(task)
