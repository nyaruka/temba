from django.db import migrations


class Migration(migrations.Migration):
    dependencies = [("contacts", "0235_remove_contactfield_is_active")]

    # anything that cleared is_active without setting deleted_on is caught up before the column goes
    operations = [
        migrations.RunSQL(
            """
            UPDATE contacts_contactfield SET deleted_on = modified_on WHERE NOT is_active AND deleted_on IS NULL;
            ALTER TABLE contacts_contactfield DROP COLUMN is_active;
            """
        )
    ]
