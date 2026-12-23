"""Проверки интерфейса чата.

Покрывают четыре изменения: на экране короткое окно истории и прокрутка к
последнему сообщению, в списке чатов под ником появляется описание вложения,
изображения открываются в полный экран и скачиваются, а превью в списке
обновляется без перезагрузки страницы.
"""

import json
from datetime import timedelta
from pathlib import Path

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import TestCase
from django.utils import timezone
from django.urls import reverse

from chat.models import Group, GroupMember, Message
from chat.tests.factories import fake_upload, image_upload

User = get_user_model()


class MessagePreviewTextTests(TestCase):
    def setUp(self):
        self.sender = User.objects.create_user(username='prev_sender', password='123')
        self.receiver = User.objects.create_user(username='prev_receiver', password='456')

    def _message(self, **kwargs):
        return Message.objects.create(
            sender=self.sender, receiver=self.receiver, **kwargs)

    def test_text(self):
        self.assertEqual(self._message(content='привет').preview_text, 'привет')

    def test_image(self):
        message = self._message(
            attachment=image_upload('photo.png'), attachment_type='image')
        self.assertEqual(message.preview_text, 'Фото')

    def test_voice(self):
        message = self._message(
            attachment=fake_upload('voice.ogg', b'OggSdata', 'audio/ogg'),
            attachment_type='voice')
        self.assertEqual(message.preview_text, 'Голосовое сообщение')

    def test_file_keeps_the_original_name(self):
        message = self._message(
            attachment=fake_upload('doc.pdf', b'%PDF-1.4', 'application/pdf'),
            attachment_type='file')
        self.assertEqual(message.preview_text, 'doc.pdf')

    def test_without_content_or_attachment(self):
        self.assertEqual(self._message(content='').preview_text, '')


class WholeConversationTests(TestCase):
    """Длиннее окна история не рисуется целиком: сверху есть «Загрузить ещё»."""

    def setUp(self):
        self.user = User.objects.create_user(username='whole_user', password='123')
        self.peer = User.objects.create_user(username='whole_peer', password='456')
        self.client.login(username='whole_user', password='123')

    def test_all_private_messages_are_rendered(self):
        for index in range(35):
            Message.objects.create(
                sender=self.peer, receiver=self.user, content=f'сообщение {index}')

        response = self.client.get(reverse('main'), {'user_id': self.peer.id})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.context['messages']), 30)
        self.assertContains(response, 'сообщение 34')
        self.assertNotContains(response, 'сообщение 0')
        self.assertContains(response, 'Загрузить ещё')

    def test_all_group_messages_are_rendered(self):
        group = Group.objects.create(name='WholeGroup', owner=self.user)
        GroupMember.objects.create(group=group, user=self.user, role='owner')
        for index in range(35):
            Message.objects.create(sender=self.user, group=group, content=f'группа {index}')

        response = self.client.get(reverse('group_chat', args=[group.id]))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.context['messages']), 30)
        self.assertContains(response, 'группа 34')
        self.assertNotContains(response, 'группа 0')
        self.assertContains(response, 'Загрузить ещё')

    def test_private_chat_script_is_loaded_once(self):
        response = self.client.get(reverse('main'), {'user_id': self.peer.id})
        self.assertEqual(
            response.content.decode().count('js/chat-private.js'), 1)

    def test_invalid_user_id_does_not_crash(self):
        response = self.client.get(reverse('main'), {'user_id': 'not-a-number'})
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.url, reverse('main'))

    def test_sidebar_shows_attachment_placeholder(self):
        Message.objects.create(
            sender=self.peer, receiver=self.user,
            attachment=image_upload('photo.png'), attachment_type='image')

        response = self.client.get(reverse('main'), {'user_id': self.peer.id})
        self.assertContains(response, 'Фото')


