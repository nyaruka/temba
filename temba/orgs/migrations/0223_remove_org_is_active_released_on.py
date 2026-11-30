from django.db import migrations


class Migration(migrations.Migration):
    dependencies = [("orgs", "0222_org_deleted_on_catchup")]

    # these are only removed from the model state here, with is_active given a database default so that this release's
    # code, which no longer sets it, can still insert rows - a later migration drops the columns
    operations = [
        migrations.SeparateDatabaseAndState(
            state_operations=[
                migrations.RemoveField(model_name="org", name="is_active"),
                migrations.RemoveField(model_name="org", name="released_on"),
            ],
            database_operations=[
                migrations.RunSQL(
                    "ALTER TABLE orgs_org ALTER COLUMN is_active SET DEFAULT TRUE", migrations.RunSQL.noop
                )
            ],
        ),
    ]
