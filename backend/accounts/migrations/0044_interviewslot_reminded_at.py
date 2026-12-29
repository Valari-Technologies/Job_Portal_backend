from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('accounts', '0043_job_hide_salary'),
    ]

    operations = [
        migrations.AddField(
            model_name='interviewslot',
            name='reminded_at',
            field=models.DateTimeField(blank=True, null=True),
        ),
    ]
