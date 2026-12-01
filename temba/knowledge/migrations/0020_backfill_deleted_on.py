from django.db import migrations


class Migration(migrations.Migration):
    dependencies = [("knowledge", "0019_knowledgesource_article_deleted_on")]

    operations = [
        migrations.RunSQL(
            """
            UPDATE knowledge_knowledgesource SET deleted_on = modified_on WHERE NOT is_active AND deleted_on IS NULL;
            UPDATE knowledge_article SET deleted_on = modified_on WHERE NOT is_active AND deleted_on IS NULL;
            """
        )
    ]
