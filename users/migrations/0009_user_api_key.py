from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('users', '0008_user_nick_validator'),
    ]

    operations = [
        migrations.AddField(
            model_name='user',
            name='api_key_hash',
            field=models.CharField(blank=True, max_length=64, null=True, unique=True),
        ),
        migrations.AddField(
            model_name='user',
            name='api_key_prefix',
            field=models.CharField(blank=True, default='', max_length=16),
        ),
    ]
