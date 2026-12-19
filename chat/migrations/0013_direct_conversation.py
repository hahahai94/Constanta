from django.db import migrations, models
import django.db.models.deletion


def backfill_direct_conversations(apps, schema_editor):
    Message = apps.get_model('chat', 'Message')
    DirectConversation = apps.get_model('chat', 'DirectConversation')
    latest = {}
    rows = (
        Message.objects.filter(
            receiver_id__isnull=False,
            group_id__isnull=True,
            channel_id__isnull=True,
            is_deleted=False,
        )
        .exclude(sender_id=models.F('receiver_id'))
        .order_by('created_at', 'id')
        .values_list('id', 'sender_id', 'receiver_id', 'created_at')
    )
    for message_id, sender_id, receiver_id, created_at in rows.iterator():
        low_id, high_id = sorted((sender_id, receiver_id))
        latest[(low_id, high_id)] = (message_id, created_at)
    DirectConversation.objects.bulk_create(
        [
            DirectConversation(
                user_low_id=low_id,
                user_high_id=high_id,
                last_message_id=message_id,
                last_at=created_at,
            )
            for (low_id, high_id), (message_id, created_at) in latest.items()
        ],
        batch_size=500,
    )


def drop_direct_conversations(apps, schema_editor):
    DirectConversation = apps.get_model('chat', 'DirectConversation')
    DirectConversation.objects.all().delete()


class Migration(migrations.Migration):

    dependencies = [
        ('chat', '0012_merge_20261218_1757'),
    ]

    operations = [
        migrations.CreateModel(
            name='DirectConversation',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('last_at', models.DateTimeField(blank=True, null=True)),
                ('last_message', models.ForeignKey(
                    blank=True, null=True,
                    on_delete=django.db.models.deletion.SET_NULL,
                    related_name='direct_conversation_heads',
                    to='chat.message',
                )),
                ('user_high', models.ForeignKey(
                    on_delete=django.db.models.deletion.CASCADE,
                    related_name='direct_conversations_high',
                    to='users.user',
                )),
                ('user_low', models.ForeignKey(
                    on_delete=django.db.models.deletion.CASCADE,
                    related_name='direct_conversations_low',
                    to='users.user',
                )),
            ],
            options={
                'db_table': 'direct_conversations',
            },
        ),
        migrations.AddConstraint(
            model_name='directconversation',
            constraint=models.UniqueConstraint(
                fields=('user_low', 'user_high'),
                name='uniq_direct_conversation_pair',
            ),
        ),
        migrations.AddConstraint(
            model_name='directconversation',
            constraint=models.CheckConstraint(
                condition=models.Q(user_low_id__lt=models.F('user_high_id')),
                name='direct_conversation_ordered_pair',
            ),
        ),
        migrations.AddIndex(
            model_name='directconversation',
            index=models.Index(fields=['user_low', '-last_at'], name='direct_low_last_at'),
        ),
        migrations.AddIndex(
            model_name='directconversation',
            index=models.Index(fields=['user_high', '-last_at'], name='direct_high_last_at'),
        ),
        migrations.RunPython(backfill_direct_conversations, drop_direct_conversations),
    ]
