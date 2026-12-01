from django.contrib.postgres.operations import AddIndexConcurrently
from django.db import migrations, models


class Migration(migrations.Migration):
    # replacements for the partial indexes on is_active, built before anything stops writing it. Needs the backfill
    # first, as deleted articles keep their slugs.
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
            # catches up articles the previous release deleted since the backfill, as they'd clash with live ones on
            # their slugs, and drops any invalid index left by a failed build so this can be rerun
            database_operations=[
                migrations.RunSQL(
                    [
                        "UPDATE knowledge_article SET deleted_on = modified_on WHERE NOT is_active AND deleted_on IS NULL",
                        "DROP INDEX CONCURRENTLY IF EXISTS unique_article_source_slugs",
                        "CREATE UNIQUE INDEX CONCURRENTLY unique_article_source_slugs ON knowledge_article "
                        "(source_id, slug) WHERE deleted_on IS NULL",
                    ]
                )
            ],
        ),
    ]
