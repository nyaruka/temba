from django.contrib.postgres.operations import AddIndexConcurrently
from django.db import migrations, models


class Migration(migrations.Migration):
    # a plain index build would block writes to the tallies table for its duration, so it's created concurrently
    atomic = False

    dependencies = [
        ("orgs", "0227_drop_invitation_is_active"),
    ]

    operations = [
        AddIndexConcurrently(
            model_name="orgtally",
            index=models.Index(fields=["scope"], name="orgtally_scope"),
        ),
    ]
