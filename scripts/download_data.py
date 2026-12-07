"""Download the BattLeDIM dataset files AquaGuard uses (about 90 MB) from Zenodo.

Source: Vrachimis S. G. et al., "Dataset of BattLeDIM", Zenodo, 2020, doi:10.5281/zenodo.4017659 (open, CC-BY).
Run:  python scripts/download_data.py
"""
from __future__ import annotations

import sys
import time
from pathlib import Path

import requests

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from aquaguard import config  # noqa: E402

RECORD = "https://zenodo.org/api/records/4017659"
ALT = "https://zenodo.org/records/4017659/files/{name}?download=1"     # same file, Zenodo's public download link
RETRY_STATUS = {429, 500, 502, 503, 504}


def get(url: str, **kw) -> requests.Response:
    """GET with retries: Zenodo sometimes answers 5xx/429 to CI runners for a while."""
    for attempt in range(6):
        try:
            r = requests.get(url, **kw)
            if r.status_code not in RETRY_STATUS:
                r.raise_for_status()
                return r
            r.close()
            why = f"HTTP {r.status_code}"
        except (requests.ConnectionError, requests.Timeout) as exc:
            why = exc.__class__.__name__
        wait = min(60, 5 * 2 ** attempt)
        print(f"     {why} from {url.split('/files/')[-1] or url}; retry in {wait}s", flush=True)
        time.sleep(wait)
    raise SystemExit(f"download failed after retries: {url}")
FILES = ["README.txt", "dataset_configuration.yaml", "L-TOWN.inp",
         "2018_SCADA_Flows.csv", "2019_SCADA_Flows.csv", "2018_SCADA_Pressures.csv", "2019_SCADA_Pressures.csv",
         "2018_SCADA_Levels.csv", "2019_SCADA_Levels.csv", "2018_Fixed_Leakages_Report.txt"]


def main() -> None:
    config.RAW_DIR.mkdir(parents=True, exist_ok=True)
    meta = {f["key"]: f for f in get(RECORD, timeout=60).json()["files"]}
    for name in FILES:
        dest = config.RAW_DIR / name
        size = meta[name]["size"]
        if dest.exists() and dest.stat().st_size == size:
            print(f"ok   {name}")
            continue
        for attempt in range(5):
            have = dest.stat().st_size if dest.exists() else 0
            headers = {"Range": f"bytes={have}-"} if have else {}
            url = meta[name]["links"]["self"] if attempt % 2 == 0 else ALT.format(name=name)
            with get(url, headers=headers, stream=True, timeout=120) as r:
                mode = "ab" if have and r.status_code == 206 else "wb"
                with open(dest, mode) as fh:
                    for chunk in r.iter_content(1 << 20):
                        fh.write(chunk)
            if dest.stat().st_size == size:
                break
            print(f"     resuming {name} ({dest.stat().st_size}/{size})")
        print(("ok   " if dest.stat().st_size == size else "FAIL ") + name)


if __name__ == "__main__":
    main()
