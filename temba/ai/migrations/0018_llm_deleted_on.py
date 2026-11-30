from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("ai", "0017_drop_llmcount")]

    operations = [
        migrations.AddField(model_name="llm", name="deleted_on", field=models.DateTimeField(null=True)),
        migrations.RunSQL("UPDATE ai_llm SET deleted_on = modified_on WHERE NOT is_active"),
    ]
