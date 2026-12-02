from django.db import migrations, models


class Migration(migrations.Migration):
    # The new index is built concurrently, before the old one is dropped, because messages take constant writes. Any
    # existing new index is dropped first so that an invalid one left by a failed build doesn't stop the migration being
    # re-run. Installations large enough to care can run the following ahead of the deploy, and fake this migration:
    #
    #   CREATE UNIQUE INDEX CONCURRENTLY "msgs_incoming_external_identifiers" ON msgs_msg ("channel_id", "external_identifier") WHERE "direction" = 'I' AND "external_identifier" IS NOT NULL;
    #   DROP INDEX CONCURRENTLY "unique_msgs_external_identifiers";
    #
    atomic = False

    dependencies = [
        ("msgs", "0339_drop_label_is_active"),
    ]

    operations = [
        migrations.RunSQL('DROP INDEX CONCURRENTLY IF EXISTS "msgs_incoming_external_identifiers"'),
        migrations.RunSQL(
            sql="""CREATE UNIQUE INDEX CONCURRENTLY "msgs_incoming_external_identifiers" ON msgs_msg ("channel_id", "external_identifier") WHERE "direction" = 'I' AND "external_identifier" IS NOT NULL""",
            state_operations=[
                migrations.AddConstraint(
                    model_name="msg",
                    constraint=models.UniqueConstraint(
                        condition=models.Q(("direction", "I"), ("external_identifier__isnull", False)),
                        fields=("channel", "external_identifier"),
                        name="msgs_incoming_external_identifiers",
                    ),
                ),
            ],
        ),
        migrations.RunSQL(
            sql='DROP INDEX CONCURRENTLY IF EXISTS "unique_msgs_external_identifiers"',
            state_operations=[
                migrations.RemoveConstraint(model_name="msg", name="unique_msgs_external_identifiers"),
            ],
        ),
    ]
