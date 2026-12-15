from django import forms
from django.contrib.auth import get_user_model
from chat.models import Message, Group, GroupMember

User = get_user_model()


class MessageForm(forms.ModelForm):
    class Meta:
        model = Message
        fields = ['content', 'attachment']
        widgets = {
            'content': forms.Textarea(attrs={
                'rows': 1,
                'placeholder': 'Сообщение...',
                'class': 'form-control',
                'id': 'message-content'
            }),
            'attachment': forms.FileInput(attrs={
                'class': 'form-control',
                'id': 'message-attachment',
                'accept': 'image/*,audio/*,.pdf,.doc,.docx,.txt'
            }),
        }


class GroupForm(forms.ModelForm):
    class Meta:
        model = Group
        fields = ['name', 'description', 'avatar']
        widgets = {
            'name': forms.TextInput(attrs={'class': 'form-control'}),
            'description': forms.Textarea(attrs={'class': 'form-control', 'rows': 3}),
            'avatar': forms.FileInput(attrs={'class': 'form-control'}),
        }


GroupEditForm = GroupForm


class MemberChoiceField(forms.ModelChoiceField):
    """Показывает ник, а в скобках — логин, чтобы однофамильцев можно было различить."""

    def label_from_instance(self, obj):
        display = obj.get_display_name()
        if display and display != obj.username:
            return f'{display} (@{obj.username})'
        return obj.username


class AddMemberForm(forms.Form):
    user = MemberChoiceField(
        queryset=User.objects.all(),
        to_field_name='username',
        label="Выберите пользователя",
        widget=forms.Select(attrs={'class': 'form-select', 'id': 'add-member-select'}),
        empty_label="— выберите пользователя —"
    )

    def __init__(self, *args, **kwargs):
        self.group = kwargs.pop('group', None)
        super().__init__(*args, **kwargs)
        users = User.objects.filter(is_active=True, banned_at__isnull=True)
        if self.group:
            member_ids = GroupMember.objects.filter(group=self.group).values_list('user_id', flat=True)
            users = users.exclude(id__in=member_ids)
        self.fields['user'].queryset = users.order_by('username')


class ChangeMemberRoleForm(forms.Form):
    role = forms.ChoiceField(choices=GroupMember.ROLE_CHOICES)
