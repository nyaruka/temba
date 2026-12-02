from django.db import migrations, models

INDEXES = {
    "contacts_live_by_org": "deleted_on IS NULL",
    "contacts_deleted_by_org": "deleted_on IS NOT NULL",
}


def create_sql(name: str, condition: str) -> list[str]:
    # a failed concurrent build leaves an invalid index behind, which is dropped so this can be rerun
    return [
        f"DROP INDEX CONCURRENTLY IF EXISTS {name}",
        f"CREATE INDEX CONCURRENTLY {name} ON contacts_contact (org_id, modified_on DESC, id DESC) WHERE {condition}",
    ]


class Migration(migrations.Migration):
    # replacements for the partial indexes on is_active, built concurrently as the table is too big to lock for the
    # duration. Needs deleted_on backfilled first.
    atomic = False

    dependencies = [("contacts", "0238_backfill_contact_uuid2_and_deleted_on")]

    operations = [
        migrations.SeparateDatabaseAndState(
            state_operations=[
                migrations.AddIndex(
                    model_name="contact",
                    index=models.Index(
                        condition=models.Q(("deleted_on", None)),
                        fields=["org", "-modified_on", "-id"],
                        name="contacts_live_by_org",
                    ),
                ),
                migrations.AddIndex(
                    model_name="contact",
                    index=models.Index(
                        condition=models.Q(("deleted_on__isnull", False)),
                        fields=["org", "-modified_on", "-id"],
                        name="contacts_deleted_by_org",
                    ),
                ),
            ],
            database_operations=[
                # migration tests step back over this inside a transaction, so the reverse is a plain drop
                migrations.RunSQL(create_sql(name, condition), f"DROP INDEX IF EXISTS {name}")
                for name, condition in INDEXES.items()
            ],
        ),
    ]
