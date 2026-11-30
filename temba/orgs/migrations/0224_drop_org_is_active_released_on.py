from django.db import migrations


class Migration(migrations.Migration):
    dependencies = [("orgs", "0223_remove_org_is_active_released_on")]

    operations = [migrations.RunSQL("ALTER TABLE orgs_org DROP COLUMN is_active, DROP COLUMN released_on")]
