"""Read model registries without running tasks or accessing credential files.

Registry presence is evidence of a model ID, not authentication/quota readiness.
"""
import argparse
from datetime import datetime, timezone
import json
from pathlib import Path
import shutil
import subprocess
import sys

from .catalog_schema import json_loads_bounded, json_text


def parse_models(executor, output):
    models = []
    for line in output.splitlines():
        if executor == "agy":
            if "\t" not in line:
                continue
            model = line.split("\t", 1)[0].strip()
        else:
            model = line.strip()
            if "/" not in model or any(c.isspace() for c in model):
                continue
        if model and model not in models:
            models.append(model)
    return [{"model": model} for model in models]


def collect():
    result = {"observed_at": datetime.now(timezone.utc).isoformat(), "executors": {}}
    for executor in ("codex", "agy", "opencode"):
        record = {"installed": bool(shutil.which(executor)), "models": [],
                  "execution_readiness": "unknown"}
        result["executors"][executor] = record
        if not record["installed"]:
            record["status"] = "not_installed"
            continue
        try:
            if executor == "codex":
                cache = json_loads_bounded((Path.home() / ".codex/models_cache.json").read_text(encoding="utf-8"))
                record["source"] = "codex_model_cache"
                record["source_updated_at"] = cache.get("fetched_at")
                record["models"] = [
                    {"model": m["slug"], "efforts": [r["effort"] for r in m.get("supported_reasoning_levels", [])]}
                    for m in cache["models"] if m.get("visibility") == "list"
                ]
            else:
                completed = subprocess.run([executor, "models"], capture_output=True, text=True,
                                           timeout=30, check=True)
                record["source"] = "cli_models"
                record["models"] = parse_models(executor, completed.stdout)
            record["status"] = "observed" if record["models"] else "empty"
        except (OSError, ValueError, KeyError, TypeError, OverflowError, RecursionError, subprocess.SubprocessError):
            record["status"] = "lookup_failed"
            # Never serialize raw subprocess stderr or local cache identity fields.
    return result


def check_catalog(catalog, inventory):
    """Validate candidate IDs, without promoting candidates to available."""
    results = []
    for profile in catalog["profiles"]:
        record = inventory["executors"].get(profile["executor"], {})
        model = next((m for m in record.get("models", []) if m["model"] == profile["model"]), None)
        status = "model_not_observed"
        if model:
            status = "observed"
            if "efforts" in model and profile["effort"] not in model["efforts"]:
                status = "unsupported_effort"
        results.append({"profile_id": profile["id"], "registry_status": status,
                        "availability": profile["availability"]})
    return results


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--catalog", help="Optional candidate catalog to check; never modified")
    args = parser.parse_args()
    try:
        result = collect()
        if args.catalog:
            result["catalog_checks"] = check_catalog(json_loads_bounded(Path(args.catalog).read_text(encoding="utf-8")), result)
    except (OSError, ValueError, KeyError, TypeError, OverflowError, RecursionError):
        print(json.dumps({"status": "error", "reason_codes": ["invalid_inventory_input"]}))
        return 1
    print(json_text(result, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
