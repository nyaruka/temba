from django.db import migrations, models

INDEXES = {
    "msgs_broadcasts_by_org": ("org_id, created_on DESC, id DESC", "schedule_id IS NULL AND deleted_on IS NULL"),
    "msgs_broadcasts_sched_by_org": ("org_id, created_on DESC", "schedule_id IS NOT NULL AND deleted_on IS NULL"),
}


def create_sql(name: str, columns: str, condition: str) -> list[str]:
    # a failed concurrent build leaves an invalid index behind, which is dropped so this can be rerun
    return [
        f"DROP INDEX CONCURRENTLY IF EXISTS {name}",
        f"CREATE INDEX CONCURRENTLY {name} ON msgs_broadcast ({columns}) WHERE {condition}",
    ]


class Migration(migrations.Migration):
    # replacements for the partial indexes on is_active, which stay until the column is dropped as the previous
    # release reads them while this one deploys
    atomic = False

    dependencies = [("msgs", "0341_backfill_broadcast_deleted_on")]

    operations = [
        migrations.SeparateDatabaseAndState(
            state_operations=[
                migrations.AddIndex(
                    model_name="broadcast",
                    index=models.Index(
                        condition=models.Q(("deleted_on__isnull", True), ("schedule__isnull", True)),
                        fields=["org", "-created_on", "-id"],
                        name="msgs_broadcasts_by_org",
                    ),
                ),
                migrations.AddIndex(
                    model_name="broadcast",
                    index=models.Index(
                        condition=models.Q(("deleted_on__isnull", True), ("schedule__isnull", False)),
                        fields=["org", "-created_on"],
                        name="msgs_broadcasts_sched_by_org",
                    ),
                ),
            ],
            database_operations=[
                migrations.RunSQL(create_sql(name, columns, condition))
                for name, (columns, condition) in INDEXES.items()
            ],
        ),
    ]
