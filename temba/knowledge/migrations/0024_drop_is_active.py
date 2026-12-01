from django.db import migrations


class Migration(migrations.Migration):
    dependencies = [("knowledge", "0023_remove_is_active")]

    # anything that cleared is_active without setting deleted_on is caught up before the columns go
    operations = [
        migrations.RunSQL("SET LOCAL lock_timeout = '5s'"),
        migrations.RunSQL(
            """
            UPDATE knowledge_knowledgesource SET deleted_on = modified_on WHERE NOT is_active AND deleted_on IS NULL;
            UPDATE knowledge_article SET deleted_on = modified_on WHERE NOT is_active AND deleted_on IS NULL;
            ALTER TABLE knowledge_knowledgesource DROP COLUMN is_active;
            ALTER TABLE knowledge_article DROP COLUMN is_active;
            """
        ),
    ]
