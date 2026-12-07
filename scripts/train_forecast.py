"""Train the demand-forecast models (LightGBM quantile regression) for zones A and C.

Training data: BattLeDIM 2018 (historical year). Test: Jan-Feb 2019, before most 2019 leaks.
Each zone gets three models: q10, q50, q90, so the agent receives a band, not a single number.

Run:  python scripts/train_forecast.py
"""
from __future__ import annotations

import json
import sys
from datetime import datetime
from pathlib import Path

import joblib
import lightgbm as lgb
import numpy as np
import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from aquaguard import analytics, config  # noqa: E402
from aquaguard.forecasting import QUANTILES, make_features  # noqa: E402


def main() -> None:
    report = {}
    for zone in ("A", "C"):
        print(f"Zone {zone}: building hourly demand 2018-2019 ...")
        y = analytics.zone_demand(zone, datetime(2018, 1, 1), datetime(2019, 12, 31, 23, 55), "1h").dropna()
        X = make_features(y)
        data = X.join(y.rename("y")).dropna()
        train = data[data.index < "2019-01-01"]
        test = data[(data.index >= "2019-01-01") & (data.index < "2019-01-15")]  # before the first 2019 leak (Jan 15)

        def fit(df):
            ms = {}
            for q in QUANTILES:
                m = lgb.LGBMRegressor(objective="quantile", alpha=q, n_estimators=400, learning_rate=0.05,
                                      num_leaves=31, min_child_samples=20, verbose=-1)
                m.fit(df.drop(columns="y"), df["y"])
                ms[q] = m
            return ms

        # Band calibration (split-conformal style): fit on Jan-Oct 2018, measure on Nov-Dec 2018,
        # and find the factor k that makes the p10..p90 band hold 80% of hours.
        fit_part, cal_part = train[train.index < "2018-11-01"], train[train.index >= "2018-11-01"]
        cal_models = fit(fit_part)
        cp = {q: cal_models[q].predict(cal_part.drop(columns="y")) for q in QUANTILES}
        k = 1.0
        for k in np.arange(1.0, 4.01, 0.05):
            lo = cp[0.5] - k * (cp[0.5] - cp[0.1])
            hi = cp[0.5] + k * (cp[0.9] - cp[0.5])
            if np.mean((cal_part["y"] >= lo) & (cal_part["y"] <= hi)) >= 0.8:
                break
        models = fit(train)
        raw = {q: models[q].predict(test.drop(columns="y")) for q in QUANTILES}
        pred = {0.5: raw[0.5], 0.1: raw[0.5] - k * (raw[0.5] - raw[0.1]), 0.9: raw[0.5] + k * (raw[0.9] - raw[0.5])}
        mae = float(np.mean(np.abs(pred[0.5] - test["y"])))
        mape = float(np.mean(np.abs(pred[0.5] - test["y"]) / test["y"].clip(lower=1))) * 100
        coverage = float(np.mean((test["y"] >= pred[0.1]) & (test["y"] <= pred[0.9])))
        joblib.dump({"models": models, "features": list(train.drop(columns="y").columns), "band_scale": float(k),
                     "trained_on": "BattLeDIM 2018 hourly zone inflow", "zone": zone}, config.MODELS_DIR / f"forecast_{zone}.joblib")
        report[zone] = {"train_rows": len(train), "test_rows": len(test), "test_window": "2019-01-01..2019-01-14",
                        "band_scale_k": round(float(k), 2),
                        "mae_m3h": round(mae, 2), "mape_pct": round(mape, 1),
                        "p10_p90_coverage": round(coverage, 2), "mean_demand_m3h": round(float(test["y"].mean()), 1)}
        print(zone, report[zone])
    (config.MODELS_DIR / "forecast_report.json").write_text(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