class BoundedHistoryTests(TestCase):
    """На экране короткое окно, остальное — по кнопке «Загрузить ещё»."""

    def setUp(self):
        self.user = User.objects.create_user(username='history_user', password='123')
        self.peer = User.objects.create_user(username='history_peer', password='456')
        self.client.login(username='history_user', password='123')

    def test_private_history_is_limited_and_loads_earlier(self):
        from chat.utils.history import MESSAGES_PER_PAGE
        total = MESSAGES_PER_PAGE + 5
        Message.objects.bulk_create([
            Message(sender=self.peer, receiver=self.user, content=f'msg-{i:03d}')
            for i in range(total)
        ])

        response = self.client.get(reverse('main'), {'user_id': self.peer.id})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.context['messages']), MESSAGES_PER_PAGE)
        self.assertContains(response, f'msg-{total - 1:03d}')
        self.assertNotContains(response, 'msg-000')
        self.assertTrue(response.context['has_earlier'])

        ajax = self.client.get(
            response.context['earlier_url'],
            HTTP_X_REQUESTED_WITH='XMLHttpRequest',
        )
        self.assertEqual(ajax.status_code, 200)
        data = ajax.json()
        self.assertFalse(data['has_earlier'])
        self.assertNotIn('html', data)
        self.assertIn('msg-000', [m['content'] for m in data['messages']])

    def test_private_window_keeps_the_newer_direction(self):
        from chat.utils.history import MESSAGES_PER_PAGE
        old = timezone.now() - timedelta(hours=2)
        Message.objects.create(
            sender=self.user, receiver=self.peer, content='old-out')
        Message.objects.filter(content='old-out').update(created_at=old)
        base = timezone.now()
        for index in range(MESSAGES_PER_PAGE):
            message = Message.objects.create(
                sender=self.peer, receiver=self.user, content=f'new-{index:02d}')
            Message.objects.filter(id=message.id).update(
                created_at=base + timedelta(seconds=index))

        response = self.client.get(reverse('main'), {'user_id': self.peer.id})
        self.assertEqual(len(response.context['messages']), MESSAGES_PER_PAGE)
        self.assertNotContains(response, 'old-out')
        self.assertContains(response, f'new-{MESSAGES_PER_PAGE - 1:02d}')

    def test_group_history_is_limited_and_loads_earlier(self):
        from chat.utils.history import MESSAGES_PER_PAGE
        total = MESSAGES_PER_PAGE + 5
        group = Group.objects.create(name='HistoryGroup', owner=self.user)
        GroupMember.objects.create(group=group, user=self.user, role='owner')
        Message.objects.bulk_create([
            Message(sender=self.user, group=group, content=f'group-{i:03d}')
            for i in range(total)
        ])

        response = self.client.get(reverse('group_chat', args=[group.id]))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.context['messages']), MESSAGES_PER_PAGE)
        self.assertContains(response, f'group-{total - 1:03d}')
        self.assertNotContains(response, 'group-000')
        self.assertTrue(response.context['has_earlier'])

        ajax = self.client.get(
            response.context['earlier_url'],
            HTTP_X_REQUESTED_WITH='XMLHttpRequest',
        )
        data = ajax.json()
        self.assertFalse(data['has_earlier'])
        self.assertNotIn('html', data)
        self.assertIn('group-000', [m['content'] for m in data['messages']])


