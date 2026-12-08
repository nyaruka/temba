from django.db import migrations


class Migration(migrations.Migration):
    dependencies = [("triggers", "0052_backfill_trigger_deleted_on")]

    # catches up anything soft deleted without deleted_on since the backfill, and is_active is only removed from the
    # model state, with a database default so this release can still insert rows. The scheduled trigger constraint is
    # dropped as it's on is_active, which this release no longer writes. It's re-added on deleted_on once the previous
    # release, which can still clear a trigger's schedule without setting deleted_on, is gone.
    operations = [
        migrations.RunSQL("SET LOCAL lock_timeout = '5s'"),
        migrations.RunSQL(
            "UPDATE triggers_trigger SET deleted_on = modified_on WHERE NOT is_active AND deleted_on IS NULL"
        ),
        migrations.RemoveConstraint(model_name="trigger", name="triggers_scheduled_trigger_has_schedule"),
        migrations.SeparateDatabaseAndState(
            state_operations=[migrations.RemoveField(model_name="trigger", name="is_active")],
            database_operations=[
                migrations.RunSQL("ALTER TABLE triggers_trigger ALTER COLUMN is_active SET DEFAULT TRUE")
            ],
        ),
    ]
