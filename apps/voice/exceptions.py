"""Typed exceptions for the voice WebSocket relay -- gives the consumer/Sarvam
client something more specific to catch than bare `except Exception`, matching
the rest of this project's apps.common.exceptions style (typed, not stringly-typed)."""


class VoiceWsError(Exception):
    """Base class for every error this app raises."""


class SarvamNotConfiguredError(VoiceWsError):
    """Raised when SARVAM_API_KEY is empty -- mirrors apps.tasks.ai_extract's
    "documented AI-unavailable" pattern: a missing key is a configuration state
    to handle cleanly, not a crash."""


class SarvamConnectionError(VoiceWsError):
    """The outbound WebSocket to Sarvam could not be opened or dropped and all
    reconnect attempts were exhausted."""
