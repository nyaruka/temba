from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("orgs", "0227_drop_invitation_is_active")]

    # the Agents auth group is left for the previous release, which reads the operator role's permissions from it
    # while this one rolls out. The Operators group is created from settings after migrating.
    operations = [
        migrations.AlterField(
            model_name="invitation",
            name="role_code",
            field=models.CharField(
                choices=[("A", "Administrator"), ("E", "Editor"), ("T", "Operator")], default="E", max_length=1
            ),
        ),
    ]
