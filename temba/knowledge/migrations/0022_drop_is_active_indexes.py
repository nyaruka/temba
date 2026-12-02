from django.contrib.postgres.operations import RemoveIndexConcurrently
from django.db import migrations


class Migration(migrations.Migration):
    # the deleted_on replacements already exist, so dropping these never leaves the worklist unindexed or slugs
    # unprotected
    atomic = False

    dependencies = [("knowledge", "0021_deleted_on_indexes")]

    operations = [
        RemoveIndexConcurrently(model_name="knowledgesource", name="knowledgesource_unready"),
        migrations.SeparateDatabaseAndState(
            state_operations=[migrations.RemoveConstraint(model_name="article", name="unique_article_slugs")],
            database_operations=[migrations.RunSQL("DROP INDEX CONCURRENTLY IF EXISTS unique_article_slugs")],
        ),
    ]