class MobileLayoutTests(TestCase):
    """Мобильная вёрстка: список чатов и чат — отдельные экраны.

    В открытом чате вместо бургера списка стоит кнопка «назад»: сам список
    на телефоне — самостоятельный экран, а не выдвижной ящик.
    """

    def setUp(self):
        self.user = User.objects.create_user(username='mobile_user', password='123')
        self.peer = User.objects.create_user(username='mobile_peer', password='456')
        self.client.login(username='mobile_user', password='123')

    def test_private_chat_has_back_link(self):
        response = self.client.get(reverse('main'), {'user_id': self.peer.id})
        self.assertContains(response, 'class="sidebar"')
        self.assertContains(response, 'id="sidebar-overlay"')
        self.assertContains(response, 'class="mobile-back-btn"')
        self.assertNotContains(response, 'id="mobile-menu-btn"')
        self.assertContains(response, 'class="chat-wrapper"')

    def test_chat_list_is_its_own_screen(self):
        response = self.client.get(reverse('main'))
        self.assertContains(response, 'no-active-chat')
        self.assertContains(response, 'class="mobile-tabbar"')
        self.assertContains(response, 'has-mobile-tabs')

    def test_open_chat_has_no_bottom_tabs(self):
        response = self.client.get(reverse('main'), {'user_id': self.peer.id})
        self.assertNotContains(response, 'class="mobile-tabbar"')
        self.assertNotContains(response, 'has-mobile-tabs')

    def test_group_chat_has_drawer_markup(self):
        group = Group.objects.create(name='MobileGroup', owner=self.user)
        GroupMember.objects.create(group=group, user=self.user, role='owner')

        response = self.client.get(reverse('group_chat', args=[group.id]))
        self.assertContains(response, 'class="sidebar"')
        self.assertContains(response, 'id="sidebar-overlay"')
        self.assertContains(response, 'id="mobile-menu-btn"')
        self.assertContains(response, 'class="mobile-back-btn"')
        self.assertContains(response, 'class="chat-wrapper"')

    def test_no_hardcoded_sidebar_width(self):
        """Ширина задаётся классом, иначе мобильные правила не применяются."""
        response = self.client.get(reverse('main'), {'user_id': self.peer.id})
        self.assertNotContains(response, 'width: 350px')

    def test_stylesheet_has_mobile_breakpoint(self):
        css = (Path(settings.BASE_DIR) / 'static' / 'css' / 'style.css').read_text(
            encoding='utf-8')
        self.assertIn('@media (max-width: 768px)', css)
        self.assertIn('.sidebar.show', css)
        self.assertIn('.sidebar-overlay.show', css)

    def test_mobile_tabbar_sections_and_more_sheet(self):
        response = self.client.get(reverse('main'))
        for name in ('groups', 'channel_list', 'users_catalog', 'task_lists',
                     'notifications', 'profile'):
            with self.subTest(name=name):
                self.assertContains(response, f'href="{reverse(name)}"')
        self.assertContains(response, 'data-bs-target="#mobile-more"')
        self.assertContains(response, 'data-theme-toggle')
        for badge in ('chat', 'group', 'channel', 'notification'):
            with self.subTest(badge=badge):
                self.assertContains(response, f'data-badge="{badge}"')

    def test_chat_composer_has_textarea_and_jump_button(self):
        response = self.client.get(reverse('main'), {'user_id': self.peer.id})
        self.assertContains(response, '<textarea name="content" id="message-input"')
        self.assertContains(response, 'enterkeyhint="send"')
        self.assertContains(response, 'id="jump-to-bottom"')

    def test_other_static_screens_have_mobile_classes(self):
        for name, css_class in (
            ('groups', 'groups-page'),
            ('channel_list', 'channels-page'),
            ('users_catalog', 'people-page'),
        ):
            with self.subTest(name=name):
                response = self.client.get(reverse(name))
                self.assertContains(response, css_class)


