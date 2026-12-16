from django.test import TestCase
from django.contrib.auth import get_user_model
from chat.forms import AddMemberForm
from chat.models import Group, GroupMember

User = get_user_model()


class AddMemberFormTests(TestCase):
    def setUp(self):
        self.owner = User.objects.create_user(username='form_owner', password='123')
        self.other = User.objects.create_user(username='form_member', password='456')
        self.group = Group.objects.create(name='Form Group', owner=self.owner)

    def test_add_member_form_initial(self):
        form = AddMemberForm()
        self.assertIn('form_owner', str(form))
        self.assertIn('form_member', str(form))

    def test_add_member_form_excludes_existing(self):
        GroupMember.objects.create(group=self.group, user=self.other, role='member')
        form = AddMemberForm(group=self.group)
        self.assertNotIn('form_member', str(form))
