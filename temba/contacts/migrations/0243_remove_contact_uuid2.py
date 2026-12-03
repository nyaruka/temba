from django.db import migrations


class Migration(migrations.Migration):
    # Takes uuid2 out of the model state ahead of it replacing uuid, so that code still running while that migration
    # is applied doesn't select a column that no longer exists. The column, its trigger and its constraints stay.

    dependencies = [("contacts", "0242_contact_uuid_constraints")]

    operations = [
        migrations.SeparateDatabaseAndState(
            state_operations=[
                migrations.RemoveConstraint(model_name="contact", name="unique_contact_uuids"),
                migrations.RemoveConstraint(model_name="contact", name="contact_uuid_not_null"),
                migrations.RemoveField(model_name="contact", name="uuid2"),
            ]
        ),
    ]
