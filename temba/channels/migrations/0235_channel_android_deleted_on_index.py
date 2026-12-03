from django.contrib.postgres.operations import AddIndexConcurrently
from django.db import migrations, models


class Migration(migrations.Migration):
    atomic = False

    dependencies = [("channels", "0234_backfill_channel_deleted_on")]

    operations = [
        AddIndexConcurrently(
            model_name="channel",
            index=models.Index(
                condition=models.Q(("channel_type", "A"), ("deleted_on", None), ("last_seen__isnull", False)),
                fields=["last_seen"],
                name="channels_android_by_last_seen",
            ),
        ),
    ]
