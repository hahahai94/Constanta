from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('chat', '0007_message_message_single_recipient_check'),
    ]

    operations = [
        migrations.AddIndex(
            model_name='message',
            index=models.Index(
                fields=['sender', 'receiver', 'created_at', 'id'],
                name='msg_direct_created_id',
            ),
        ),
        migrations.AddIndex(
            model_name='message',
            index=models.Index(
                fields=['group', 'created_at', 'id'],
                name='msg_group_created_id',
            ),
        ),
        migrations.AddIndex(
            model_name='message',
            index=models.Index(
                fields=['channel', 'created_at', 'id'],
                name='msg_channel_created_id',
            ),
        ),
    ]
