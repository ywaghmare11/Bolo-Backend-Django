from apps.common.datetimes import api_datetime
from apps.notifications.nudge_rules import DUE_PROXIMITY_CAPS


def serialize_notification(notification) -> dict:
    """GET /notifications list item (docs/api/api-spec.md §11, general panel --
    distinct from the AI Nudge feed's own serializers above)."""
    return {
        "id": str(notification.id),
        "type": notification.type,
        "entityType": notification.entity_type,
        "entityId": notification.entity_id,
        "message": notification.message,
        "actorName": notification.actor_name,
        "entityTitle": notification.entity_title,
        "entityContext": notification.entity_context,
        "isRead": notification.is_read,
        "readAt": api_datetime(notification.read_at),
        "createdAt": api_datetime(notification.created_at),
    }

_FOLLOWUP_SUBTITLES = {
    "followup_no_progress": "Accepted but no progress update since",
    "followup_unanswered_comment": "You owe a reply on this task",
}


def serialize_followup_nudge(notification, task, kind, counter) -> dict:
    return {
        "id": str(notification.id),
        "nudgeType": "FOLLOWUP",
        "entityType": "task",
        "entityId": str(task.id),
        "title": task.title,
        "subtitle": _FOLLOWUP_SUBTITLES[kind],
        "actions": ["ADD_COMMENT"],
        "skipCount": counter.skip_count,
        "skipCap": None,
        "escalation": None,
        "createdAt": api_datetime(notification.created_at),
    }


def serialize_due_proximity_nudge(notification, task, bucket, counter) -> dict:
    return {
        "id": str(notification.id),
        "nudgeType": "DUE_PROXIMITY",
        "entityType": "task",
        "entityId": str(task.id),
        "title": task.title,
        "subtitle": "Due today" if bucket == "due_today" else "Overdue",
        "actions": ["ADD_COMMENT", "OPEN_TASK"],
        "skipCount": counter.skip_count,
        "skipCap": DUE_PROXIMITY_CAPS[bucket],
        "escalation": {"toName": task.assigner.name},
        "createdAt": api_datetime(notification.created_at),
    }
