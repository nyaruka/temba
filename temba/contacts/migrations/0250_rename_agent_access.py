from django.db import migrations


class Migration(migrations.Migration):
    dependencies = [("contacts", "0249_drop_contactgroup_is_active")]

    operations = [
        migrations.RunSQL("SET LOCAL lock_timeout = '5s'", migrations.RunSQL.noop),
        migrations.RenameField(model_name="contactfield", old_name="agent_access", new_name="operator_access"),
    ]
