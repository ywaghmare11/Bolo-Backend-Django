from rest_framework import serializers
from rest_framework.fields import SkipField, empty

from apps.comments.serializers import serialize_comment
from apps.common.datetimes import api_datetime
from apps.common.enums import Priority
from apps.tasks.ai_extract import TEXT_MAX_LENGTH, TEXT_MIN_LENGTH


class VoiceRecordingInputSerializer(serializers.Serializer):
    """Nested under TaskCreateSerializer's `voiceRecording` -- audioUrl is
    deliberately not accepted here, added later via the presign/confirm flow."""

    rawTranscript = serializers.CharField(source="raw_transcript")
    language = serializers.CharField(required=False, allow_null=True, default=None)
    durationSecs = serializers.FloatField(source="duration_secs", required=False, allow_null=True, default=None)
    confidenceScore = serializers.FloatField(
        source="confidence_score", required=False, allow_null=True, default=None,
    )


class TaskCreateSerializer(serializers.Serializer):
    title = serializers.CharField(max_length=255)
    assigneeId = serializers.UUIDField(source="assignee_id")
    dueDate = serializers.DateTimeField(source="due_date", required=False, allow_null=True, default=None)
    priority = serializers.ChoiceField(choices=Priority.choices, required=False, default=Priority.P3)
    mainLabelId = serializers.UUIDField(source="main_label_id", required=False, allow_null=True, default=None)
    description = serializers.CharField(required=False, allow_blank=True, default="")
    evidenceRequired = serializers.BooleanField(source="evidence_required", required=False, default=False)
    voiceRecording = VoiceRecordingInputSerializer(
        source="voice_recording", required=False, allow_null=True, default=None,
    )
    # Top level, not inside voiceRecording -- stored on that row, ignored without one.
    carryVoiceRecording = serializers.BooleanField(
        source="carry_voice_recording", required=False, default=False,
    )


class DueDateUpdateField(serializers.DateTimeField):
    """null clears the date (and can move the task to DRAFT), so a blank form value
    must not do the same by accident: "" counts as the field being omitted."""

    def get_value(self, dictionary):
        value = dictionary.get(self.field_name, empty)
        return empty if value == "" else value


class TaskUpdateSerializer(serializers.Serializer):
    """No `title` field at all -- deliberately. DRF would otherwise just
    silently drop an undeclared field instead of rejecting it, so the view
    checks raw request.data for a "title" key (-> 400 TITLE_IMMUTABLE)
    before this serializer ever runs."""

    assigneeId = serializers.UUIDField(source="assignee_id", required=False)
    dueDate = DueDateUpdateField(source="due_date", required=False, allow_null=True)
    priority = serializers.ChoiceField(
        choices=Priority.choices, required=False, allow_null=True, allow_blank=True,
    )
    mainLabelId = serializers.UUIDField(source="main_label_id", required=False, allow_null=True)
    description = serializers.CharField(required=False, allow_blank=True)
    evidenceRequired = serializers.BooleanField(source="evidence_required", required=False)

    def validate_priority(self, value):
        # A task always has a priority, so there is nothing to clear: no change.
        if not value:
            raise SkipField()
        return value


class AssigneeLabelUpdateSerializer(serializers.Serializer):
    # Required, so a body without the key is an error rather than a silent clear.
    assigneeLabelId = serializers.UUIDField(source="assignee_label_id", allow_null=True)


class TaskExtractSerializer(serializers.Serializer):
    text = serializers.CharField(min_length=TEXT_MIN_LENGTH, max_length=TEXT_MAX_LENGTH)


def serialize_extraction(result: dict) -> dict:
    return {
        "title": result["title"],
        "assigneeHint": result["assignee_hint"],
        "dueDate": result["due_date"].isoformat() if result["due_date"] else None,
        "priority": result["priority"],
    }


class SubtaskCreateSerializer(serializers.Serializer):
    title = serializers.CharField(max_length=255)
    assigneeId = serializers.UUIDField(source="assignee_id")
    dueDate = serializers.DateTimeField(source="due_date")
    priority = serializers.ChoiceField(
        choices=Priority.choices, required=False, allow_null=True, allow_blank=True, default=Priority.P3,
    )
    mainLabelId = serializers.UUIDField(source="main_label_id", required=False, allow_null=True, default=None)
    description = serializers.CharField(required=False, allow_blank=True, default="")
    evidenceRequired = serializers.BooleanField(source="evidence_required", required=False, default=False)

    def validate_priority(self, value):
        return value or Priority.P3


def _serialize_label(label) -> dict | None:
    return {"id": str(label.id), "name": label.name} if label else None


def _private_assignee_label(task, viewer_id) -> dict | None:
    """null for everyone but the assignee, so the assigner cannot tell a hidden
    label from no label."""
    return _serialize_label(task.assignee_label) if task.assignee_id == viewer_id else None


def serialize_task_created(task) -> dict:
    return {
        "id": str(task.id),
        "title": task.title,
        "status": task.status,
        "assignerId": str(task.assigner_id),
        "assigneeId": str(task.assignee_id),
        "priority": task.priority,
        "dueDate": api_datetime(task.due_date),
        "parentTaskId": str(task.parent_task_id) if task.parent_task_id else None,
        "evidenceRequired": task.evidence_required,
        "createdAt": api_datetime(task.created_at),
    }


