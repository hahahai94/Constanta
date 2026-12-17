import chat.models.group
from django.db import migrations, models


def reset_non_admin_permissions(apps, schema_editor):
    """Права относятся только к администраторам; у остальных список пуст."""
    GroupMember = apps.get_model('chat', 'GroupMember')
    GroupMember.objects.exclude(role='admin').update(permissions=[])


class Migration(migrations.Migration):

    dependencies = [
        ('chat', '0007_message_message_single_recipient_check'),
    ]

    operations = [
        migrations.AddField(
            model_name='groupmember',
            name='permissions',
            field=models.JSONField(
                blank=True,
                default=chat.models.group.default_admin_permissions,
            ),
        ),
        migrations.RunPython(
            reset_non_admin_permissions, migrations.RunPython.noop,
        ),
    ]
