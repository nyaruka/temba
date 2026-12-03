from django.db import migrations


class Migration(migrations.Migration):
    dependencies = [("channels", "0236_catch_up_channel_deleted_on")]

    # is_active is only removed from the model state, with a database default so this release can still insert rows. The
    # old index stays until the column is dropped, as the previous release reads it while this one deploys
    operations = [
        migrations.RunSQL("SET LOCAL lock_timeout = '5s'"),
        migrations.SeparateDatabaseAndState(
            state_operations=[
                migrations.RemoveIndex(model_name="channel", name="channels_android_last_seen"),
                migrations.RemoveField(model_name="channel", name="is_active"),
            ],
            database_operations=[
                migrations.RunSQL("ALTER TABLE channels_channel ALTER COLUMN is_active SET DEFAULT TRUE")
            ],
        ),
    ]
