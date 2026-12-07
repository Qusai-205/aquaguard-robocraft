"""Manage operator accounts and local secrets.

    python scripts/manage_operators.py init            # write random secrets into .env (only missing/weak ones)
                                                       # and create first accounts if there are none
    python scripts/manage_operators.py add NAME ROLE   # ROLE = viewer | operator | supervisor (asks for a password)
    python scripts/manage_operators.py remove NAME
    python scripts/manage_operators.py list

`init` creates one supervisor and one operator with random passwords and writes them to
data/demo_credentials.txt (git-ignored) so the team can log in for the demo. Change or delete
them before any real use. Nothing here is ever committed.
"""
from __future__ import annotations

import getpass
import secrets
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

ENV = ROOT / ".env"
KEYS = {"AQUAGUARD_SECRET_KEY": 48, "AQUAGUARD_OPS_TOKEN": 32, "AQUAGUARD_DEVICE_TOKEN": 24}


def ensure_secrets() -> list[str]:
    from aquaguard.auth import strong
    if not ENV.exists():
        example = ROOT / ".env.example"
        ENV.write_text(example.read_text(encoding="utf-8") if example.exists() else "", encoding="utf-8")
    lines = ENV.read_text(encoding="utf-8").splitlines()
    current = {ln.split("=", 1)[0].strip(): ln.split("=", 1)[1].strip() for ln in lines if "=" in ln and not ln.startswith("#")}
    changed = []
    for key, nbytes in KEYS.items():
        if strong(current.get(key, "")) and (key != "AQUAGUARD_SECRET_KEY" or len(current[key]) >= 32):
            continue
        value = secrets.token_urlsafe(nbytes)
        replaced = False
        for i, ln in enumerate(lines):
            if ln.split("=", 1)[0].strip() == key and not ln.startswith("#"):
                lines[i] = f"{key}={value}"
                replaced = True
        if not replaced:
            lines.append(f"{key}={value}")
        changed.append(key)
    ENV.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return changed


def main() -> None:
    if len(sys.argv) < 2:
        print(__doc__)
        sys.exit(1)
    cmd = sys.argv[1]
    if cmd == "init":
        changed = ensure_secrets()
        print("secrets generated in .env:", ", ".join(changed) if changed else "none (already set)")
        if "AQUAGUARD_DEVICE_TOKEN" in changed:
            print("  -> copy AQUAGUARD_DEVICE_TOKEN from .env into firmware/aquaguard_lab/config.h (DEVICE_TOKEN)")
        from importlib import reload
        from aquaguard import auth, config
        reload(config)
        reload(auth)
        if auth.load_operators():
            print("operators already exist:", ", ".join(auth.load_operators()))
            return
        creds = {"supervisor": secrets.token_urlsafe(9), "operator": secrets.token_urlsafe(9)}
        auth.add_operator("supervisor", "supervisor", creds["supervisor"])
        auth.add_operator("operator", "operator", creds["operator"])
        out = ROOT / "data" / "demo_credentials.txt"
        out.write_text("AquaGuard local demo accounts (generated, not committed). Change them before real use.\n"
                       f"supervisor / {creds['supervisor']}   (approve, isolate lab valve, manual valve, faults)\n"
                       f"operator   / {creds['operator']}   (approve / edit / reject work orders)\n", encoding="utf-8")
        print(f"created accounts 'supervisor' and 'operator'; passwords saved in {out.relative_to(ROOT)}")
        return
    from aquaguard import auth
    if cmd == "add" and len(sys.argv) == 4:
        pw = getpass.getpass("password (min 10 chars): ")
        if pw != getpass.getpass("repeat: "):
            sys.exit("passwords differ")
        auth.add_operator(sys.argv[2], sys.argv[3], pw)
        print("saved")
    elif cmd == "remove" and len(sys.argv) == 3:
        print("removed" if auth.remove_operator(sys.argv[2]) else "no such operator")
    elif cmd == "list":
        for name, o in auth.load_operators().items():
            print(f"{name:20s} {o['role']:11s} active={o.get('active', True)} created {o.get('created_at')}")
    else:
        print(__doc__)
        sys.exit(1)


if __name__ == "__main__":
    main()
