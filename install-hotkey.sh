#!/usr/bin/env bash
# Register the Alt+Z GNOME custom shortcut that runs ~/strata-overlay/toggle.
# Idempotent; safe to re-run. Uninstall hint is printed at the end.
set -euo pipefail

BASE="org.gnome.settings-daemon.plugins.media-keys"          # holds the custom-keybindings array
ENTRY="org.gnome.settings-daemon.plugins.media-keys.custom-keybinding"  # relocatable per-shortcut schema
ACC="<Alt>z"
CMD="$HOME/strata-overlay/toggle"

python3 - "$BASE" "$ENTRY" "$ACC" "$CMD" <<'PY'
import ast
import subprocess
import sys

base, entry, acc, cmd = sys.argv[1], sys.argv[2], sys.argv[3], sys.argv[4]

def g(schema_path, key):
    return subprocess.check_output(["gsettings", "get", schema_path, key], text=True).strip()

def s(schema_path, key, value):
    subprocess.check_call(["gsettings", "set", schema_path, key, value])

lst = ast.literal_eval(g(base, "custom-keybindings"))

# refuse to clobber an existing Alt+Z binding
for p in lst:
    if g(f"{entry}:{p}", "binding").lower() == acc.lower():
        print(f"ERROR: {acc} is already bound to another shortcut")
        sys.exit(1)

# first free custom index
used = {p.rstrip("/").split("/")[-1] for p in lst}
for i in range(10):
    name = f"custom{i}"
    if name not in used:
        break
else:
    print("ERROR: no free custom-keybinding slot")
    sys.exit(1)

path = f"/org/gnome/settings-daemon/plugins/media-keys/custom-keybindings/custom{i}/"
old_repr = repr(lst)
s(base, "custom-keybindings", repr(lst + [path]))
s(f"{entry}:{path}", "name", "Strata Overlay")
s(f"{entry}:{path}", "command", f"/usr/bin/env bash {cmd}")
s(f"{entry}:{path}", "binding", acc)
print(f"registered {acc} -> {cmd} at {entry}:{path}")
print(f"uninstall: gsettings set {base} custom-keybindings {old_repr}")
PY