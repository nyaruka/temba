from django.db import migrations


def pause_suspended(apps, schema_editor):  # pragma: no cover
    Schedule = apps.get_model("schedules", "Schedule")

    Schedule.objects.filter(org__status="S", is_paused=False).update(is_paused=True)


class Migration(migrations.Migration):
    dependencies = [
        ("orgs", "0225_org_deletes_on"),
        ("schedules", "0031_alter_schedule_id"),
    ]

    operations = [migrations.RunPython(pause_suspended, migrations.RunPython.noop)]
