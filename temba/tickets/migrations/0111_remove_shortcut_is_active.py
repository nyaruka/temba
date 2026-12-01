from django.db import migrations


class Migration(migrations.Migration):
    dependencies = [("tickets", "0110_backfill_shortcut_deleted_on")]

    # rows deleted by the previous release while the one adding deleted_on deployed only cleared is_active, and
    # is_active is only removed from the model state, with a database default so this release can still insert rows
    operations = [
        migrations.RunSQL("SET LOCAL lock_timeout = '5s'"),
        migrations.RunSQL(
            "UPDATE tickets_shortcut SET deleted_on = modified_on WHERE NOT is_active AND deleted_on IS NULL"
        ),
        migrations.SeparateDatabaseAndState(
            state_operations=[migrations.RemoveField(model_name="shortcut", name="is_active")],
            database_operations=[
                migrations.RunSQL("ALTER TABLE tickets_shortcut ALTER COLUMN is_active SET DEFAULT TRUE")
            ],
        ),
    ]
