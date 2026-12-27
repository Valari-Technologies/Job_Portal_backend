from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('accounts', '0042_clear_google_link_of_deleted_accounts'),
    ]

    operations = [
        migrations.AddField(
            model_name='job',
            name='hide_salary',
            field=models.BooleanField(default=False),
        ),
    ]
