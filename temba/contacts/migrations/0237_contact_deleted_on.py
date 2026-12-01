from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("contacts", "0236_drop_contactfield_is_active")]

    operations = [
        migrations.RunSQL("SET LOCAL lock_timeout = '5s'", migrations.RunSQL.noop),
        migrations.AddField(model_name="contact", name="deleted_on", field=models.DateTimeField(null=True)),
    ]
