from django.db import migrations


class Migration(migrations.Migration):
    # validating only takes a SHARE UPDATE EXCLUSIVE lock, so triggers can still be written while it scans
    atomic = False

    dependencies = [("triggers", "0053_remove_trigger_is_active")]

    operations = [
        migrations.RunSQL("SET lock_timeout = '5s'"),
        migrations.RunSQL("ALTER TABLE triggers_trigger VALIDATE CONSTRAINT triggers_scheduled_trigger_has_schedule"),
    ]
