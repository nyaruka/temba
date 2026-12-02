from django.db import migrations


class Migration(migrations.Migration):
    dependencies = [("campaigns", "0085_remove_campaign_is_active")]

    # anything that cleared is_active without setting deleted_on is caught up before the column goes
    operations = [
        migrations.RunSQL(
            """
            UPDATE campaigns_campaign SET deleted_on = modified_on WHERE NOT is_active AND deleted_on IS NULL;
            ALTER TABLE campaigns_campaign DROP COLUMN is_active;
            """
        )
    ]
