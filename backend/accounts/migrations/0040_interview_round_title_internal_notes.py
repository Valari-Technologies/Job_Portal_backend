from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('accounts', '0039_user_sessions_revoked_at_and_more'),
    ]

    operations = [
        migrations.AddField(
            model_name='interview',
            name='round_title',
            field=models.CharField(blank=True, default='', max_length=120),
        ),
        migrations.AddField(
            model_name='interview',
            name='internal_notes',
            field=models.TextField(blank=True, default=''),
        ),
        migrations.AddField(
            model_name='interview',
            name='reschedule_request',
            field=models.TextField(blank=True, default=''),
        ),
    ]
