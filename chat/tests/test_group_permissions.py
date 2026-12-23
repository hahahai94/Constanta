"""Тесты гранулярных прав администраторов групп и позиции времени в пузырях."""

import json
from pathlib import Path

from django.conf import settings
from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse

from chat.models import Group, GroupMember, Message
from chat.realtime import serialize_message_for_user
from chat.utils.group_permissions import (
    group_permissions_for_user,
    member_action_flags,
    normalize_permissions,
)

User = get_user_model()


class GroupPermissionHelpersTests(TestCase):
    def setUp(self):
        self.owner = User.objects.create_user(username='perm_owner', password='123')
        self.admin = User.objects.create_user(username='perm_admin', password='123')
        self.member = User.objects.create_user(username='perm_member', password='123')
        self.group = Group.objects.create(name='Perms', owner=self.owner)
        self.gm_owner = GroupMember.objects.create(
            group=self.group, user=self.owner, role='owner')
        self.gm_admin = GroupMember.objects.create(
            group=self.group, user=self.admin, role='admin',
            permissions=['delete_messages', 'remove_members'])
        self.gm_member = GroupMember.objects.create(
            group=self.group, user=self.member, role='member')

    def test_owner_has_every_permission(self):
        for key in GroupMember.PERMISSION_KEYS:
            self.assertTrue(self.gm_owner.has_perm(key))
        self.assertEqual(
            group_permissions_for_user(self.owner, self.group.id),
            set(GroupMember.PERMISSION_KEYS),
        )

    def test_admin_only_has_assigned_permissions(self):
        self.assertTrue(self.gm_admin.has_perm('delete_messages'))
        self.assertFalse(self.gm_admin.has_perm('edit_group'))
        self.assertFalse(self.gm_member.has_perm('delete_messages'))
        self.assertFalse(self.gm_member.has_perm('edit_group'))

    def test_normalize_permissions_validates_and_deduplicates(self):
        self.assertEqual(
            normalize_permissions(['edit_group', 'edit_group', 'add_members']),
            ['edit_group', 'add_members'],
        )
        with self.assertRaises(ValueError):
            normalize_permissions(['unknown_perm'])

    def test_member_action_flags_for_owner_and_limited_admin(self):
        target_admin = GroupMember.objects.create(
            group=self.group, user=User.objects.create_user(
                username='other_admin', password='123'),
            role='admin', permissions=['delete_messages', 'edit_group'])
        actor_perms = {'manage_roles', 'remove_members', 'mute_members'}
        flags_admin = member_action_flags(
            self.admin, self.group, actor_perms, self.gm_member)
        self.assertTrue(flags_admin['role'])
        self.assertTrue(flags_admin['mute'])
        self.assertTrue(flags_admin['remove'])
        # Права другого админа шире — ограниченный админ не может его менять.
        flags_wider = member_action_flags(
            self.admin, self.group, actor_perms, target_admin)
        self.assertFalse(flags_wider['role'])
        self.assertFalse(flags_wider['remove'])
        # Владелец может управлять другим админом.
        owner_flags = member_action_flags(
            self.owner, self.group, set(GroupMember.PERMISSION_KEYS), target_admin)
        self.assertTrue(owner_flags['role'])
        self.assertTrue(owner_flags['remove'])


