from django.db import migrations


def clear_google_link(apps, schema_editor):
    """
    A deleted account kept its Google ID, so "Continue with Google" found the deleted account
    instead of the new one made with the same email, and refused it as inactive.
    """
    User = apps.get_model('accounts', 'User')
    User.objects.filter(status='DELETED').exclude(provider_user_id__isnull=True, provider__isnull=True).update(
        provider=None, provider_user_id=None,
    )


class Migration(migrations.Migration):

    dependencies = [
        ('accounts', '0041_pending_status_and_delete_requests'),
    ]

    operations = [
        migrations.RunPython(clear_google_link, migrations.RunPython.noop),
    ]
