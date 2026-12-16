from django.db import migrations


class Migration(migrations.Migration):

    dependencies = [
        ('chat', '0008_message_poll_order_indexes'),
    ]

    operations = [
        migrations.RemoveIndex(model_name='message', name='messages_sender__d7c273_idx'),
        migrations.RemoveIndex(model_name='message', name='messages_group_i_7a39af_idx'),
        migrations.RemoveIndex(model_name='message', name='messages_channel_c89d05_idx'),
    ]
