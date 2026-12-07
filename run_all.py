"""Start the whole system with one command:

    python run_all.py            # services + dashboard
    python run_all.py --sim      # also start the ESP32 simulator (no hardware needed)

Services: agent 8100, telemetry 8101, forecast 8102, dashboard 8501.
Services listen on 0.0.0.0 so the ESP32 on the same Wi-Fi can reach the telemetry API.
"""
from __future__ import annotations

import os
import subprocess
import sys
import time
from pathlib import Path

import requests

ROOT = Path(__file__).resolve().parent
PY = sys.executable

SERVICES = [
    ("telemetry", [PY, "-m", "uvicorn", "services.telemetry_api:app", "--host", "0.0.0.0", "--port", "8101"], "http://127.0.0.1:8101/health"),
    ("forecast", [PY, "-m", "uvicorn", "services.forecast_api:app", "--host", "127.0.0.1", "--port", "8102"], "http://127.0.0.1:8102/health"),
    ("agent", [PY, "-m", "uvicorn", "services.agent_api:app", "--host", "127.0.0.1", "--port", "8100"], "http://127.0.0.1:8100/health"),
]


def wait(url: str, name: str, timeout: float = 60) -> bool:
    t0 = time.time()
    while time.time() - t0 < timeout:
        try:
            if requests.get(url, timeout=2).ok:
                print(f"  [ok] {name}  {url.removesuffix('/health')}")
                return True
        except requests.RequestException:
            pass
        time.sleep(0.5)
    print(f"  [!!] {name} did not start - see logs/{name}.log")
    return False


def main() -> None:
    if not (ROOT / "data" / "telemetry.db").exists() or not (ROOT / "models" / "forecast_A.joblib").exists():
        print("Data or models missing. Run first:\n  python scripts/prepare_data.py\n  python scripts/train_forecast.py")
        sys.exit(1)
    # Fail closed, but help: generate missing local secrets / first accounts instead of using defaults.
    subprocess.run([PY, "scripts/manage_operators.py", "init"], cwd=ROOT, check=True)
    creds = ROOT / "data" / "demo_credentials.txt"
    logs = ROOT / "logs"
    logs.mkdir(exist_ok=True)
    env = os.environ.copy()
    env["PYTHONUTF8"] = "1"
    procs = []
    print("Starting AquaGuard ...")
    for name, cmd, health in SERVICES:
        procs.append(subprocess.Popen(cmd, cwd=ROOT, env=env, stdout=open(logs / f"{name}.log", "w"), stderr=subprocess.STDOUT))
        wait(health, name)
    if "--sim" in sys.argv:
        procs.append(subprocess.Popen([PY, "tools/esp32_simulator.py"], cwd=ROOT, env=env,
                                      stdout=open(logs / "simulator.log", "w"), stderr=subprocess.STDOUT))
        print("  [ok] ESP32 simulator (control it from the dashboard 'المختبر' tab)")
    procs.append(subprocess.Popen([PY, "-m", "streamlit", "run", "app/dashboard.py", "--server.port", "8501",
                                   "--server.headless", "true", "--browser.gatherUsageStats", "false"],
                                  cwd=ROOT, env=env, stdout=open(logs / "dashboard.log", "w"), stderr=subprocess.STDOUT))
    wait("http://127.0.0.1:8501", "dashboard", 90)
    print("\nOpen the dashboard: http://localhost:8501   (Ctrl+C to stop everything)")
    try:
        while True:
            time.sleep(1)
            for p in procs:
                if p.poll() is not None:
                    print(f"A process exited (code {p.returncode}); check logs/.")
                    raise KeyboardInterrupt
    except KeyboardInterrupt:
        print("Stopping ...")
        for p in procs:
            if p.poll() is None:
                p.terminate()
        time.sleep(1)


if __name__ == "__main__":
    main()
