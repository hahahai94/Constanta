from django.test import TestCase
from django.urls import reverse
from django.contrib.auth import get_user_model
from chat.models import Group, GroupMember, Message
import json

User = get_user_model()


class GroupTests(TestCase):
    def setUp(self):
        self.owner = User.objects.create_user(username='boss', password='123')
        self.member = User.objects.create_user(username='worker', password='123')
        self.client.login(username='boss', password='123')

    def test_create_group(self):
        response = self.client.post(reverse('create_group'), {
            'name': 'Test Group'
        })
        self.assertEqual(response.status_code, 302)
        self.assertTrue(Group.objects.filter(name='Test Group').exists())

    def test_create_group_rejects_empty_name(self):
        before = Group.objects.count()
        response = self.client.post(reverse('create_group'), {'name': '   '})
        self.assertEqual(response.status_code, 302)
        self.assertEqual(Group.objects.count(), before)

    def test_create_group_rejects_long_name(self):
        before = Group.objects.count()
        response = self.client.post(reverse('create_group'), {'name': 'x' * 101})
        self.assertEqual(response.status_code, 302)
        self.assertEqual(Group.objects.count(), before)

    def test_add_member(self):
        group = Group.objects.create(name='My Group', owner=self.owner)
        GroupMember.objects.create(group=group, user=self.owner, role='owner')
        response = self.client.post(reverse('add_member', args=[group.id]), {
            'username': 'worker'
        })
        self.assertEqual(response.status_code, 302)
        self.assertTrue(GroupMember.objects.filter(group=group, user=self.member).exists())

    def test_add_member_not_found(self):
        group = Group.objects.create(name='G', owner=self.owner)
        GroupMember.objects.create(group=group, user=self.owner, role='owner')
        response = self.client.post(reverse('add_member', args=[group.id]), {
            'username': 'nonexistent'
        })
        self.assertEqual(response.status_code, 302)
        self.assertFalse(GroupMember.objects.filter(group=group).count() > 1)

    def test_remove_member(self):
        group = Group.objects.create(name='My Group', owner=self.owner)
        GroupMember.objects.create(group=group, user=self.owner, role='owner')
        GroupMember.objects.create(group=group, user=self.member, role='member')
        response = self.client.post(reverse('remove_member', args=[group.id, self.member.id]))
        self.assertEqual(response.status_code, 302)
        self.assertFalse(GroupMember.objects.filter(group=group, user=self.member).exists())

    def test_member_cannot_kick(self):
        group = Group.objects.create(name='My Group', owner=self.owner)
        GroupMember.objects.create(group=group, user=self.owner, role='owner')
        GroupMember.objects.create(group=group, user=self.member, role='member')
        self.client.login(username='worker', password='123')
        response = self.client.post(reverse('remove_member', args=[group.id, self.owner.id]))
        self.assertTrue(GroupMember.objects.filter(group=group, user=self.owner).exists())

    def test_remove_member_owner_protected(self):
        group = Group.objects.create(name='G', owner=self.owner)
        GroupMember.objects.create(group=group, user=self.owner, role='owner')
        response = self.client.post(reverse('remove_member', args=[group.id, self.owner.id]))
        self.assertEqual(response.status_code, 302)

    def test_group_list(self):
        group = Group.objects.create(name='Visible', owner=self.owner)
        GroupMember.objects.create(group=group, user=self.owner, role='owner')
        response = self.client.get(reverse('groups'))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Visible')

    def test_group_chat_access(self):
        group = Group.objects.create(name='Chat Room', owner=self.owner)
        GroupMember.objects.create(group=group, user=self.owner, role='owner')
        response = self.client.get(reverse('group_chat', args=[group.id]))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'js/chat-group.js')
        self.assertContains(response, 'data-group-id')

    def test_add_member_dropdown_lists_only_non_members(self):
        group = Group.objects.create(name='Dropdown', owner=self.owner)
        GroupMember.objects.create(group=group, user=self.owner, role='owner')
        response = self.client.get(reverse('group_chat', args=[group.id]))
        self.assertContains(response, 'id="add-member-select"')
        self.assertContains(response, 'value="worker"')

        GroupMember.objects.create(group=group, user=self.member, role='member')
        response = self.client.get(reverse('group_chat', args=[group.id]))
        self.assertNotContains(response, 'value="worker"')

    def test_group_chat_denied(self):
        group = Group.objects.create(name='Private', owner=self.member)
        response = self.client.get(reverse('group_chat', args=[group.id]))
        self.assertEqual(response.status_code, 302)

    def test_edit_group(self):
        group = Group.objects.create(name='Old Name', owner=self.owner)
        response = self.client.post(reverse('edit_group', args=[group.id]), {
            'name': 'New Name', 'description': 'New desc'
        })
        self.assertEqual(response.status_code, 302)
        group.refresh_from_db()
        self.assertEqual(group.name, 'New Name')

    def test_edit_group_rejects_empty_name(self):
        group = Group.objects.create(name='Old Name', owner=self.owner)
        response = self.client.post(reverse('edit_group', args=[group.id]), {
            'name': '   '
        })
        self.assertEqual(response.status_code, 302)
        group.refresh_from_db()
        self.assertEqual(group.name, 'Old Name')

    def test_edit_group_rejects_long_name(self):
        group = Group.objects.create(name='Old Name', owner=self.owner)
        response = self.client.post(reverse('edit_group', args=[group.id]), {
            'name': 'x' * 101
        })
        self.assertEqual(response.status_code, 302)
        group.refresh_from_db()
        self.assertEqual(group.name, 'Old Name')

    def test_change_role(self):
        group = Group.objects.create(name='G', owner=self.owner)
        GroupMember.objects.create(group=group, user=self.owner, role='owner')
        GroupMember.objects.create(group=group, user=self.member, role='member')
        response = self.client.post(reverse('change_role', args=[group.id, self.member.id, 'admin']))
        self.assertEqual(response.status_code, 302)
        gm = GroupMember.objects.get(group=group, user=self.member)
        self.assertEqual(gm.role, 'admin')

    def test_remove_member_rejects_get(self):
        """П-9: удаление участника через GET больше не работает."""
        group = Group.objects.create(name='G', owner=self.owner)
        GroupMember.objects.create(group=group, user=self.owner, role='owner')
        GroupMember.objects.create(group=group, user=self.member, role='member')
        response = self.client.get(reverse('remove_member', args=[group.id, self.member.id]))
        self.assertEqual(response.status_code, 405)
        self.assertTrue(GroupMember.objects.filter(group=group, user=self.member).exists())

    def test_change_role_rejects_get(self):
        """П-9: смена роли через GET больше не работает (защита от CSRF)."""
        group = Group.objects.create(name='G', owner=self.owner)
        GroupMember.objects.create(group=group, user=self.owner, role='owner')
        GroupMember.objects.create(group=group, user=self.member, role='member')
        response = self.client.get(reverse('change_role', args=[group.id, self.member.id, 'admin']))
        self.assertEqual(response.status_code, 405)
        gm = GroupMember.objects.get(group=group, user=self.member)
        self.assertEqual(gm.role, 'member')

    def test_change_role_not_owner(self):
        group = Group.objects.create(name='G', owner=self.owner)
        GroupMember.objects.create(group=group, user=self.owner, role='owner')
        GroupMember.objects.create(group=group, user=self.member, role='member')
        self.client.login(username='worker', password='123')
        response = self.client.post(reverse('change_role', args=[group.id, self.member.id, 'admin']))
        self.assertEqual(response.status_code, 302)
        gm = GroupMember.objects.get(group=group, user=self.member)
        self.assertNotEqual(gm.role, 'admin')

    def test_group_messages_displayed(self):
        group = Group.objects.create(name='Messages', owner=self.owner)
        GroupMember.objects.create(group=group, user=self.owner, role='owner')
        Message.objects.create(sender=self.owner, group=group, content='Group message!')
        response = self.client.get(reverse('group_chat', args=[group.id]))
        self.assertContains(response, 'Group message!')

    def test_api_add_member(self):
        group = Group.objects.create(name='API Group', owner=self.owner)
        GroupMember.objects.create(group=group, user=self.owner, role='owner')
        other = User.objects.create_user(username='newguy', password='123')
        response = self.client.post('/api/add-member/', json.dumps({
            'group_id': str(group.id), 'username': 'newguy'
        }), content_type='application/json')
        self.assertEqual(response.status_code, 200)
        self.assertTrue(GroupMember.objects.filter(group=group, user=other).exists())

    def test_api_add_member_not_owner(self):
        group = Group.objects.create(name='API G2', owner=self.member)
        other = User.objects.create_user(username='other', password='123')
        response = self.client.post('/api/add-member/', json.dumps({
            'group_id': str(group.id), 'username': 'other'
        }), content_type='application/json')
        self.assertEqual(response.status_code, 403)

    def test_api_remove_member(self):
        group = Group.objects.create(name='API G3', owner=self.owner)
        GroupMember.objects.create(group=group, user=self.owner, role='owner')
        GroupMember.objects.create(group=group, user=self.member, role='member')
        response = self.client.post('/api/remove-member/', json.dumps({
            'group_id': str(group.id), 'user_id': self.member.id
        }), content_type='application/json')
        self.assertEqual(response.status_code, 200)
        self.assertFalse(GroupMember.objects.filter(group=group, user=self.member).exists())

    def test_api_set_role(self):
        group = Group.objects.create(name='API G4', owner=self.owner)
        GroupMember.objects.create(group=group, user=self.member, role='member')
        response = self.client.post('/api/set-role/', json.dumps({
            'group_id': str(group.id), 'user_id': self.member.id, 'role': 'admin'
        }), content_type='application/json')
        self.assertEqual(response.status_code, 200)
        gm = GroupMember.objects.get(group=group, user=self.member)
        self.assertEqual(gm.role, 'admin')

    def test_create_group_get(self):
        response = self.client.get(reverse('create_group'))
        self.assertEqual(response.status_code, 302)

    def test_create_group_limit_reached(self):
        from django.conf import settings
        for i in range(settings.MAX_GROUPS_PER_USER):
            g = Group.objects.create(name=f'G{i}', owner=self.owner)
            GroupMember.objects.create(group=g, user=self.owner, role='owner')
        response = self.client.post(reverse('create_group'), {'name': 'Overflow'})
        self.assertEqual(response.status_code, 302)
        self.assertFalse(Group.objects.filter(name='Overflow').exists())

    def test_edit_group_not_owner(self):
        group = Group.objects.create(name='Original', owner=self.owner)
        GroupMember.objects.create(group=group, user=self.owner, role='owner')
        self.client.login(username='worker', password='123')
        response = self.client.post(reverse('edit_group', args=[group.id]), {'name': 'Hacked'})
        self.assertEqual(response.status_code, 302)
        group.refresh_from_db()
        self.assertEqual(group.name, 'Original')

    def test_edit_group_with_avatar(self):
        group = Group.objects.create(name='Av Group', owner=self.owner)
        GroupMember.objects.create(group=group, user=self.owner, role='owner')
        from chat.tests.factories import image_upload
        avatar = image_upload("av.png")
        response = self.client.post(reverse('edit_group', args=[group.id]), {
            'name': 'Updated', 'avatar': avatar
        })
        self.assertEqual(response.status_code, 302)
        group.refresh_from_db()
        self.assertEqual(group.name, 'Updated')
        self.assertTrue(group.avatar)
        self.assertTrue(group.avatar.name.endswith('.png'))

    def test_edit_group_replaces_old_avatar_file(self):
        import os
        from chat.tests.factories import image_upload
        group = Group.objects.create(
            name='Avatar Group', owner=self.owner,
            avatar=image_upload('old_group_avatar.png'))
        old_path = group.avatar.path
        response = self.client.post(reverse('edit_group', args=[group.id]), {
            'name': 'Avatar Group',
            'avatar': image_upload('new_group_avatar.png'),
        })
        self.assertEqual(response.status_code, 302)
        group.refresh_from_db()
        self.assertFalse(os.path.exists(old_path))
        self.assertTrue(os.path.exists(group.avatar.path))

    def test_edit_group_keeps_old_avatar_on_invalid_upload(self):
        import os
        from django.core.files.uploadedfile import SimpleUploadedFile
        from chat.tests.factories import image_upload
        group = Group.objects.create(
            name='Avatar Group', owner=self.owner,
            avatar=image_upload('keep_group_avatar.png'))
        old_path = group.avatar.path
        response = self.client.post(reverse('edit_group', args=[group.id]), {
            'name': 'Avatar Group',
            'avatar': SimpleUploadedFile(
                'bad.png', b'not an image', content_type='image/png'),
        })
        self.assertEqual(response.status_code, 302)
        group.refresh_from_db()
        self.assertTrue(os.path.exists(old_path))
        self.assertEqual(group.avatar.path, old_path)

    def test_add_member_not_admin(self):
        group = Group.objects.create(name='Locked', owner=self.owner)
        GroupMember.objects.create(group=group, user=self.owner, role='owner')
        self.client.login(username='worker', password='123')
        other = User.objects.create_user(username='newguy2', password='123')
        response = self.client.post(reverse('add_member', args=[group.id]), {'username': 'newguy2'})
        self.assertEqual(response.status_code, 302)

    def test_add_member_already_exists(self):
        """П-41: раньше тест не создавал членство, которое якобы проверял."""
        group = Group.objects.create(name='Existing Group', owner=self.owner)
        GroupMember.objects.create(group=group, user=self.owner, role='owner')
        GroupMember.objects.create(group=group, user=self.member, role='member')

        response = self.client.post(reverse('add_member', args=[group.id]), {
            'username': self.member.username
        })
        self.assertEqual(response.status_code, 302)
        self.assertEqual(
            GroupMember.objects.filter(group=group, user=self.member).count(), 1)

    def test_change_role_protect_owner(self):
        group = Group.objects.create(name='Owner Protected', owner=self.owner)
        GroupMember.objects.create(group=group, user=self.owner, role='owner')
        response = self.client.post(reverse('change_role', args=[group.id, self.owner.id, 'member']))
        self.assertRedirects(response, reverse('group_chat', args=[group.id]))
        gm = GroupMember.objects.get(group=group, user=self.owner)
        self.assertEqual(gm.role, 'owner')
