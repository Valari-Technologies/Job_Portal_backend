from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('accounts', '0026_resume_file_data_content_type'),
    ]

    operations = [
        migrations.AddField(
            model_name='job',
            name='plan_id',
            field=models.CharField(blank=True, default='', max_length=20),
        ),
        migrations.AddField(
            model_name='job',
            name='listing_ends_on',
            field=models.DateField(blank=True, null=True),
        ),
    ]
