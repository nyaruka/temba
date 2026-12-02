from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("knowledge", "0018_knowledgesource_unready")]

    operations = [
        migrations.RunSQL("SET LOCAL lock_timeout = '5s'"),
        migrations.AddField(model_name="knowledgesource", name="deleted_on", field=models.DateTimeField(null=True)),
        migrations.AddField(model_name="article", name="deleted_on", field=models.DateTimeField(null=True)),
    ]
