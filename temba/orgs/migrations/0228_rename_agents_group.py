from django.db import migrations, models


def rename_agents_group(apps, schema_editor):  # pragma: no cover
    Group = apps.get_model("auth", "Group")

    Group.objects.filter(name="Agents").update(name="Operators")


def reverse(apps, schema_editor):  # pragma: no cover
    Group = apps.get_model("auth", "Group")

    Group.objects.filter(name="Operators").update(name="Agents")


class Migration(migrations.Migration):
    dependencies = [
        ("auth", "0012_alter_user_first_name_max_length"),
        ("orgs", "0227_drop_invitation_is_active"),
    ]

    operations = [
        migrations.AlterField(
            model_name="invitation",
            name="role_code",
            field=models.CharField(
                choices=[("A", "Administrator"), ("E", "Editor"), ("T", "Operator")], default="E", max_length=1
            ),
        ),
        migrations.RunPython(rename_agents_group, reverse),
    ]
