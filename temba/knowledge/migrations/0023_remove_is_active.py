from django.db import migrations


class Migration(migrations.Migration):
    dependencies = [("knowledge", "0022_drop_is_active_indexes")]

    # rows deleted by the previous release while the one adding deleted_on deployed only cleared is_active, and
    # is_active is only removed from the model state, with a database default so this release can still insert rows
    operations = [
        migrations.RunSQL("SET LOCAL lock_timeout = '5s'"),
        migrations.RunSQL(
            """
            UPDATE knowledge_knowledgesource SET deleted_on = modified_on WHERE NOT is_active AND deleted_on IS NULL;
            UPDATE knowledge_article SET deleted_on = modified_on WHERE NOT is_active AND deleted_on IS NULL;
            """
        ),
        migrations.SeparateDatabaseAndState(
            state_operations=[
                migrations.RemoveField(model_name="knowledgesource", name="is_active"),
                migrations.RemoveField(model_name="article", name="is_active"),
            ],
            database_operations=[
                migrations.RunSQL(
                    """
                    ALTER TABLE knowledge_knowledgesource ALTER COLUMN is_active SET DEFAULT TRUE;
                    ALTER TABLE knowledge_article ALTER COLUMN is_active SET DEFAULT TRUE;
                    """
                )
            ],
        ),
    ]
