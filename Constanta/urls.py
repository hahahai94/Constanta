import os
from django.contrib import admin
from django.urls import path, include
from django.conf import settings
from django.conf.urls.static import static
from django.contrib.sitemaps.views import sitemap
from django.urls import re_path
from api import views as api_views
from api import internal_views as internal_api_views
from Constanta.views import (
    media_file,
    robots_txt,
    llms_txt,
    offline_page,
    service_worker,
    StaticViewSitemap,
)
from django.contrib.auth.views import LoginView
from users.ratelimit.admin_login import admin_login_rate_limit

sitemaps = {
    'static': StaticViewSitemap,
}

urlpatterns = [
    path('robots.txt', robots_txt, name='robots_txt'),
    path('llms.txt', llms_txt, name='llms_txt'),
    path('sw.js', service_worker, name='service_worker'),
    path('offline/', offline_page, name='offline_page'),
    path('sitemap.xml', sitemap, {'sitemaps': sitemaps}, name='sitemap_xml'),
    path(os.environ.get('ADMIN_URL', 'admin/'), include([
        path('login/', admin_login_rate_limit(LoginView.as_view(template_name='admin/login.html')), name='login'),
        path('', admin.site.urls),
    ])),
    path(f'{settings.MEDIA_URL.strip("/")}/<path:path>', media_file, name='media_file'),
    path('internal/ws-auth/', internal_api_views.ws_auth, name='internal_ws_auth'),
    path('', include('users.urls')),
    path('', include('api.urls')),
    re_path(r'^api/v1/?$', api_views.api_not_found, name='api_root_not_found'),
    re_path(r'^openapi/v1/?$', api_views.api_not_found, name='openapi_root_not_found'),
    path('', include('chat.urls')),
    path('tasks/', include('tasks.urls')),
]

if settings.DEBUG:
    urlpatterns += static(settings.STATIC_URL, document_root=settings.STATIC_ROOT)
