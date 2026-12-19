#!/usr/bin/env bash
# Same isolated gate for local development and CI. Never use the live XDG inventory.
set -euo pipefail
cd "$(dirname "$0")"
PY="${VENV_PY:-./.venv/bin/python}"
RUFF="${RUFF:-./.venv/bin/ruff}"

printf '== 1/4 lint and tests ==\n'
"$RUFF" check src tests scripts
"$PY" -m pytest -o addopts= -q

printf '== 2/4 installed CLI import ==\n'
"$PY" -m appimagectl --version

scratch=$(mktemp -d "${TMPDIR:-/tmp}/appimagectl-verify.XXXXXXXX")
printf 'Verification sandbox: %s\n' "$scratch"
(
    export HOME="$scratch/home" XDG_DATA_HOME="$scratch/data" XDG_CONFIG_HOME="$scratch/config"
    export XDG_CACHE_HOME="$scratch/cache" XDG_STATE_HOME="$scratch/state"
    export APPIMAGECTL_STORE="$scratch/Applications"
    mkdir -m 700 "$HOME"
    fixture=$("$PY" scripts/make_demo_env.py "$scratch/fixture" --fixture-only)
    app() { "$PY" -m appimagectl "$@"; }

    printf '== 3/4 isolated CLI smoke ==\n'
    app --json inspect "$fixture" | "$PY" -c '
import json, sys
info = json.load(sys.stdin)["app"]
assert (info["name"], info["internal_version"], info["metadata_available"]) == ("Smoke", "1.0.0", True)
print("inspect: Smoke 1.0.0 metadata read without executing the file")
'
    app install "$fixture" --dry-run --json | "$PY" -c '
import json, sys
plan = json.load(sys.stdin)["plan"]
assert len(plan["icons"]) == 1 and plan["trash_source"] is None
'
    test ! -e "$APPIMAGECTL_STORE/Smoke-1.0.0.AppImage"
    app install "$fixture" --json | "$PY" -c '
import json, sys
r = json.load(sys.stdin)
assert r["app_id"] == "smoke" and r["installed"]["sha256_verified"]
assert r["validator"] == "valid"
print("install: launcher valid; copy SHA-256 matches source")
'
    app verify smoke
    app doctor

    printf '== 4/4 trash round trip ==\n'
    app uninstall smoke --dry-run
    test -f "$APPIMAGECTL_STORE/Smoke-1.0.0.AppImage"
    app uninstall smoke --json | "$PY" -c '
import json, sys
from pathlib import Path
r = json.load(sys.stdin)
assert Path(r["trashed_binary"]).is_file()
'
    app trash restore Smoke-1.0.0.AppImage --dry-run
    app trash restore Smoke-1.0.0.AppImage
    cmp "$fixture" "$APPIMAGECTL_STORE/Smoke-1.0.0.AppImage"
)
printf 'ALL GATES GREEN\n'
