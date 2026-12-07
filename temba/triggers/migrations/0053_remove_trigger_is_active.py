from django.db import migrations, models

ADD_CONSTRAINT_SQL = """
ALTER TABLE triggers_trigger ADD CONSTRAINT triggers_scheduled_trigger_has_schedule CHECK (
    NOT (trigger_type = 'S') OR schedule_id IS NOT NULL OR deleted_on IS NOT NULL
) NOT VALID"""


class Migration(migrations.Migration):
    dependencies = [("triggers", "0052_backfill_trigger_deleted_on")]

    # catches up anything soft deleted without deleted_on since the backfill, so the scheduled trigger constraint can
    # be rebuilt on deleted_on, and is_active is only removed from the model state, with a database default so this
    # release can still insert rows. The constraint is validated by the next migration, outside of this lock.
    operations = [
        migrations.RunSQL("SET LOCAL lock_timeout = '5s'"),
        migrations.RunSQL(
            "UPDATE triggers_trigger SET deleted_on = modified_on WHERE NOT is_active AND deleted_on IS NULL"
        ),
        migrations.SeparateDatabaseAndState(
            state_operations=[
                migrations.RemoveConstraint(model_name="trigger", name="triggers_scheduled_trigger_has_schedule"),
                migrations.AddConstraint(
                    model_name="trigger",
                    constraint=models.CheckConstraint(
                        condition=models.Q(
                            models.Q(("trigger_type", "S"), _negated=True),
                            ("schedule__isnull", False),
                            ("deleted_on__isnull", False),
                            _connector="OR",
                        ),
                        name="triggers_scheduled_trigger_has_schedule",
                    ),
                ),
                migrations.RemoveField(model_name="trigger", name="is_active"),
            ],
            database_operations=[
                migrations.RunSQL(
                    "ALTER TABLE triggers_trigger DROP CONSTRAINT triggers_scheduled_trigger_has_schedule"
                ),
                migrations.RunSQL(ADD_CONSTRAINT_SQL),
                migrations.RunSQL("ALTER TABLE triggers_trigger ALTER COLUMN is_active SET DEFAULT TRUE"),
            ],
        ),
    ]
