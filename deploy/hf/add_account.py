"""Create the presenter's supervisor account from the SUPERVISOR_LOGIN Space secret ("username:password").
Runs inside the container at start-up; nothing is printed except the username."""
import os
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from aquaguard import auth  # noqa: E402

raw = os.getenv("SUPERVISOR_LOGIN", "")
if ":" in raw:
    user, pw = raw.split(":", 1)
    ops = auth.load_operators()
    ops[user.strip()] = {"role": "supervisor", "password": auth.hash_password(pw),
                         "created_at": time.strftime("%Y-%m-%d %H:%M:%S"), "active": True}
    auth._save(ops)
    print("presenter account ready:", user.strip())
