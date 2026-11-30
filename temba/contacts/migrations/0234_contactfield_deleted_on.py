from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("contacts", "0233_contact_uuid2")]

    operations = [
        migrations.AddField(model_name="contactfield", name="deleted_on", field=models.DateTimeField(null=True)),
        migrations.RunSQL("UPDATE contacts_contactfield SET deleted_on = modified_on WHERE NOT is_active"),
    ]
