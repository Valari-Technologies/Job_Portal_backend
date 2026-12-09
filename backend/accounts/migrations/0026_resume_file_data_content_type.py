from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('accounts', '0025_paymentorder'),
    ]

    operations = [
        migrations.AddField(
            model_name='resume',
            name='content_type',
            field=models.CharField(blank=True, default='application/pdf', max_length=100),
        ),
        migrations.AddField(
            model_name='resume',
            name='file_data',
            field=models.BinaryField(blank=True, null=True),
        ),
    ]
