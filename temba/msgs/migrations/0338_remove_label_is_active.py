from django.db import migrations


class Migration(migrations.Migration):
    dependencies = [("msgs", "0337_label_deleted_on")]

    # rows released by the previous release while the one adding deleted_on deployed only cleared is_active, and
    # is_active is only removed from the model state, with a database default so this release can still insert rows
    operations = [
        migrations.RunSQL("UPDATE msgs_label SET deleted_on = modified_on WHERE NOT is_active AND deleted_on IS NULL"),
        migrations.SeparateDatabaseAndState(
            state_operations=[migrations.RemoveField(model_name="label", name="is_active")],
            database_operations=[migrations.RunSQL("ALTER TABLE msgs_label ALTER COLUMN is_active SET DEFAULT TRUE")],
        ),
    ]
