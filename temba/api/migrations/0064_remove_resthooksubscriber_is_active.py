from django.db import migrations


class Migration(migrations.Migration):
    dependencies = [("api", "0063_backfill_resthooksubscriber_deleted_on")]

    # catches up anything soft deleted without deleted_on since the backfill, and is_active is only removed from the
    # model state, with a database default so this release can still insert rows
    operations = [
        migrations.RunSQL("SET LOCAL lock_timeout = '5s'"),
        migrations.RunSQL(
            "UPDATE api_resthooksubscriber SET deleted_on = modified_on WHERE NOT is_active AND deleted_on IS NULL"
        ),
        migrations.SeparateDatabaseAndState(
            state_operations=[migrations.RemoveField(model_name="resthooksubscriber", name="is_active")],
            database_operations=[
                migrations.RunSQL("ALTER TABLE api_resthooksubscriber ALTER COLUMN is_active SET DEFAULT TRUE")
            ],
        ),
    ]
