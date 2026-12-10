from django.contrib.postgres.operations import AddIndexConcurrently
from django.db import migrations, models


class Migration(migrations.Migration):
    # a plain index build would block writes to the tallies table for its duration, so it's created concurrently
    atomic = False

    dependencies = [
        ("channels", "0238_drop_channel_is_active"),
    ]

    operations = [
        AddIndexConcurrently(
            model_name="channeltally",
            index=models.Index(fields=["scope"], name="channeltally_scope"),
        ),
    ]
