#!/usr/bin/env bash
# Runtime setup for the Space. Secrets come from Space settings as environment variables, never from the repo.
set -e
cd "$(dirname "$0")/../.."
python scripts/manage_operators.py init          # random session/device secrets + local accounts (inside the container only)
python deploy/hf/add_account.py                   # optional presenter account from the SUPERVISOR_LOGIN Space secret
exec python -u run_all.py --sim
