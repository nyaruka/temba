from django.db import migrations


class Migration(migrations.Migration):
    dependencies = [("msgs", "0342_broadcast_deleted_on_indexes")]

    # catches up anything soft deleted without deleted_on since the backfill, and is_active is only removed from the
    # model state, with a database default so this release can still insert rows
    operations = [
        migrations.RunSQL("SET LOCAL lock_timeout = '5s'"),
        migrations.RunSQL(
            "UPDATE msgs_broadcast SET deleted_on = modified_on WHERE NOT is_active AND deleted_on IS NULL"
        ),
        migrations.SeparateDatabaseAndState(
            state_operations=[
                migrations.RemoveIndex(model_name="broadcast", name="msgs_broadcasts_api"),
                migrations.RemoveIndex(model_name="broadcast", name="msgs_broadcasts_scheduled"),
                migrations.RemoveField(model_name="broadcast", name="is_active"),
            ],
            database_operations=[
                migrations.RunSQL("ALTER TABLE msgs_broadcast ALTER COLUMN is_active SET DEFAULT TRUE")
            ],
        ),
    ]
