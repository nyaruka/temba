from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("api", "0058_drop_apitoken_is_active")]

    operations = [
        migrations.AddField(model_name="resthook", name="deleted_on", field=models.DateTimeField(null=True)),
        migrations.RunSQL("UPDATE api_resthook SET deleted_on = modified_on WHERE NOT is_active"),
    ]
