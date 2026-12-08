from django.db import migrations, models

ADD_SQL = """
ALTER TABLE triggers_trigger ADD CONSTRAINT triggers_scheduled_trigger_has_schedule CHECK (
    trigger_type != 'S' OR schedule_id IS NOT NULL OR deleted_on IS NOT NULL
) NOT VALID"""


class Migration(migrations.Migration):
    # Added NOT VALID (instant) and then validated, which only takes a SHARE UPDATE EXCLUSIVE lock so triggers can
    # still be written.
    atomic = False

    dependencies = [("triggers", "0054_drop_trigger_is_active")]

    operations = [
        migrations.RunSQL("SET lock_timeout = '5s'"),
        migrations.SeparateDatabaseAndState(
            database_operations=[
                migrations.RunSQL(
                    [
                        ADD_SQL,
                        "ALTER TABLE triggers_trigger VALIDATE CONSTRAINT triggers_scheduled_trigger_has_schedule",
                    ]
                ),
            ],
            state_operations=[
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
            ],
        ),
    ]
