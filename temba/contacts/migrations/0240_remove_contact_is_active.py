from django.db import migrations

# contact system groups are kept up to date from deleted_on rather than is_active
SQL = """
----------------------------------------------------------------------
-- Trigger procedure to update contact system groups on column changes
----------------------------------------------------------------------
CREATE OR REPLACE FUNCTION update_contact_system_groups() RETURNS TRIGGER AS $$
BEGIN
  -- new contact added
  IF TG_OP = 'INSERT' AND NEW.deleted_on IS NULL THEN
    IF NEW.status = 'A' THEN
      PERFORM contact_toggle_system_group(NEW, 'A', true);
    ELSIF NEW.status = 'B' THEN
      PERFORM contact_toggle_system_group(NEW, 'B', true);
    ELSIF NEW.status = 'S' THEN
      PERFORM contact_toggle_system_group(NEW, 'S', true);
    ELSIF NEW.status = 'V' THEN
      PERFORM contact_toggle_system_group(NEW, 'V', true);
    END IF;
  END IF;

  -- existing contact updated
  IF TG_OP = 'UPDATE' THEN
    -- do nothing for deleted contacts
    IF OLD.deleted_on IS NOT NULL AND NEW.deleted_on IS NOT NULL THEN
      RETURN NULL;
    END IF;

    IF OLD.status != NEW.status THEN
      PERFORM contact_toggle_system_group(NEW, OLD.status, false);
      PERFORM contact_toggle_system_group(NEW, NEW.status, true);
    END IF;

    -- is being deleted
    IF OLD.deleted_on IS NULL AND NEW.deleted_on IS NOT NULL THEN
      PERFORM contact_toggle_system_group(NEW, 'A', false);
      PERFORM contact_toggle_system_group(NEW, 'B', false);
      PERFORM contact_toggle_system_group(NEW, 'S', false);
      PERFORM contact_toggle_system_group(NEW, 'V', false);
    END IF;

    -- is being undeleted
    IF OLD.deleted_on IS NOT NULL AND NEW.deleted_on IS NULL THEN
      PERFORM contact_toggle_system_group(NEW, NEW.status, true);
    END IF;
  END IF;

  RETURN NULL;
END;
$$ LANGUAGE plpgsql;
"""


class Migration(migrations.Migration):
    dependencies = [("contacts", "0239_contact_deleted_on_indexes")]

    # is_active is only removed from the model state, with a database default so this release can still insert rows.
    # Its indexes stay until the column is dropped, as the previous release reads them while this one deploys. The
    # reverses are no-ops only so that migration tests can step back over this.
    operations = [
        migrations.RunSQL("SET LOCAL lock_timeout = '5s'", migrations.RunSQL.noop),
        migrations.RunSQL(SQL, migrations.RunSQL.noop),
        migrations.SeparateDatabaseAndState(
            state_operations=[
                migrations.RemoveIndex(model_name="contact", name="contacts_by_org"),
                migrations.RemoveIndex(model_name="contact", name="contacts_by_org_deleted"),
                migrations.RemoveField(model_name="contact", name="is_active"),
            ],
            database_operations=[
                migrations.RunSQL(
                    "ALTER TABLE contacts_contact ALTER COLUMN is_active SET DEFAULT TRUE", migrations.RunSQL.noop
                )
            ],
        ),
    ]
