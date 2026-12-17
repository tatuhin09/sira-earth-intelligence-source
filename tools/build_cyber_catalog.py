"""Reproduce the offline CSF subset from the pinned public NIST OSCAL JSON."""
import argparse
from hashlib import sha256
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from sira.storage import write_json

REVISION = "f0de6d8d8c059d374f15e0ae07508d82e370fc1d"
SOURCE = f"https://github.com/usnistgov/oscal-content/blob/{REVISION}/nist.gov/CSF/v2.0/json/NIST_CSF_v2.0_catalog.json"
SOURCE_SHA256 = "0ac12904a4bcd877ec91be8e7ddc27278c88b0088c7db77d60ee24918e2563e2"
OUTPUT = ROOT / "src/sira/cyber_csf.json"


def active(control):
    return not any(prop["name"] == "status" and prop["value"] == "withdrawn"
                   for prop in control.get("props", []))


def build(raw):
    if sha256(raw).hexdigest() != SOURCE_SHA256:
        raise ValueError("Unexpected NIST source digest")
    catalog = json.loads(raw)["catalog"]
    outcomes = {}
    for group in catalog["groups"]:
        for category in filter(active, group["controls"]):
            for control in filter(active, category["controls"]):
                statement, = [p for p in control["parts"] if p["name"] == "statement"]
                outcomes[control["id"]] = {
                    "function": group["title"],
                    "category": category["title"],
                    "statement": statement["prose"],
                    "examples": {p["id"]: p["prose"] for p in control["parts"]
                                 if p.get("class") == "example"},
                }
    if len(outcomes) != 106 or sum(len(r["examples"]) for r in outcomes.values()) != 363:
        raise ValueError("Incomplete CSF extract")
    return {"source": SOURCE, "source_sha256": SOURCE_SHA256, "license": "CC0-1.0",
            "catalog_version": catalog["metadata"]["version"], "outcomes": outcomes}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("catalog", type=Path)
    args = parser.parse_args()
    write_json(OUTPUT, build(args.catalog.read_bytes()))
    print(sha256(OUTPUT.read_bytes()).hexdigest())
