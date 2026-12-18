from django.urls import path
from users import views

urlpatterns = [
    path('auth/', views.auth_view, name='auth'),
    path('banned/', views.banned_page, name='banned'),
    path('logout/', views.logout_view, name='logout'),
    path('profile/', views.profile_view, name='profile'),
    path('profile/api-key/', views.api_key_view, name='api_key'),
    path('api/me/', views.api_me, name='api_me'),
    path('profile/change-username/', views.change_username, name='change_username'),
    path('profile/change-password/', views.change_password, name='change_password'),
    path('profile/password-done/', views.password_done, name='password_done'),
    path('users/', views.users_catalog, name='users_catalog'),
    path('users/<str:username>/', views.public_profile, name='public_profile'),

    path('notifications/', views.notification_list, name='notifications'),
    path('notifications/read-all/', views.mark_all_read, name='notifications_read_all'),
    path('notifications/poll/', views.notification_poll, name='notifications_poll'),
    path('notifications/<uuid:notification_id>/', views.open_notification, name='notification_open'),

]
