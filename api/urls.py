from django.urls import include, path, re_path

from api import views

api_v1_patterns = [
    path('auth/login/', views.auth_login, name='auth_login'),
    path('auth/logout/', views.auth_logout, name='auth_logout'),
    path('me/', views.me, name='me'),
    path('me/devices/', views.devices, name='devices'),
    path('me/devices/<uuid:device_id>/', views.device_detail, name='device_detail'),
    path('me/bots/', views.bots, name='bots'),
    path('me/bots/<int:bot_id>/', views.bot_detail, name='bot_detail'),
    path(
        'me/bots/<int:bot_id>/rotate-key/',
        views.bot_rotate_key,
        name='bot_rotate_key',
    ),
    path('users/', views.users, name='users'),
    path('conversations/', views.conversations, name='conversations'),
    path('messages/', views.messages_create, name='messages_create'),
    path('messages/sync/', views.messages_sync, name='messages_sync'),
    path('messages/history/', views.messages_history, name='messages_history'),
    path(
        'messages/<uuid:message_id>/',
        views.message_detail,
        name='message_detail',
    ),
    path(
        'attachments/<uuid:message_id>/',
        views.attachment_detail,
        name='attachment_detail',
    ),
    path(
        'notifications/poll/',
        views.notifications_poll,
        name='notifications_poll',
    ),
    path(
        'notifications/read-all/',
        views.notifications_read_all,
        name='notifications_read_all',
    ),
    path('groups/', views.groups, name='groups'),
    path('groups/<uuid:group_id>/', views.group_detail, name='group_detail'),
    path(
        'groups/<uuid:group_id>/avatar/',
        views.group_avatar,
        name='group_avatar',
    ),
    path(
        'groups/<uuid:group_id>/members/',
        views.group_members,
        name='group_members',
    ),
    path(
        'groups/<uuid:group_id>/members/add/',
        views.group_members_add,
        name='group_members_add',
    ),
    path(
        'groups/<uuid:group_id>/members/<int:user_id>/',
        views.group_member_detail,
        name='group_member_detail',
    ),
    path('channels/', views.channels, name='channels'),
    path(
        'channels/<uuid:channel_id>/',
        views.channel_detail,
        name='channel_detail',
    ),
    path(
        'channels/<uuid:channel_id>/avatar/',
        views.channel_avatar,
        name='channel_avatar',
    ),
    path(
        'channels/<uuid:channel_id>/members/',
        views.channel_members,
        name='channel_members',
    ),
    path(
        'channels/<uuid:channel_id>/join/',
        views.channel_join,
        name='channel_join',
    ),
    path(
        'channels/<uuid:channel_id>/leave/',
        views.channel_leave,
        name='channel_leave',
    ),
    path(
        'channels/<uuid:channel_id>/invite/regenerate/',
        views.channel_regenerate_invite,
        name='channel_regenerate_invite',
    ),
    path(
        'channels/<uuid:channel_id>/posts/',
        views.channel_posts_create,
        name='channel_posts_create',
    ),
    path(
        'channels/invites/<uuid:token>/join/',
        views.channel_join_by_invite,
        name='channel_join_by_invite',
    ),
    re_path(r'^.*$', views.api_not_found, name='api_not_found'),
]

openapi_v1_patterns = [
    path('me/', views.openapi_me, name='me'),
    path('users/', views.openapi_users, name='users'),
    path('conversations/', views.openapi_conversations, name='conversations'),
    path('messages/', views.openapi_messages_create, name='messages_create'),
    path('messages/sync/', views.openapi_messages_sync, name='messages_sync'),
    path(
        'messages/history/',
        views.openapi_messages_history,
        name='messages_history',
    ),
    path(
        'messages/<uuid:message_id>/',
        views.openapi_message_detail,
        name='message_detail',
    ),
    path(
        'attachments/<uuid:message_id>/',
        views.openapi_attachment_detail,
        name='attachment_detail',
    ),
    path(
        'notifications/poll/',
        views.openapi_notifications_poll,
        name='notifications_poll',
    ),
    path(
        'notifications/read-all/',
        views.openapi_notifications_read_all,
        name='notifications_read_all',
    ),
    path(
        'channels/<uuid:channel_id>/posts/',
        views.openapi_channel_posts_create,
        name='channel_posts_create',
    ),
    re_path(r'^.*$', views.api_not_found, name='api_not_found'),
]

urlpatterns = [
    path('api/v1/', include((api_v1_patterns, 'api_v1'))),
    path('openapi/v1/', include((openapi_v1_patterns, 'openapi_v1'))),
]
