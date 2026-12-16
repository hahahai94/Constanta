from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('chat', '0009_message_drop_desc_indexes'),
    ]

    operations = [
        migrations.AddIndex(
            model_name='message',
            index=models.Index(
                fields=['receiver', 'sender', 'created_at'],
                name='msg_received_created',
            ),
        ),
    ]