class GroupPermissionApiTests(TestCase):
    def setUp(self):
        self.owner = User.objects.create_user(username='api_owner', password='123')
        self.admin = User.objects.create_user(username='api_admin', password='123')
        self.member = User.objects.create_user(username='api_member', password='123')
        self.other = User.objects.create_user(username='api_other', password='123')
        self.group = Group.objects.create(name='API Perms', owner=self.owner)
        GroupMember.objects.create(group=self.group, user=self.owner, role='owner')
        self.admin_gm = GroupMember.objects.create(
            group=self.group, user=self.admin, role='admin',
            permissions=list(GroupMember.PERMISSION_KEYS))
        self.member_gm = GroupMember.objects.create(
            group=self.group, user=self.member, role='member')

    def _post(self, url, payload, username):
        self.client.logout()
        self.client.login(username=username, password='123')
        return self.client.post(
            url, json.dumps(payload), content_type='application/json')

    def test_admin_with_edit_group_can_update_group(self):
        self.client.logout()
        self.client.login(username='api_admin', password='123')
        response = self.client.post(
            f'/groups/{self.group.id}/settings/', {'name': 'Admin Renamed'})
        self.assertEqual(response.status_code, 200)
        self.group.refresh_from_db()
        self.assertEqual(self.group.name, 'Admin Renamed')

    def test_admin_without_edit_group_cannot_update_group(self):
        self.admin_gm.permissions = ['delete_messages']
        self.admin_gm.save(update_fields=['permissions'])
        self.client.logout()
        self.client.login(username='api_admin', password='123')
        response = self.client.post(
            f'/groups/{self.group.id}/settings/', {'name': 'Hacked'})
        self.assertEqual(response.status_code, 403)
        self.group.refresh_from_db()
        self.assertEqual(self.group.name, 'API Perms')

    def test_add_member_requires_add_members_permission(self):
        self.admin_gm.permissions = ['add_members']
        self.admin_gm.save(update_fields=['permissions'])
        response = self._post(
            '/api/add-member/',
            {'group_id': str(self.group.id), 'username': 'api_other'},
            'api_admin')
        self.assertEqual(response.status_code, 200)
        self.assertTrue(GroupMember.objects.filter(
            group=self.group, user=self.other).exists())

        self.admin_gm.permissions = []
        self.admin_gm.save(update_fields=['permissions'])
        another = User.objects.create_user(username='api_other2', password='123')
        response = self._post(
            '/api/add-member/',
            {'group_id': str(self.group.id), 'username': another.username},
            'api_admin')
        self.assertEqual(response.status_code, 403)

    def test_remove_member_permission_and_admin_protection(self):
        target = User.objects.create_user(username='api_target', password='123')
        GroupMember.objects.create(group=self.group, user=target, role='member')
        self.admin_gm.permissions = []
        self.admin_gm.save(update_fields=['permissions'])
        response = self._post(
            '/api/remove-member/',
            {'group_id': str(self.group.id), 'user_id': target.id},
            'api_admin')
        self.assertEqual(response.status_code, 403)

        self.admin_gm.permissions = ['remove_members']
        self.admin_gm.save(update_fields=['permissions'])
        response = self._post(
            '/api/remove-member/',
            {'group_id': str(self.group.id), 'user_id': target.id},
            'api_admin')
        self.assertEqual(response.status_code, 200)
        self.assertFalse(GroupMember.objects.filter(
            group=self.group, user=target).exists())

        # Ограниченный админ не может удалить другого администратора,
        # а владелец может.
        other_admin = User.objects.create_user(
            username='api_second_admin', password='123')
        GroupMember.objects.create(
            group=self.group, user=other_admin, role='admin',
            permissions=['delete_messages'])
        response = self._post(
            '/api/remove-member/',
            {'group_id': str(self.group.id), 'user_id': other_admin.id},
            'api_admin')
        self.assertEqual(response.status_code, 403)
        response = self._post(
            '/api/remove-member/',
            {'group_id': str(self.group.id), 'user_id': other_admin.id},
            'api_owner')
        self.assertEqual(response.status_code, 200)

    def test_owner_promotes_with_selected_permissions(self):
        response = self._post(
            '/api/set-role/',
            {
                'group_id': str(self.group.id),
                'user_id': self.member.id,
                'role': 'admin',
                'permissions': ['delete_messages', 'edit_group'],
            },
            'api_owner')
        self.assertEqual(response.status_code, 200)
        self.member_gm.refresh_from_db()
        self.assertEqual(self.member_gm.role, 'admin')
        self.assertEqual(self.member_gm.permissions,
                         ['delete_messages', 'edit_group'])

    def test_admin_cannot_grant_permissions_he_does_not_have(self):
        self.admin_gm.permissions = ['manage_roles', 'delete_messages']
        self.admin_gm.save(update_fields=['permissions'])
        response = self._post(
            '/api/set-role/',
            {
                'group_id': str(self.group.id),
                'user_id': self.member.id,
                'role': 'admin',
                'permissions': ['delete_messages', 'edit_group'],
            },
            'api_admin')
        self.assertEqual(response.status_code, 403)
        self.member_gm.refresh_from_db()
        self.assertEqual(self.member_gm.role, 'member')

        response = self._post(
            '/api/set-role/',
            {
                'group_id': str(self.group.id),
                'user_id': self.member.id,
                'role': 'admin',
                'permissions': ['delete_messages'],
            },
            'api_admin')
        self.assertEqual(response.status_code, 200)
        self.member_gm.refresh_from_db()
        self.assertEqual(self.member_gm.permissions, ['delete_messages'])

    def test_admin_can_demote_only_narrower_admin(self):
        wide = User.objects.create_user(username='api_wide', password='123')
        narrow = User.objects.create_user(username='api_narrow', password='123')
        GroupMember.objects.create(
            group=self.group, user=wide, role='admin',
            permissions=['delete_messages', 'edit_group'])
        GroupMember.objects.create(
            group=self.group, user=narrow, role='admin',
            permissions=['delete_messages'])
        self.admin_gm.permissions = ['manage_roles', 'delete_messages']
        self.admin_gm.save(update_fields=['permissions'])

        response = self._post(
            '/api/set-role/',
            {'group_id': str(self.group.id), 'user_id': wide.id, 'role': 'member'},
            'api_admin')
        self.assertEqual(response.status_code, 403)
        response = self._post(
            '/api/set-role/',
            {'group_id': str(self.group.id), 'user_id': narrow.id, 'role': 'member'},
            'api_admin')
        self.assertEqual(response.status_code, 200)

    def test_admin_cannot_delete_owner_message(self):
        msg = Message.objects.create(
            sender=self.owner, group=self.group, content='сообщение владельца')
        self.admin_gm.permissions = list(GroupMember.PERMISSION_KEYS)
        self.admin_gm.save(update_fields=['permissions'])
        response = self._post(
            reverse('api_delete_message', args=[msg.id]), {}, 'api_admin')
        self.assertEqual(response.status_code, 403)
        msg.refresh_from_db()
        self.assertFalse(msg.is_deleted)

    def test_admin_deletes_member_message_with_delete_messages(self):
        msg = Message.objects.create(
            sender=self.member, group=self.group, content='сообщение участника')
        self.admin_gm.permissions = ['edit_group']
        self.admin_gm.save(update_fields=['permissions'])
        response = self._post(
            reverse('api_delete_message', args=[msg.id]), {}, 'api_admin')
        self.assertEqual(response.status_code, 403)

        self.admin_gm.permissions = ['delete_messages']
        self.admin_gm.save(update_fields=['permissions'])
        response = self._post(
            reverse('api_delete_message', args=[msg.id]), {}, 'api_admin')
        self.assertEqual(response.status_code, 200)
        msg.refresh_from_db()
        self.assertTrue(msg.is_deleted)

    def test_admin_deletes_other_admin_message_only_with_manage_roles(self):
        other_admin = User.objects.create_user(
            username='api_delete_admin', password='123')
        GroupMember.objects.create(
            group=self.group, user=other_admin, role='admin',
            permissions=['delete_messages'])
        msg = Message.objects.create(
            sender=other_admin, group=self.group, content='сообщение админа')

        self.admin_gm.permissions = ['delete_messages']
        self.admin_gm.save(update_fields=['permissions'])
        response = self._post(
            reverse('api_delete_message', args=[msg.id]), {}, 'api_admin')
        self.assertEqual(response.status_code, 403)

        self.admin_gm.permissions = ['delete_messages', 'manage_roles']
        self.admin_gm.save(update_fields=['permissions'])
        response = self._post(
            reverse('api_delete_message', args=[msg.id]), {}, 'api_admin')
        self.assertEqual(response.status_code, 200)
        msg.refresh_from_db()
        self.assertTrue(msg.is_deleted)

    def test_manage_roles_without_delete_messages_cannot_delete_admins(self):
        other_admin = User.objects.create_user(
            username='api_roles_only_admin', password='123')
        GroupMember.objects.create(
            group=self.group, user=other_admin, role='admin')
        msg = Message.objects.create(
            sender=other_admin, group=self.group, content='чужое админское')
        self.admin_gm.permissions = ['manage_roles']
        self.admin_gm.save(update_fields=['permissions'])
        response = self._post(
            reverse('api_delete_message', args=[msg.id]), {}, 'api_admin')
        self.assertEqual(response.status_code, 403)

    def test_owner_and_author_can_delete_messages(self):
        admin_msg = Message.objects.create(
            sender=self.admin, group=self.group, content='сообщение админа')
        response = self._post(
            reverse('api_delete_message', args=[admin_msg.id]), {}, 'api_owner')
        self.assertEqual(response.status_code, 200)

        member_msg = Message.objects.create(
            sender=self.member, group=self.group, content='своё сообщение')
        response = self._post(
            reverse('api_delete_message', args=[member_msg.id]), {}, 'api_member')
        self.assertEqual(response.status_code, 200)

        self.admin_gm.permissions = []
        self.admin_gm.save(update_fields=['permissions'])
        member_msg2 = Message.objects.create(
            sender=self.member, group=self.group, content='ещё своё')
        response = self._post(
            reverse('api_delete_message', args=[member_msg2.id]), {}, 'api_admin')
        self.assertEqual(response.status_code, 403)

    def test_manage_roles_cannot_unmute_by_changing_role(self):
        self.member_gm.role = 'muted'
        self.member_gm.permissions = []
        self.member_gm.save(update_fields=['role', 'permissions'])
        self.admin_gm.permissions = ['manage_roles']
        self.admin_gm.save(update_fields=['permissions'])

        response = self._post(
            '/api/set-role/',
            {
                'group_id': str(self.group.id),
                'user_id': self.member.id,
                'role': 'admin',
                'permissions': ['manage_roles'],
            },
            'api_admin',
        )
        self.assertEqual(response.status_code, 403)
        self.member_gm.refresh_from_db()
        self.assertEqual(self.member_gm.role, 'muted')
        self.assertEqual(self.member_gm.permissions, [])

        self.admin_gm.permissions = ['manage_roles', 'mute_members']
        self.admin_gm.save(update_fields=['permissions'])
        response = self._post(
            '/api/set-role/',
            {
                'group_id': str(self.group.id),
                'user_id': self.member.id,
                'role': 'admin',
                'permissions': ['manage_roles'],
            },
            'api_admin',
        )
        self.assertEqual(response.status_code, 200)
        self.member_gm.refresh_from_db()
        self.assertEqual(self.member_gm.role, 'admin')
        self.assertEqual(self.member_gm.permissions, ['manage_roles'])

        self.member_gm.role = 'muted'
        self.member_gm.permissions = []
        self.member_gm.save(update_fields=['role', 'permissions'])
        response = self._post(
            '/api/set-role/',
            {
                'group_id': str(self.group.id),
                'user_id': self.member.id,
                'role': 'admin',
            },
            'api_owner',
        )
        self.assertEqual(response.status_code, 200)
        self.member_gm.refresh_from_db()
        self.assertEqual(self.member_gm.role, 'admin')

    def test_mute_and_unmute_member(self):
        self.admin_gm.permissions = ['mute_members']
        self.admin_gm.save(update_fields=['permissions'])
        response = self._post(
            '/api/mute-member/',
            {'group_id': str(self.group.id), 'user_id': self.member.id,
             'muted': True},
            'api_admin')
        self.assertEqual(response.status_code, 200)
        self.member_gm.refresh_from_db()
        self.assertEqual(self.member_gm.role, 'muted')

        # Заблокированный не может отправлять сообщения.
        self.client.logout()
        self.client.login(username='api_member', password='123')
        response = self.client.post('/api/send/', {
            'group_id': str(self.group.id), 'content': 'не пройдёт'})
        self.assertEqual(response.status_code, 403)

        # Без права блокировки — отказ.
        self.admin_gm.permissions = []
        self.admin_gm.save(update_fields=['permissions'])
        response = self._post(
            '/api/mute-member/',
            {'group_id': str(self.group.id), 'user_id': self.member.id,
             'muted': False},
            'api_admin')
        self.assertEqual(response.status_code, 403)

        self.admin_gm.permissions = ['mute_members']
        self.admin_gm.save(update_fields=['permissions'])
        response = self._post(
            '/api/mute-member/',
            {'group_id': str(self.group.id), 'user_id': self.member.id,
             'muted': False},
            'api_admin')
        self.assertEqual(response.status_code, 200)
        self.member_gm.refresh_from_db()
        self.assertEqual(self.member_gm.role, 'member')

    def test_admin_cannot_mute_other_admin_or_owner(self):
        self.admin_gm.permissions = ['mute_members']
        self.admin_gm.save(update_fields=['permissions'])
        other_admin = User.objects.create_user(
            username='api_mute_admin', password='123')
        GroupMember.objects.create(
            group=self.group, user=other_admin, role='admin')
        response = self._post(
            '/api/mute-member/',
            {'group_id': str(self.group.id), 'user_id': other_admin.id,
             'muted': True},
            'api_admin')
        self.assertEqual(response.status_code, 403)
        response = self._post(
            '/api/mute-member/',
            {'group_id': str(self.group.id), 'user_id': self.owner.id,
             'muted': True},
            'api_admin')
        self.assertEqual(response.status_code, 400)


