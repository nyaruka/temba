from django.db import migrations


def remove_request_logs_app(apps, schema_editor):
    ContentType = apps.get_model("contenttypes", "ContentType")
    Permission = apps.get_model("auth", "Permission")

    Permission.objects.filter(content_type__app_label="request_logs").delete()
    ContentType.objects.filter(app_label="request_logs").delete()

    schema_editor.execute("DELETE FROM django_migrations WHERE app = 'request_logs'")


class Migration(migrations.Migration):
    dependencies = [
        ("auth", "0012_alter_user_first_name_max_length"),
        ("contenttypes", "0002_remove_content_type_name"),
        ("flows", "0428_drop_flowstart_org_created_index"),
    ]

    operations = [
        # dropping the table's foreign keys locks the org, flow and channel tables it references
        migrations.RunSQL("SET LOCAL lock_timeout = '5s'"),
        migrations.RunSQL("DROP TABLE IF EXISTS request_logs_httplog"),
        migrations.RunPython(remove_request_logs_app),
    ]
