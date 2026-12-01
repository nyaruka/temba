from django.contrib.postgres.operations import AddIndexConcurrently
from django.db import migrations, models


class Migration(migrations.Migration):
    # replacements for the partial indexes on is_active, built before anything stops writing it. Needs the backfill
    # first, as soft deleted articles keep their slugs.
    atomic = False

    dependencies = [("knowledge", "0020_backfill_deleted_on")]

    operations = [
        AddIndexConcurrently(
            model_name="knowledgesource",
            index=models.Index(
                condition=models.Q(("deleted_on", None), ("status__in", ("P", "F", "I"))),
                fields=["id"],
                name="knowledgesource_worklist",
            ),
        ),
        migrations.SeparateDatabaseAndState(
            state_operations=[
                migrations.AddConstraint(
                    model_name="article",
                    constraint=models.UniqueConstraint(
                        models.F("source"),
                        models.F("slug"),
                        condition=models.Q(("deleted_on", None)),
                        name="unique_article_source_slugs",
                    ),
                ),
            ],
            database_operations=[
                migrations.RunSQL(
                    "CREATE UNIQUE INDEX CONCURRENTLY unique_article_source_slugs ON knowledge_article (source_id, slug) "
                    "WHERE deleted_on IS NULL"
                )
            ],
        ),
    ]
