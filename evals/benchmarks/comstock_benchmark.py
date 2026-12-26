# -*- coding: utf-8 -*-
"""NREL ComStock / 园区负荷公开真数据可复现基准脚本（不进默认离线 CI）。"""
from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from src.agents.load_forecast_agent import LoadForecastAgent, NaiveBaselineForecaster
from src.agents.storage_optimization_agent import StorageOptimizationAgent
from src.data.data_loader import load_load_data
from src.data.upload_adapter import adapt_uploaded_data, validate_load_dataset
from src.utils.config import CONFIG


def run_benchmark(csv_path: str | None = None, max_days: int = 5) -> dict:
    if csv_path:
        raw = pd.read_csv(csv_path)
        df = adapt_uploaded_data(raw)
        source = csv_path
        source_mode = "EXTERNAL_CSV"
    else:
        df = load_load_data()
        source = "builtin-demo"
        source_mode = "SIMULATED_DEMO"

    quality = validate_load_dataset(df)
    ts = pd.to_datetime(df["timestamp"])
    dates = sorted(ts.dt.date.unique())[:max_days]
    opt = StorageOptimizationAgent(CONFIG)

    rows = []
    for d in dates:
        day = df[ts.dt.date == d].sort_values("timestamp")
        if len(day) != CONFIG.battery.num_steps:
            continue
        prices = day["price_yuan_per_kwh"].to_numpy(dtype=float)
        amb = day["ambient_temp_c"].to_numpy(dtype=float)
        loads = day["load_kw"].to_numpy(dtype=float)
        # 严格因果滚动需量峰值估计：仅使用目标日之前的历史数据；首日无历史时回退事前合同需量
        hist_before = df[ts.dt.date < d]["load_kw"]
        causal_demand_cap_kw = (
            float(hist_before.max()) if not hist_before.empty else float(CONFIG.demand.contract_demand_kw)
        )
        demand_cap_relaxed = False
        t0 = time.perf_counter()
        try:
            r_opt = opt.optimize(
                price_profile=prices, ambient_temp_profile=amb,
                load_profile_kw=loads, demand_cap_kw=causal_demand_cap_kw, include_thermal_constraint=True,
            )
        except ValueError:
            demand_cap_relaxed = True
            r_opt = opt.optimize(
                price_profile=prices, ambient_temp_profile=amb, include_thermal_constraint=True,
            )
        ms = (time.perf_counter() - t0) * 1000.0
        try:
            r_not = opt.optimize(
                price_profile=prices, ambient_temp_profile=amb,
                load_profile_kw=loads, demand_cap_kw=causal_demand_cap_kw, include_thermal_constraint=False,
            )
        except ValueError:
            r_not = opt.optimize(
                price_profile=prices, ambient_temp_profile=amb, include_thermal_constraint=False,
            )
        r_base = opt.baseline_strategy(price_profile=prices, ambient_temp_profile=amb)
        fc_agent = LoadForecastAgent(CONFIG)
        fc_res = fc_agent.predict(df, str(d))
        naive_mape = NaiveBaselineForecaster().evaluate(df, str(d))
        rows.append({
            "date": str(d),
            "weekday": pd.to_datetime(str(d)).day_name()[:3],
            "load_min_kw": round(float(loads.min()), 1),
            "load_mean_kw": round(float(loads.mean()), 1),
            "load_max_kw": round(float(loads.max()), 1),
            "causal_demand_cap_kw": round(causal_demand_cap_kw, 1),
            "demand_cap_relaxed": demand_cap_relaxed,
            "solve_ms": round(ms, 1),
            "opt_net_yuan": r_opt.net_revenue_yuan,
            "no_thermal_net_yuan": r_not.net_revenue_yuan,
            "baseline_net_yuan": r_base.net_revenue_yuan,
            "opt_max_temp_c": r_opt.max_battery_temp_c,
            "forecast_mape_pct": fc_res.mape,
            "naive_mape_pct": round(naive_mape, 2),
            "forecast_fallback": bool(fc_res.fallback_reason),
        })
    return {"source": source, "source_mode": source_mode, "quality": quality, "days": rows}


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--csv", default=None)
    ap.add_argument("--max-days", type=int, default=5)
    ap.add_argument("--out", default=None)
    args = ap.parse_args()
    rep = run_benchmark(args.csv, max_days=args.max_days)
    text = json.dumps(rep, ensure_ascii=False, indent=2)
    if args.out:
        Path(args.out).write_text(text, encoding="utf-8")
    print(text)


if __name__ == "__main__":
    main()
