from django.db import migrations, models

# is_active doesn't record why an invitation finished, so it's inferred: accepted if the invitee is now a member,
# expired if it lasted the validity period (INVITATION_VALIDITY when this was written), otherwise revoked
BACKFILL_SQL = """
UPDATE orgs_invitation i SET status = CASE
    WHEN EXISTS (
        SELECT 1 FROM orgs_orgmembership m INNER JOIN users_user u ON u.id = m.user_id
        WHERE m.org_id = i.org_id AND LOWER(u.email) = LOWER(i.email)
    ) THEN 'A'
    WHEN i.modified_on >= i.created_on + INTERVAL '30 days' THEN 'E'
    ELSE 'R'
END
WHERE NOT i.is_active
"""


class Migration(migrations.Migration):
    dependencies = [("orgs", "0225_org_deletes_on")]

    # status keeps a database default and is_active is only removed from the model state, with its own database
    # default, so that the code from the previous release can still insert rows - a later migration drops both
    operations = [
        migrations.AddField(
            model_name="invitation",
            name="status",
            field=models.CharField(
                choices=[("P", "Pending"), ("A", "Accepted"), ("R", "Revoked"), ("E", "Expired")],
                default="P",
                max_length=1,
            ),
        ),
        migrations.RunSQL("ALTER TABLE orgs_invitation ALTER COLUMN status SET DEFAULT 'P'", migrations.RunSQL.noop),
        migrations.RunSQL(BACKFILL_SQL, migrations.RunSQL.noop),
        migrations.SeparateDatabaseAndState(
            state_operations=[migrations.RemoveField(model_name="invitation", name="is_active")],
            database_operations=[
                migrations.RunSQL(
                    "ALTER TABLE orgs_invitation ALTER COLUMN is_active SET DEFAULT TRUE", migrations.RunSQL.noop
                )
            ],
        ),
    ]
