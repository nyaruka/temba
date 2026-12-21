from django.db import migrations, models

ADD_SQL = """
ALTER TABLE flows_flowsession ADD CONSTRAINT flows_session_ended_has_ended_on_new CHECK (
    status IN ('A', 'S', 'W') OR ended_on IS NOT NULL
) NOT VALID"""

TRIGGER_SQL = """
CREATE OR REPLACE FUNCTION temba_flowsession_status_change() RETURNS TRIGGER AS $$
BEGIN
  -- restrict changes
  IF OLD.status NOT IN ('A', 'S', 'W') AND NEW.status IN ('A', 'S', 'W') THEN RAISE EXCEPTION 'Cannot restart an exited flow session'; END IF;

  RETURN NULL;
END;
$$ LANGUAGE plpgsql;
"""

REVERSE_TRIGGER_SQL = """
CREATE OR REPLACE FUNCTION temba_flowsession_status_change() RETURNS TRIGGER AS $$
BEGIN
  -- restrict changes
  IF OLD.status NOT IN ('A', 'W') AND NEW.status IN ('A', 'W') THEN RAISE EXCEPTION 'Cannot restart an exited flow session'; END IF;

  RETURN NULL;
END;
$$ LANGUAGE plpgsql;
"""


class Migration(migrations.Migration):
    # Lets a session be suspended at a service request without an ended_on. Active stays allowed for sessions suspended
    # before suspended had a status of its own. The new constraint only allows more than the old one, so it's added NOT
    # VALID (instant), validated, which only takes a SHARE UPDATE EXCLUSIVE lock so sessions can still be written, and
    # then replaces the old one.
    atomic = False

    dependencies = [
        ("flows", "0439_flowsession_suspended_on"),
    ]

    operations = [
        migrations.RunSQL("SET lock_timeout = '5s'", migrations.RunSQL.noop),
        migrations.AlterField(
            model_name="flowsession",
            name="status",
            field=models.CharField(
                choices=[
                    ("A", "Active"),
                    ("S", "Suspended"),
                    ("W", "Waiting"),
                    ("C", "Completed"),
                    ("I", "Interrupted"),
                    ("X", "Expired"),
                    ("F", "Failed"),
                ],
                max_length=1,
            ),
        ),
        migrations.SeparateDatabaseAndState(
            database_operations=[
                migrations.RunSQL(
                    sql=[
                        # IF EXISTS on both drops lets a rerun pick up after a failure at any statement
                        "ALTER TABLE flows_flowsession DROP CONSTRAINT IF EXISTS flows_session_ended_has_ended_on_new",
                        ADD_SQL,
                        "ALTER TABLE flows_flowsession VALIDATE CONSTRAINT flows_session_ended_has_ended_on_new",
                        "ALTER TABLE flows_flowsession DROP CONSTRAINT IF EXISTS flows_session_ended_has_ended_on",
                        "ALTER TABLE flows_flowsession RENAME CONSTRAINT flows_session_ended_has_ended_on_new "
                        "TO flows_session_ended_has_ended_on",
                    ],
                    reverse_sql=[
                        "ALTER TABLE flows_flowsession DROP CONSTRAINT flows_session_ended_has_ended_on",
                        "ALTER TABLE flows_flowsession ADD CONSTRAINT flows_session_ended_has_ended_on "
                        "CHECK (status IN ('A', 'W') OR ended_on IS NOT NULL)",
                    ],
                ),
            ],
            state_operations=[
                migrations.RemoveConstraint(
                    model_name="flowsession",
                    name="flows_session_ended_has_ended_on",
                ),
                migrations.AddConstraint(
                    model_name="flowsession",
                    constraint=models.CheckConstraint(
                        condition=models.Q(
                            ("status__in", ("A", "S", "W")), ("ended_on__isnull", False), _connector="OR"
                        ),
                        name="flows_session_ended_has_ended_on",
                    ),
                ),
            ],
        ),
        migrations.RunSQL(TRIGGER_SQL, REVERSE_TRIGGER_SQL),
    ]
