from django.db import migrations


def delete_agents_group(apps, schema_editor):  # pragma: no cover
    Group = apps.get_model("auth", "Group")

    # replaced by the Operators group
    Group.objects.filter(name="Agents").delete()


class Migration(migrations.Migration):
    dependencies = [
        ("auth", "0012_alter_user_first_name_max_length"),
        ("orgs", "0228_alter_invitation_role_code"),
    ]

    operations = [migrations.RunPython(delete_agents_group, migrations.RunPython.noop)]
