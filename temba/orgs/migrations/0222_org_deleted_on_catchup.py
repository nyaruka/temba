from django.db import migrations


class Migration(migrations.Migration):
    dependencies = [("orgs", "0221_org_deleted_on")]

    # catches workspaces released by the previous release while the one that added deleted_on was being deployed
    operations = [
        migrations.RunSQL(
            "UPDATE orgs_org SET deleted_on = COALESCE(released_on, modified_on) WHERE NOT is_active AND deleted_on IS NULL",
            migrations.RunSQL.noop,
        ),
    ]
