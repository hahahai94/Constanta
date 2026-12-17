from django.urls import path

from chat.consumers import (
    ChannelChatConsumer,
    DirectChatConsumer,
    GroupChatConsumer,
)

websocket_urlpatterns = [
    path(
        'ws/chat/direct/<int:user_id>/',
        DirectChatConsumer.as_asgi(),
        name='ws_direct_chat',
    ),
    path(
        'ws/chat/group/<uuid:group_id>/',
        GroupChatConsumer.as_asgi(),
        name='ws_group_chat',
    ),
    path(
        'ws/chat/channel/<uuid:channel_id>/',
        ChannelChatConsumer.as_asgi(),
        name='ws_channel_chat',
    ),
]