class MobileAssetsTests(TestCase):
    def test_manifest_icons_are_real_pngs(self):
        static_dir = Path(settings.BASE_DIR) / 'static'
        manifest = json.loads((static_dir / 'manifest.json').read_text(encoding='utf-8'))
        sizes = {icon.get('sizes') for icon in manifest['icons']}
        self.assertTrue({'192x192', '512x512'} <= sizes)
        for icon in manifest['icons']:
            with self.subTest(src=icon.get('src')):
                rel = icon['src'].removeprefix('/static/')
                path = static_dir / rel
                self.assertTrue(path.is_file(), path)
                self.assertEqual(path.read_bytes()[:8], b'\x89PNG\r\n\x1a\n')

    def test_manifest_has_root_scope_and_id(self):
        static_dir = Path(settings.BASE_DIR) / 'static'
        manifest = json.loads((static_dir / 'manifest.json').read_text(encoding='utf-8'))
        self.assertEqual(manifest.get('id'), '/')
        self.assertEqual(manifest.get('scope'), '/')
        self.assertEqual(manifest.get('start_url'), '/')
        self.assertEqual(manifest.get('display'), 'standalone')
        self.assertTrue(manifest['start_url'].startswith(manifest['scope']))

    def test_service_worker_served_from_root_with_scope_header(self):
        response = self.client.get('/sw.js')
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response['Content-Type'].startswith('application/javascript'))
        self.assertEqual(response['Service-Worker-Allowed'], '/')
        self.assertEqual(response['Cache-Control'], 'no-cache')
        self.assertEqual(response['X-Content-Type-Options'], 'nosniff')
        source = (Path(settings.BASE_DIR) / 'static' / 'sw.js').read_text(encoding='utf-8')
        self.assertEqual(response.content.decode('utf-8'), source)
        for marker in (
            "'/api/'", "'/openapi/'", "'/ws/'", "'/media/'",
            "OFFLINE_URL = '/offline/'",
            "request.mode === 'navigate'",
            'caches.open', 'caches.delete', 'event.respondWith',
        ):
            with self.subTest(marker=marker):
                self.assertIn(marker, source)
        self.assertEqual(self.client.post('/sw.js').status_code, 405)

    def test_service_worker_registered_with_root_scope(self):
        app_js = (
            Path(settings.BASE_DIR) / 'static' / 'js' / 'app.js'
        ).read_text(encoding='utf-8')
        self.assertIn("navigator.serviceWorker.register('/sw.js', { scope: '/' })", app_js)
        self.assertIn("'serviceWorker' in navigator", app_js)
        self.assertIn('window.isSecureContext', app_js)

    def test_offline_page_is_public_and_self_contained(self):
        response = self.client.get('/offline/')
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response['Content-Type'].startswith('text/html'))
        self.assertEqual(response['Cache-Control'], 'no-cache')
        self.assertContains(response, 'Нет соединения')
        self.assertContains(response, '<a href="/">Повторить</a>')
        self.assertNotContains(response, 'cdn.jsdelivr.net')
        self.assertNotContains(response, '<script')

    def test_base_template_has_mobile_web_app_meta(self):
        response = self.client.get('/auth/')
        for markup in (
            '<meta name="apple-mobile-web-app-capable" content="yes">',
            '<meta name="mobile-web-app-capable" content="yes">',
            '<meta name="apple-mobile-web-app-status-bar-style" content="default">',
            '<meta name="apple-mobile-web-app-title" content="Constanta">',
            'rel="manifest"',
        ):
            with self.subTest(markup=markup):
                self.assertContains(response, markup)
        csp = response['Content-Security-Policy']
        self.assertIn("worker-src 'self'", csp)

    def test_polling_is_adaptive_and_pauses_when_hidden(self):
        js_dir = Path(settings.BASE_DIR) / 'static' / 'js'
        messages = (js_dir / 'chat-messages.js').read_text(encoding='utf-8')
        channel = (js_dir / 'channel.js').read_text(encoding='utf-8')
        notifications = (js_dir / 'notifications.js').read_text(encoding='utf-8')
        for name, source in (('chat', messages), ('channel', channel)):
            with self.subTest(script=name):
                self.assertIn('POLL_SOCKET_MS = 5000', source)
                self.assertIn('POLL_FALLBACK_MS = 2000', source)
                self.assertIn('POLL_MAX_RETRY_MS = 30000', source)
                self.assertIn("document.addEventListener('visibilitychange'", source)
                self.assertNotIn('}, 1000);', source)
        self.assertIn('POLL_INTERVAL_MS = 8000', notifications)
        self.assertIn('document.hidden', notifications)
        self.assertNotIn('setInterval(pollNotifications, 4000)', notifications)
        self.assertIn("window.addEventListener('pageshow'", notifications)
        self.assertIn('event.persisted', notifications)
        self.assertIn('refreshChatList();', notifications)


class ImageViewerTests(TestCase):
    """П-…: изображение открывается в полный экран и скачивается."""

    def setUp(self):
        self.user = User.objects.create_user(username='viewer_user', password='123')
        self.peer = User.objects.create_user(username='viewer_peer', password='456')
        self.client.login(username='viewer_user', password='123')
        self.message = Message.objects.create(
            sender=self.peer, receiver=self.user,
            attachment=image_upload('photo.png'), attachment_type='image')

    def test_image_has_viewer_and_download_attributes(self):
        response = self.client.get(reverse('main'), {'user_id': self.peer.id})
        self.assertContains(response, 'data-image-viewer')
        self.assertContains(
            response,
            f'data-image-download="{reverse("download_attachment", args=[self.message.id])}"',
        )
        self.assertContains(response, 'data-image-name="photo.png"')
        download = reverse('download_attachment', args=[self.message.id])
        self.assertContains(response, f'{download}?inline=1&amp;thumb=1')
        self.assertContains(response, f'data-image-viewer="{download}?inline=1"')

    def test_viewer_overlay_exists_on_every_page(self):
        for url in ('/auth/', reverse('profile')):
            with self.subTest(url=url):
                self.assertContains(self.client.get(url), 'id="image-viewer"')

    def test_download_endpoint_serves_the_file_as_attachment(self):
        response = self.client.get(
            reverse('download_attachment', args=[self.message.id]))
        self.assertEqual(response.status_code, 200)
        self.assertIn('attachment;', response['Content-Disposition'])


