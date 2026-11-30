from django.db import migrations


class Migration(migrations.Migration):
    dependencies = [("api", "0059_resthook_deleted_on")]

    # rows released by the previous release while the one adding deleted_on deployed only cleared is_active, and
    # is_active is only removed from the model state, with a database default so this release can still insert rows
    operations = [
        migrations.RunSQL(
            "UPDATE api_resthook SET deleted_on = modified_on WHERE NOT is_active AND deleted_on IS NULL"
        ),
        migrations.SeparateDatabaseAndState(
            state_operations=[migrations.RemoveField(model_name="resthook", name="is_active")],
            database_operations=[migrations.RunSQL("ALTER TABLE api_resthook ALTER COLUMN is_active SET DEFAULT TRUE")],
        ),
    ]