class GroupPermissionUiAndRealtimeTests(TestCase):
    def setUp(self):
        self.owner = User.objects.create_user(username='ui_owner', password='123')
        self.admin = User.objects.create_user(username='ui_admin', password='123')
        self.member = User.objects.create_user(username='ui_member', password='123')
        self.group = Group.objects.create(name='UI Perms', owner=self.owner)
        GroupMember.objects.create(group=self.group, user=self.owner, role='owner')
        self.admin_gm = GroupMember.objects.create(
            group=self.group, user=self.admin, role='admin',
            permissions=list(GroupMember.PERMISSION_KEYS))
        GroupMember.objects.create(group=self.group, user=self.member, role='member')
        self.owner_msg = Message.objects.create(
            sender=self.owner, group=self.group, content='сообщение владельца')
        self.member_msg = Message.objects.create(
            sender=self.member, group=self.group, content='сообщение участника')

    def test_owner_page_has_permissions_modal_and_controls(self):
        self.client.login(username='ui_owner', password='123')
        response = self.client.get(reverse('group_chat', args=[self.group.id]))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'id="permissionsModal"')
        self.assertContains(response, 'data-open-permissions=')
        self.assertContains(response, 'data-mute-member=')
        self.assertContains(response, 'data-remove-member=')
        self.assertContains(response, 'Выбрать все')

    def test_admin_with_permissions_sees_controls(self):
        self.client.login(username='ui_admin', password='123')
        response = self.client.get(reverse('group_chat', args=[self.group.id]))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'id="addModal"')
        self.assertContains(response, 'id="settingsModal"')
        self.assertContains(response, 'id="permissionsModal"')
        members_by_username = {
            m.user.username: m for m in response.context['members']
        }
        self.assertTrue(members_by_username['ui_member'].can_manage_role)
        self.assertTrue(members_by_username['ui_member'].can_remove)
        self.assertTrue(members_by_username['ui_owner'].can_manage_role is False)

    def test_admin_without_permissions_sees_no_admin_actions(self):
        self.admin_gm.permissions = []
        self.admin_gm.save(update_fields=['permissions'])
        self.client.login(username='ui_admin', password='123')
        response = self.client.get(reverse('group_chat', args=[self.group.id]))
        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, 'id="addModal"')
        self.assertNotContains(response, 'id="settingsModal"')
        self.assertNotContains(response, 'id="permissionsModal"')
        members_by_username = {
            m.user.username: m for m in response.context['members']
        }
        target = members_by_username['ui_member']
        self.assertFalse(target.can_manage_role)
        self.assertFalse(target.can_mute)
        self.assertFalse(target.can_remove)

    def test_regular_member_does_not_see_foreign_delete_button(self):
        self.client.login(username='ui_member', password='123')
        response = self.client.get(reverse('group_chat', args=[self.group.id]))
        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, f'data-delete-id="{self.owner_msg.id}"')
        self.assertNotContains(response, 'id="addModal"')

    def test_admin_with_delete_messages_deletes_member_but_not_owner_message(self):
        self.client.login(username='ui_admin', password='123')
        response = self.client.get(reverse('group_chat', args=[self.group.id]))
        self.assertContains(response, f'data-delete-id="{self.member_msg.id}"')
        self.assertNotContains(response, f'data-delete-id="{self.owner_msg.id}"')

    def test_poll_renders_delete_button_only_for_allowed_messages(self):
        self.client.login(username='ui_member', password='123')
        response = self.client.get('/api/poll/', {'group_id': str(self.group.id)})
        data = response.json()
        self.assertNotIn('html', data)
        by_id = {message['id']: message for message in data['messages']}
        self.assertFalse(by_id[str(self.owner_msg.id)]['can_delete'])

        self.admin_gm.permissions = ['delete_messages']
        self.admin_gm.save(update_fields=['permissions'])
        self.client.login(username='ui_admin', password='123')
        response = self.client.get('/api/poll/', {'group_id': str(self.group.id)})
        data = response.json()
        self.assertNotIn('html', data)
        by_id = {message['id']: message for message in data['messages']}
        self.assertTrue(by_id[str(self.member_msg.id)]['can_delete'])
        self.assertFalse(by_id[str(self.owner_msg.id)]['can_delete'])

    def test_websocket_render_respects_delete_rules(self):
        self.admin_gm.permissions = ['delete_messages']
        self.admin_gm.save(update_fields=['permissions'])
        admin = User.objects.get(id=self.admin.id)
        member = User.objects.get(id=self.member.id)
        self.assertTrue(
            serialize_message_for_user(self.member_msg, admin)['can_delete'])
        self.assertFalse(
            serialize_message_for_user(self.owner_msg, admin)['can_delete'])
        self.assertFalse(
            serialize_message_for_user(self.owner_msg, member)['can_delete'])


