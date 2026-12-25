"""
ASGI config for config project.

Serves two protocols: "http" is Django's normal request/response app (used
only by the separate "voice" process -- config.wsgi:application/Gunicorn is
still what serves the REST API in production, unchanged by any of this).
"websocket" is apps.voice's Sarvam speech-to-text relay -- the only WebSocket
traffic this project has. No AuthMiddlewareStack: that wraps Django's
session-cookie auth, which this project doesn't use for its API at all: voice
connections authenticate with the same JWT-cookie mechanism the REST API uses
(apps.auth.authentication.CookieJWTAuthentication), applied manually inside
apps.voice.authentication.authenticate_ws() rather than through a Channels
middleware built for a different auth system.

For more information on this file, see
https://docs.djangoproject.com/en/6.0/howto/deployment/asgi/
"""

import os

from django.core.asgi import get_asgi_application

os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'config.settings.dev')

# Must run before importing anything that touches Django models/apps (Channels
# routing imports apps.voice.consumers, which imports apps.users.repositories)
# -- get_asgi_application() is what populates Django's app registry.
django_asgi_app = get_asgi_application()

from channels.routing import ProtocolTypeRouter, URLRouter  # noqa: E402

from apps.voice.routing import websocket_urlpatterns  # noqa: E402

application = ProtocolTypeRouter({
    "http": django_asgi_app,
    "websocket": URLRouter(websocket_urlpatterns),
})
