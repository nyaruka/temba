from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("api", "0061_drop_resthook_is_active")]

    operations = [
        migrations.RunSQL("SET LOCAL lock_timeout = '5s'"),
        migrations.AddField(model_name="resthooksubscriber", name="deleted_on", field=models.DateTimeField(null=True)),
    ]
