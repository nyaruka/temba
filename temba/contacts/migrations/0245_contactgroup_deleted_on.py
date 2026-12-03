from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("contacts", "0244_swap_contact_uuid")]

    operations = [
        migrations.RunSQL("SET LOCAL lock_timeout = '5s'"),
        migrations.AddField(model_name="contactgroup", name="deleted_on", field=models.DateTimeField(null=True)),
    ]
