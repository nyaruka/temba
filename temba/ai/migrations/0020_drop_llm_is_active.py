from django.db import migrations


class Migration(migrations.Migration):
    dependencies = [("ai", "0019_remove_llm_is_active")]

    # anything that cleared is_active without setting deleted_on is caught up before the column goes
    operations = [
        migrations.RunSQL(
            """
            UPDATE ai_llm SET deleted_on = modified_on WHERE NOT is_active AND deleted_on IS NULL;
            ALTER TABLE ai_llm DROP COLUMN is_active;
            """
        )
    ]