class SendResponsePreviewTests(TestCase):
    """Превью для списка чатов приходит вместе с ответом на отправку."""

    def setUp(self):
        # счётчик rate-limit общий для процесса: сбрасываем, чтобы тесты
        # не зависели от порядка выполнения
        cache.clear()
        self.sender = User.objects.create_user(username='send_prev_a', password='123')
        self.receiver = User.objects.create_user(username='send_prev_b', password='456')
        self.client.login(username='send_prev_a', password='123')

    def test_send_returns_preview_and_peer_id(self):
        response = self.client.post('/api/send/', {
            'user_id': self.receiver.id, 'content': 'текст для превью',
        })
        data = json.loads(response.content)
        self.assertEqual(data['status'], 'ok')
        self.assertEqual(data['preview'], 'текст для превью')
        self.assertEqual(data['peer_id'], self.receiver.id)

    def test_send_image_returns_placeholder_preview(self):
        response = self.client.post('/api/send/', {
            'user_id': self.receiver.id, 'content': '',
            'attachment': image_upload('photo.png'),
        })
        data = json.loads(response.content)
        self.assertEqual(data['status'], 'ok')
        self.assertEqual(data['preview'], 'Фото')

    def test_poll_returns_preview_and_peer_id(self):
        Message.objects.create(
            sender=self.receiver, receiver=self.sender, content='входящее')
        response = self.client.get('/api/poll/', {'user_id': self.receiver.id})
        data = json.loads(response.content)
        self.assertEqual(data['count'], 1)
        self.assertEqual(data['preview'], 'входящее')
        self.assertEqual(data['peer_id'], self.receiver.id)


class DialogPanelTests(TestCase):
    """Справа от переписки видна колонка свойств, без неё пустой экран."""

    def setUp(self):
        self.user = User.objects.create_user(username='panel_user', password='123')
        self.peer = User.objects.create_user(
            username='panel_peer', password='456', nick='PanelPeer', bio='любит чай')
        self.client.login(username='panel_user', password='123')

    def test_private_chat_shows_peer_facts(self):
        response = self.client.get(reverse('main'), {'user_id': self.peer.id})
        self.assertContains(response, 'id="dialog-panel"')
        self.assertContains(response, 'id="dialog-panel-btn"')
        self.assertContains(response, 'PanelPeer')
        self.assertContains(response, '@panel_peer')
        self.assertContains(response, 'любит чай')
        self.assertContains(response, 'Личный диалог')
        self.assertContains(response, reverse('public_profile', args=[self.peer.username]))

    def test_private_bio_is_escaped(self):
        self.peer.bio = '<b>секрет</b>'
        self.peer.save(update_fields=['bio'])
        response = self.client.get(reverse('main'), {'user_id': self.peer.id})
        self.assertNotContains(response, '<b>секрет</b>')
        self.assertContains(response, '&lt;b&gt;секрет&lt;/b&gt;')

    def test_empty_screen_has_no_panel(self):
        response = self.client.get(reverse('main'))
        self.assertNotContains(response, 'id="dialog-panel"')

    def test_group_chat_shows_description_and_members(self):
        group = Group.objects.create(
            name='Свойства', owner=self.user, description='пятничный чат')
        GroupMember.objects.create(group=group, user=self.user, role='owner')
        GroupMember.objects.create(group=group, user=self.peer, role='member')
        response = self.client.get(reverse('group_chat', args=[group.id]))
        self.assertContains(response, 'id="dialog-panel"')
        self.assertContains(response, 'пятничный чат')
        self.assertContains(response, 'Группа')
        self.assertContains(response, 'PanelPeer')
        self.assertContains(response, 'Владелец')

    def test_stylesheet_collapses_panel_on_narrow_screens(self):
        css = (Path(settings.BASE_DIR) / 'static' / 'css' / 'style.css').read_text(
            encoding='utf-8')
        self.assertIn('.dialog-panel', css)
        self.assertIn('@media (max-width: 1099px)', css)
        self.assertIn('.dialog-panel.show', css)
