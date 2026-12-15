from django.db import migrations, models

ADD_SQL = """
ALTER TABLE flows_flowsession ADD CONSTRAINT flows_session_ended_has_ended_on CHECK (
    status IN ('A', 'W') OR ended_on IS NOT NULL
) NOT VALID"""


class Migration(migrations.Migration):
    # Lets a session be active, i.e. suspended mid-sprint at a service request, without an ended_on. The new constraint
    # only allows more than the old one, so it's added NOT VALID (instant), validated, which only takes a SHARE UPDATE
    # EXCLUSIVE lock so sessions can still be written, and then the old one is dropped.
    atomic = False

    dependencies = [
        ("flows", "0436_backfill_runs_started_tallies"),
    ]

    operations = [
        migrations.RunSQL("SET lock_timeout = '5s'", migrations.RunSQL.noop),
        migrations.AlterField(
            model_name="flowsession",
            name="status",
            field=models.CharField(
                choices=[
                    ("A", "Active"),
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
                        ADD_SQL,
                        "ALTER TABLE flows_flowsession VALIDATE CONSTRAINT flows_session_ended_has_ended_on",
                        "ALTER TABLE flows_flowsession DROP CONSTRAINT flows_session_non_waiting_has_ended_on",
                    ],
                    reverse_sql=[
                        "ALTER TABLE flows_flowsession ADD CONSTRAINT flows_session_non_waiting_has_ended_on "
                        "CHECK (status = 'W' OR ended_on IS NOT NULL)",
                        "ALTER TABLE flows_flowsession DROP CONSTRAINT flows_session_ended_has_ended_on",
                    ],
                ),
            ],
            state_operations=[
                migrations.RemoveConstraint(
                    model_name="flowsession",
                    name="flows_session_non_waiting_has_ended_on",
                ),
                migrations.AddConstraint(
                    model_name="flowsession",
                    constraint=models.CheckConstraint(
                        condition=models.Q(("status__in", ("A", "W")), ("ended_on__isnull", False), _connector="OR"),
                        name="flows_session_ended_has_ended_on",
                    ),
                ),
            ],
        ),
    ]
