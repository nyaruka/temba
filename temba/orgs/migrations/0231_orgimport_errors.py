from django.contrib.postgres.fields import ArrayField
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("orgs", "0230_orgimport_error"),
    ]

    operations = [
        migrations.RemoveField(model_name="orgimport", name="error"),
        migrations.AddField(
            model_name="orgimport",
            name="errors",
            field=ArrayField(base_field=models.TextField(), null=True, size=None),
        ),
    ]
