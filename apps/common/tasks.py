import structlog
from celery import shared_task

logger = structlog.get_logger("bolo")


# Quick single-row write -- generous enough to absorb a slow DB round trip, tight
# enough that a genuinely hung write doesn't hold a worker slot indefinitely.
@shared_task(name="apps.common.write_audit_log", soft_time_limit=15, time_limit=20)
def write_audit_log_task(
    *, tenant_id, actor_id, entity_type, entity_id, action, before, after,
    actor_type=None, metadata=None,
):
    """Fire-and-forget write for apps/common/audit_middleware.py -- never blocks the
    request/response cycle it was dispatched from. See CLAUDE.md Architecture Rules
    point 8: logged on failure, never rolls back or blocks the parent request.

    actor_type/metadata are passed explicitly only for the PlatformAdmin routes
    (a PlatformAdmin isn't a User row, so actor_id is null and its identity lives
    in metadata). When actor_type is omitted the row falls back to the original
    USER/SYSTEM inference from whether actor_id is present."""
    from apps.audit.models import AuditLog
    from apps.common.enums import AuditActorType

    resolved_actor_type = actor_type or (
        AuditActorType.SYSTEM if actor_id is None else AuditActorType.USER
    )
    AuditLog.objects.create(
        tenant_id=tenant_id,
        actor_id=actor_id,
        actor_type=resolved_actor_type,
        action=action,
        entity_type=entity_type,
        entity_id=str(entity_id),
        before=before,
        after=after,
        metadata=metadata,
    )


# Trivial single-command check -- there was previously zero visibility into whether
# the worker pool was keeping up, beyond noticing a task simply took longer to run.
@shared_task(name="apps.common.log_queue_depth", soft_time_limit=5, time_limit=10)
def log_queue_depth():
    """Logs the current length of Celery's default broker queue so a CloudWatch Logs
    metric filter (or equivalent) can alarm on a growing backlog. Reads the raw Redis
    list length directly via django-redis's connection helper -- the same Redis
    instance already backs CACHES and the Celery broker, so this adds no new
    dependency or connection, just one LLEN call."""
    from django_redis import get_redis_connection

    conn = get_redis_connection("default")
    depth = conn.llen("celery")  # Celery's default queue name, per config/celery.py
    logger.info("celery_queue_depth", queue="celery", depth=depth)
