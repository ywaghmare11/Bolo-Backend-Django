import structlog
from celery import shared_task
from django.utils.html import strip_tags

from apps.broadcasts.models import BroadcastNotice
from apps.common.enums import NotificationType
from apps.notifications.services import dispatch_notification
from apps.users.models import User

ENTITY_TITLE_MAX_LENGTH = 100

logger = structlog.get_logger("bolo")


# Bounded by realistic audience size (a broadcast's audience is a tenant's own
# dept/role scope, not the open internet) -- moderate, not the generous sweep-task
# budget in apps/tasks/tasks.py.
@shared_task(name="apps.broadcasts.fanout_notifications", soft_time_limit=60, time_limit=90)
def broadcast_fanout_task(broadcast_id, recipient_user_ids):
    """Fire-and-forget BROADCAST_POSTED fan-out -- dispatched from
    BroadcastService.publish/update_broadcast rather than run inline, per
    guidelines.md's Performance section ('Notification fan-out for broadcasts:
    enqueue a Celery task, never inline in the request/response cycle').

    Deliberately no task-level retry (autoretry_for): dispatch_notification isn't
    idempotent per recipient, so retrying the whole task on failure would re-notify
    every recipient who already succeeded on the first pass. Instead, each recipient
    is isolated below so one failure can't silently drop the rest of the audience --
    the audit's answer to side-effect idempotency for this task, not a dedup key."""
    if not recipient_user_ids:
        return

    try:
        broadcast = BroadcastNotice.objects.select_related("sender").get(id=broadcast_id)
    except BroadcastNotice.DoesNotExist:
        return

    entity_title = strip_tags(broadcast.message_html).strip()[:ENTITY_TITLE_MAX_LENGTH]
    for recipient in User.objects.filter(id__in=recipient_user_ids):
        try:
            dispatch_notification(
                tenant_id=broadcast.tenant_id,
                recipient=recipient,
                type_=NotificationType.BROADCAST_POSTED,
                entity_type="broadcast",
                entity_id=broadcast.id,
                message=f"{broadcast.sender.name} posted a broadcast",
                actor_name=broadcast.sender.name,
                entity_title=entity_title,
            )
        except Exception:
            logger.error(
                "broadcast_fanout_recipient_failed",
                broadcast_id=str(broadcast_id),
                recipient_id=str(recipient.id),
                exc_info=True,
            )
