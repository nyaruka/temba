"""
Re-migrates bundled flow exports to the current spec version.

Covers:
  - flow test fixtures in test-data/flows/
  - the shipped sample flows in static/examples/sample_flows.json

Used when bumping Flow.CURRENT_SPEC_VERSION so that imports of these exports don't need to call
mailroom's flow/migrate endpoint just to bring the definitions up to the current spec.

Skips fixtures used to test legacy migration behavior:
  - test-data/flows/legacy/migrations/*  (inputs to FlowMigrationTest)
  - test-data/flows/legacy/invalid/*     (intentionally invalid)
  - test-data/flows/legacy/color_v11.json (tests legacy revision migration UI)
"""

import json
import pathlib
import re

from packaging.version import Version

from django.conf import settings
from django.core.management.base import BaseCommand

from temba.flows.models import Flow
from temba.orgs.models import Org

# explicit non-fixture exports to also migrate
EXTRA_FILES = {
    "static/examples/sample_flows.json",
}

SKIP = {
    "test-data/flows/legacy/color_v11.json",
}
SKIP_DIRS = {
    "test-data/flows/legacy/migrations",
    "test-data/flows/legacy/invalid",
}


def _detect_indent(text: str) -> int:
    m = re.search(r"\n( +)\S", text)
    return len(m.group(1)) if m else 2


class Command(BaseCommand):
    help = "Migrate bundled flow exports (test fixtures and sample flows) to the current flow spec version"

    def handle(self, *args, **options):
        org = Org.objects.first()
        if org is None:
            self.stderr.write("No org found - need at least one org in the DB to run this")
            return

        current = Version(Flow.CURRENT_SPEC_VERSION)

        # anchor to the repo root (parent of the temba package) so the command works from any CWD
        root = pathlib.Path(settings.PROJECT_DIR).parent

        paths = list((root / "test-data/flows").rglob("*.json"))
        paths += [root / p for p in EXTRA_FILES]

        for path in sorted(set(paths)):
            rel = path.relative_to(root).as_posix()
            if rel in SKIP or any(rel.startswith(d) for d in SKIP_DIRS):
                continue

            text = path.read_text()
            indent = _detect_indent(text)
            data = json.loads(text)

            if "version" not in data:
                self.stdout.write(f"SKIP (no version field): {rel}")
                continue

            # skip if all inner flows are already at the current spec version
            inner_versions = [
                Version(str(f.get("spec_version") or f.get("version") or "0")) for f in data.get("flows", [])
            ]
            if inner_versions and all(v >= current for v in inner_versions):
                self.stdout.write(f"SKIP (already current): {rel}")
                continue

            export_version = Version(str(data["version"]))
            self.stdout.write(f"MIGRATE {rel}: export v{export_version} -> spec v{current}")

            try:
                if export_version < Version(Flow.FINAL_LEGACY_VERSION):
                    data = Flow.migrate_legacy_export(org, data, False, export_version)

                data["flows"] = [Flow.migrate_definition(f, flow=None) for f in data["flows"]]
                migrated = data
            except Exception as e:
                self.stderr.write(f"  FAILED: {e}")
                continue

            # keep the export envelope at the current export format - distinct from flow spec_version
            migrated["version"] = Org.CURRENT_EXPORT_VERSION

            # strip the legacy "version" key from each migrated flow def - the migrated form uses
            # "spec_version" only and Flow.migrate_definition treats the presence of "version" as
            # an indicator of a legacy definition needing migration
            for flow_def in migrated.get("flows", []):
                flow_def.pop("version", None)

            path.write_text(json.dumps(migrated, indent=indent) + "\n")
