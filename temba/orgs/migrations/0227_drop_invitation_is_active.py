from django.db import migrations

# anything the previous release finished while 0226 was deploying is caught up before the column goes, using the same
# inference as 0226's backfill
SQL = """
UPDATE orgs_invitation i SET status = CASE
    WHEN EXISTS (
        SELECT 1 FROM orgs_orgmembership m INNER JOIN users_user u ON u.id = m.user_id
        WHERE m.org_id = i.org_id AND LOWER(u.email) = LOWER(i.email)
    ) THEN 'A'
    WHEN i.modified_on >= i.created_on + INTERVAL '30 days' THEN 'E'
    ELSE 'R'
END
WHERE i.status = 'P' AND NOT i.is_active;
ALTER TABLE orgs_invitation DROP COLUMN is_active;
ALTER TABLE orgs_invitation ALTER COLUMN status DROP DEFAULT;
"""

# only so that migration tests can step back over this
REVERSE_SQL = """
ALTER TABLE orgs_invitation ADD COLUMN is_active boolean NOT NULL DEFAULT TRUE;
ALTER TABLE orgs_invitation ALTER COLUMN status SET DEFAULT 'P';
"""


class Migration(migrations.Migration):
    dependencies = [("orgs", "0226_invitation_status")]

    operations = [
        migrations.RunSQL("SET LOCAL lock_timeout = '5s'", migrations.RunSQL.noop),
        migrations.RunSQL(SQL, REVERSE_SQL),
    ]
