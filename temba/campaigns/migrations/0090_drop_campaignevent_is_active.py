from django.db import migrations

# anything that cleared is_active without setting deleted_on is caught up before the column goes
SQL = """
UPDATE campaigns_campaignevent SET deleted_on = modified_on WHERE NOT is_active AND deleted_on IS NULL;
ALTER TABLE campaigns_campaignevent DROP COLUMN is_active;
"""


class Migration(migrations.Migration):
    dependencies = [("campaigns", "0089_remove_campaignevent_is_active")]

    operations = [
        migrations.RunSQL("SET LOCAL lock_timeout = '5s'"),
        migrations.RunSQL(SQL),
    ]
