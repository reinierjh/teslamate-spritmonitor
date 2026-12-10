#!/bin/sh
set -eu

ROOT=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)
WORK=$(mktemp -d "${TMPDIR:-/tmp}/teslamate-spritmonitor-sbom.XXXXXX")
trap 'rm -rf -- "$WORK"' EXIT HUP INT TERM

python3 -m pip install \
  --disable-pip-version-check \
  --no-compile \
  --require-hashes \
  --target "$WORK/site-packages" \
  -r "$ROOT/requirements-sbom.txt"

PYTHONPATH="$WORK/site-packages" \
  python3 -m cyclonedx_py requirements "$ROOT/requirements.txt" \
    --outfile "$WORK/runtime.sbom.json" \
    --schema-version 1.6 \
    --output-format JSON \
    --output-reproducible

python3 - "$WORK/runtime.sbom.json" "$ROOT/requirements.txt" "$ROOT/sbom.cdx.json" <<'PY'
import hashlib
import json
import sys
from pathlib import Path

sbom_path, lock_path, output_path = map(Path, sys.argv[1:])
sbom = json.loads(sbom_path.read_text(encoding="utf-8"))
for component in sbom.get("components", []):
    # CycloneDX's requirements converter copies entire lock lines into descriptions, including
    # every platform hash. Those are lock metadata, not package descriptions; the lock digest
    # below ties this BOM back to the full hashed lockfile.
    if component.get("description", "").startswith("requirements line "):
        component.pop("description", None)
properties = sbom.setdefault("metadata", {}).setdefault("properties", [])
properties.extend([
    {
        "name": "scope:runtime-python-dependencies",
        "value": "Exact application dependencies from the hashed requirements.txt; excludes Python standard library and tools preinstalled in the base image (for example pip), and is not an OS package inventory.",
    },
    {
        "name": "scope:runtime-python-version",
        "value": "3.12 (Docker runtime line)",
    },
    {
        "name": "scope:base-image",
        "value": "python:3.12-slim@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016",
    },
    {
        "name": "scope:base-image-limitations",
        "value": "The pinned base image is identified but its Debian/OS packages and image-layer contents are not included in this Python dependency SBOM.",
    },
    {
        "name": "scope:runtime-lock-sha256",
        "value": hashlib.sha256(lock_path.read_bytes()).hexdigest(),
    },
])
sbom["metadata"]["properties"] = sorted(properties, key=lambda item: item["name"])
output_path.write_text(
    json.dumps(sbom, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
    encoding="utf-8",
)
PY
