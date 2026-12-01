from django.db import migrations


class Migration(migrations.Migration):
    dependencies = [("campaigns", "0084_campaign_deleted_on")]

    # rows released by the previous release while the one adding deleted_on deployed only cleared is_active, and
    # is_active is only removed from the model state, with a database default so this release can still insert rows
    operations = [
        migrations.RunSQL(
            "UPDATE campaigns_campaign SET deleted_on = modified_on WHERE NOT is_active AND deleted_on IS NULL"
        ),
        migrations.SeparateDatabaseAndState(
            state_operations=[migrations.RemoveField(model_name="campaign", name="is_active")],
            database_operations=[
                migrations.RunSQL("ALTER TABLE campaigns_campaign ALTER COLUMN is_active SET DEFAULT TRUE")
            ],
        ),
    ]
