from django.utils import timezone


def api_datetime(value) -> str | None:
    """The one way a datetime leaves the API: ISO 8601 in India time (+05:30), as
    docs/api/api-spec.md requires. Values read from the database are in UTC, and
    clients take the calendar date from this string, so a bare .isoformat() would
    show the previous day for anything between 00:00 and 05:30."""
    return timezone.localtime(value).isoformat() if value else None
