from structlog.testing import capture_logs

from apps.common.tasks import log_queue_depth


class TestQueueDepthTask:
    """Regression test for the previously-nonexistent Celery queue-depth visibility --
    a CloudWatch Logs metric filter (or equivalent) alarms off this log line."""

    def test_logs_queue_depth_from_redis_llen(self, monkeypatch):
        class _FakeRedisConnection:
            def llen(self, key):
                assert key == "celery"
                return 7

        monkeypatch.setattr(
            "django_redis.get_redis_connection", lambda alias: _FakeRedisConnection(),
        )

        with capture_logs() as cap:
            log_queue_depth.delay()

        depth_events = [e for e in cap if e["event"] == "celery_queue_depth"]
        assert len(depth_events) == 1
        assert depth_events[0]["depth"] == 7
        assert depth_events[0]["queue"] == "celery"
