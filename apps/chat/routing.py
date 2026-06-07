from django.urls import re_path
from . import consumers

websocket_urlpatterns = [
    # Chat messages for conversations
    re_path(r"ws/chat/(?P<user_id>\d+)/$", consumers.ChatConsumer.as_asgi()),
    re_path(r"ws/chat/inbox/$", consumers.InboxConsumer.as_asgi()),

    # Presence (online users)
    re_path(r'ws/chat/presence/$', consumers.PresenceConsumer.as_asgi()),
    re_path(r"ws/presence/$", consumers.PresenceNewConsumer.as_asgi()),

    re_path(r'ws/notifications/$', consumers.NotificationConsumer.as_asgi()),
    re_path(r'ws/typing/(?P<room_name>\w+)/$', consumers.TypingConsumer.as_asgi()),
    re_path(r"ws/friends/$", consumers.FriendConsumer.as_asgi()),
]