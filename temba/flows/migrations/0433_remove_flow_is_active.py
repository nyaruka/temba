from django.db import migrations


class Migration(migrations.Migration):
    dependencies = [("flows", "0432_catch_up_flow_deleted_on")]

    # is_active is only removed from the model state, with a database default so this release can still insert rows
    operations = [
        migrations.RunSQL("SET LOCAL lock_timeout = '5s'"),
        migrations.SeparateDatabaseAndState(
            state_operations=[migrations.RemoveField(model_name="flow", name="is_active")],
            database_operations=[migrations.RunSQL("ALTER TABLE flows_flow ALTER COLUMN is_active SET DEFAULT TRUE")],
        ),
    ]