class MessageTimePositionTests(TestCase):
    def test_template_puts_time_before_actions_in_footer(self):
        item_html = (
            Path(settings.BASE_DIR) / 'templates' / 'parts' / 'message_item.html'
        ).read_text(encoding='utf-8')
        footer = item_html.split('<div class="message-footer">', 1)[1]
        self.assertLess(
            footer.index('class="message-time"'),
            footer.index('class="message-actions"'),
        )

    def test_css_spreads_time_left_and_actions_right(self):
        css = (
            Path(settings.BASE_DIR) / 'static' / 'css' / 'style.css'
        ).read_text(encoding='utf-8')
        footer_block = css.split('.message-footer {', 1)[1].split('}', 1)[0]
        self.assertIn('justify-content: space-between', footer_block)
        self.assertIn('.message-footer .message-time', css)
        self.assertIn('.message-footer .message-actions', css)

    def test_group_and_direct_messages_render_time_in_footer(self):
        owner = User.objects.create_user(username='time_owner', password='123')
        peer = User.objects.create_user(username='time_peer', password='123')
        group = Group.objects.create(name='Time Group', owner=owner)
        GroupMember.objects.create(group=group, user=owner, role='owner')
        direct = Message.objects.create(
            sender=peer, receiver=owner, content='личное')
        group_msg = Message.objects.create(
            sender=peer, group=group, content='групповое')
        self.client.login(username='time_owner', password='123')
        direct_response = self.client.get(reverse('main'), {'user_id': peer.id})
        group_response = self.client.get(reverse('group_chat', args=[group.id]))
        for response, msg in (
            (direct_response, direct), (group_response, group_msg)
        ):
            html = response.content.decode()
            self.assertIn(f'data-message-id="{msg.id}"', html)
            self.assertIn('class="message-time"', html)
            self.assertIn('class="message-actions"', html)
