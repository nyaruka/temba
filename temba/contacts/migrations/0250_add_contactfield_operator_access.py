from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("contacts", "0249_drop_contactgroup_is_active")]

    # operator_access replaces agent_access. Its database default lets the previous release, which doesn't know about
    # it, still insert rows.
    operations = [
        migrations.RunSQL("SET LOCAL lock_timeout = '5s'", migrations.RunSQL.noop),
        migrations.AddField(
            model_name="contactfield",
            name="operator_access",
            field=models.CharField(
                choices=[("N", "Hidden"), ("V", "View"), ("E", "Edit")], db_default="V", default="V", max_length=1
            ),
        ),
    ]
