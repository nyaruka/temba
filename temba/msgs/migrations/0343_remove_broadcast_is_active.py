from django.db import migrations

SQL = """
----------------------------------------------------------------------
-- Determines the item count scope for a broadcast record
----------------------------------------------------------------------
CREATE OR REPLACE FUNCTION temba_broadcast_countscope(_broadcast msgs_broadcast) RETURNS TEXT STABLE AS $$
BEGIN
  IF _broadcast.schedule_id IS NOT NULL AND _broadcast.deleted_on IS NULL THEN
    RETURN 'msgs:folder:E';
  END IF;

  RETURN NULL;
END;
$$ LANGUAGE plpgsql;
"""


class Migration(migrations.Migration):
    dependencies = [("msgs", "0342_broadcast_deleted_on_indexes")]

    # catches up anything soft deleted without deleted_on since the backfill, switches the scheduled count to
    # deleted_on, and is_active is only removed from the model state, with a database default so this release can
    # still insert rows
    operations = [
        migrations.RunSQL("SET LOCAL lock_timeout = '5s'"),
        migrations.RunSQL(
            "UPDATE msgs_broadcast SET deleted_on = modified_on WHERE NOT is_active AND deleted_on IS NULL"
        ),
        migrations.RunSQL(SQL),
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