def serialize_task_for_assignee(task) -> dict:
    """Adds the private assignee label -- only ever return this to the assignee."""
    return {**serialize_task_created(task), "assigneeLabel": _serialize_label(task.assignee_label)}


def serialize_evidence(evidence) -> dict:
    return {
        "id": str(evidence.id),
        "fileUrl": evidence.file_url,
        "fileName": evidence.file_name,
        "fileSize": evidence.file_size,
        "fileType": evidence.file_type,
        "caption": evidence.caption,
        "uploaderId": str(evidence.uploader_id),
        "uploaderName": evidence.uploader.name,
        "createdAt": api_datetime(evidence.created_at),
    }


def serialize_subtask_summary(subtask) -> dict:
    return {
        "id": str(subtask.id),
        "title": subtask.title,
        "status": subtask.status,
        "assigneeId": str(subtask.assignee_id),
        "assigneeName": subtask.assignee.name,
        "dueDate": api_datetime(subtask.due_date),
        "priority": subtask.priority,
        "evidenceRequired": subtask.evidence_required,
    }


def serialize_voice_recording(vr) -> dict | None:
    if vr is None:
        return None
    return {
        "id": str(vr.id),
        "rawTranscript": vr.raw_transcript,
        "language": vr.language,
        "durationSecs": vr.duration_secs,
        "confidenceScore": vr.confidence_score,
        "hasAudio": bool(vr.audio_url),
        "carryVoiceRecording": vr.carry_voice_recording,
        "createdAt": api_datetime(vr.created_at),
    }


class VoicePresignSerializer(serializers.Serializer):
    taskId = serializers.UUIDField(source="task_id")
    filename = serializers.CharField(max_length=255, required=False, default="voice.webm")
    contentType = serializers.ChoiceField(
        source="content_type",
        choices=["audio/webm", "audio/mp4", "audio/ogg", "audio/wav"],
    )
    durationSecs = serializers.FloatField(source="duration_secs", required=False, allow_null=True, default=None)


class VoiceAudioConfirmSerializer(serializers.Serializer):
    s3Key = serializers.CharField(source="s3_key")


class TaskListItemSerializer(serializers.Serializer):
    """Needs `viewer_id` in the context; without it assigneeLabel is always null."""

    def to_representation(self, instance):
        latest_comment = getattr(instance, "latest_comment_obj", None)
        return {
            "id": str(instance.id),
            "title": instance.title,
            "status": instance.status,
            "acceptanceStatus": instance.acceptance_status,
            "priority": instance.priority,
            "dueDate": api_datetime(instance.due_date),
            "isArchived": instance.is_archived,
            "evidenceRequired": instance.evidence_required,
            "parentTaskId": str(instance.parent_task_id) if instance.parent_task_id else None,
            "assignerId": str(instance.assigner_id),
            "assignerName": instance.assigner.name,
            "assigneeId": str(instance.assignee_id),
            "assigneeName": instance.assignee.name,
            "mainLabelId": str(instance.main_label_id) if instance.main_label_id else None,
            "mainLabelName": instance.main_label.name if instance.main_label_id else None,
            # Older name for mainLabelName, kept for existing clients.
            "projectLabelName": instance.main_label.name if instance.main_label_id else None,
            "assigneeLabel": _private_assignee_label(instance, self.context.get("viewer_id")),
            "subtaskCount": instance.subtask_count_annotated,
            "doneSubtaskCount": instance.done_subtask_count_annotated,
            "commentCount": instance.comment_count_annotated,
            "latestComment": serialize_comment(latest_comment) if latest_comment else None,
            "createdAt": api_datetime(instance.created_at),
            "updatedAt": api_datetime(instance.updated_at),
        }


class TaskDetailSerializer(serializers.Serializer):
    """Needs `viewer_id` in the context; without it assigneeLabel is always null."""

    def to_representation(self, instance):
        task = instance["task"]
        my_personal_labels = instance["my_personal_labels"]
        return {
            "id": str(task.id),
            "title": task.title,
            "status": task.status,
            "acceptanceStatus": task.acceptance_status,
            "priority": task.priority,
            "dueDate": api_datetime(task.due_date),
            "description": task.description,
            "isArchived": task.is_archived,
            "evidenceRequired": task.evidence_required,
            "parentTaskId": str(task.parent_task_id) if task.parent_task_id else None,
            "acceptedAt": api_datetime(task.accepted_at),
            "assignerId": str(task.assigner_id),
            "assignerName": task.assigner.name,
            "assigneeId": str(task.assignee_id),
            "assigneeName": task.assignee.name,
            "mainLabelId": str(task.main_label_id) if task.main_label_id else None,
            "mainLabelName": task.main_label.name if task.main_label_id else None,
            "projectLabelName": task.main_label.name if task.main_label_id else None,
            "assigneeLabel": _private_assignee_label(task, self.context.get("viewer_id")),
            "myPersonalLabels": [label.name for label in my_personal_labels],
            "subtasks": [serialize_subtask_summary(s) for s in task.subtasks.select_related("assignee").all()],
            "comments": [serialize_comment(c) for c in task.comments.select_related("author").all()],
            "evidence": [serialize_evidence(e) for e in task.evidence.select_related("uploader").all()],
            "voiceRecording": serialize_voice_recording(getattr(task, "voice_recording", None)),
            "createdAt": api_datetime(task.created_at),
            "updatedAt": api_datetime(task.updated_at),
        }
