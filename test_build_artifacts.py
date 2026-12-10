import hashlib
import json
import re
from pathlib import Path


ROOT = Path(__file__).resolve().parent


def _locked_versions() -> dict[str, str]:
    packages = {}
    for line in (ROOT / "requirements.txt").read_text(encoding="utf-8").splitlines():
        match = re.match(r"^([A-Za-z0-9_.-]+)(?:\[[^]]+\])?==([^\\\s]+)", line.strip())
        if match:
            normalized_name = re.sub(r"[-_.]+", "-", match.group(1)).lower()
            packages[normalized_name] = match.group(2)
    return packages


def test_cyclonedx_sbom_matches_runtime_lock_and_base_image():
    sbom = json.loads((ROOT / "sbom.cdx.json").read_text(encoding="utf-8"))
    assert sbom["bomFormat"] == "CycloneDX"
    assert sbom["specVersion"] == "1.6"

    components = {
        re.sub(r"[-_.]+", "-", item["name"]).lower(): item["version"]
        for item in sbom["components"]
    }
    assert components == _locked_versions()

    properties = {item["name"]: item["value"] for item in sbom["metadata"]["properties"]}
    lock_hash = hashlib.sha256((ROOT / "requirements.txt").read_bytes()).hexdigest()
    assert properties["scope:runtime-lock-sha256"] == lock_hash
    dockerfile = (ROOT / "Dockerfile").read_text(encoding="utf-8")
    assert properties["scope:base-image"].split("@", 1)[1] in dockerfile
    assert "not an OS package inventory" in properties["scope:runtime-python-dependencies"]
    assert "tools preinstalled in the base image" in properties["scope:runtime-python-dependencies"]
