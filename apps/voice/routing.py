from django.urls import re_path

from apps.voice.consumers import VoiceSTTConsumer

# Bare "/ws" -- matches the existing wire contract exactly (bolo-web's
# useVoice.ts connects to "<origin>/ws?lang=..."), so migrating this off Node
# is a routing change (nginx/ALB target) only, not a frontend code change.
websocket_urlpatterns = [
    re_path(r"^ws$", VoiceSTTConsumer.as_asgi()),
]
