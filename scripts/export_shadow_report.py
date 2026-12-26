# -*- coding: utf-8 -*-
"""30 天影子模式证据包导出脚本（从 TSStore 导出 Markdown 摘要报告与 CSV 明细）。"""
from __future__ import annotations

import argparse
import csv
import json
import sqlite3
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src.data.ts_store import TSStore  # noqa: E402


def export_shadow_report(
    db_path: str | Path,
    out_dir: str | Path,
    *,
    site_id: str = "default",
    expected_steps: Optional[int] = None,
    min_comm_availability_pct: float = 99.5,
) -> Dict[str, Any]:
    """读取 TSStore 证据并生成 shadow_report.md 与 shadow_details.csv。"""
    db = Path(db_path)
    if not db.exists():
        raise FileNotFoundError(f"未找到 TSStore 数据库：{db}")
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)

    store = TSStore(str(db))
    try:
        audit_ok, audit_count = store.verify_audit_chain()
    finally:
        store.close()

    con = sqlite3.connect(str(db))
    con.row_factory = sqlite3.Row
    try:
        meters = [
            dict(r)
            for r in con.execute(
                "SELECT ts, load_kw, price_yuan_per_kwh, ambient_temp_c, source "
                "FROM meter_series WHERE site_id=? ORDER BY ts ASC",
                (site_id,),
            ).fetchall()
        ]
        runs = [
            dict(r)
            for r in con.execute(
                "SELECT run_id, date, caliber_version, report_json, created_at "
                "FROM dispatch_runs WHERE site_id=? ORDER BY created_at ASC",
                (site_id,),
            ).fetchall()
        ]
        run_ids = [str(r["run_id"]) for r in runs]
        shadows: List[Dict[str, Any]] = []
        if run_ids:
            ph = ",".join("?" for _ in run_ids)
            shadows = [
                dict(r)
                for r in con.execute(
                    f"SELECT run_id, ts, planned_kw, executed_kw, soc, temp_c, grid_kw, fallback_used "
                    f"FROM mpc_shadow_log WHERE run_id IN ({ph}) ORDER BY ts ASC",
                    tuple(run_ids),
                ).fetchall()
            ]
        beliefs = [
            dict(r)
            for r in con.execute(
                "SELECT sensor_id, event_time, belief_time, source, value "
                "FROM beliefs WHERE sensor_id LIKE ? ORDER BY event_time ASC, belief_time ASC",
                (f"{site_id}:%",),
            ).fetchall()
        ]
        audits = [
            dict(r)
            for r in con.execute("SELECT actor, action FROM audit_log ORDER BY seq ASC").fetchall()
        ]
    finally:
        con.close()

    meter_count = len(meters)
    period_start = str(meters[0]["ts"]) if meters else "N/A"
    period_end = str(meters[-1]["ts"]) if meters else "N/A"
    target_steps = int(expected_steps) if expected_steps is not None else max(meter_count, 1)
    completeness_pct = min(100.0, (meter_count / max(target_steps, 1)) * 100.0) if meter_count else 0.0

    # 通信可用率：基于影子记录与期望步数（剔除 fallback_used=1 视作正常通信完成拍或异常回退）
    fallback_count = sum(1 for r in shadows if int(r.get("fallback_used", 0)) == 1)
    total_shadow = len(shadows)
    if total_shadow > 0:
        comm_avail_pct = ((total_shadow - fallback_count) / total_shadow) * 100.0
        diffs = [abs(float(r["planned_kw"]) - float(r["executed_kw"])) for r in shadows]
        mean_abs_dev_kw = float(np.mean(diffs))
        max_abs_dev_kw = float(np.max(diffs))
    else:
        comm_avail_pct = 0.0
        mean_abs_dev_kw = 0.0
        max_abs_dev_kw = 0.0

    # 预测 MAPE：按 event_time 配对 source="meter" 与预测 source（如 "forecast" / "mpc_forecast"）
    obs_map: Dict[str, float] = {}
    fc_map: Dict[str, float] = {}
    for b in beliefs:
        if not str(b["sensor_id"]).endswith(":load_kw"):
            continue
        et = str(b["event_time"])
        if b["source"] == "meter":
            obs_map[et] = float(b["value"])
        elif b["source"] in ("forecast", "mpc_forecast"):
            fc_map[et] = float(b["value"])
    apes = []
    for et, obs_v in obs_map.items():
        if et in fc_map and abs(obs_v) > 1e-6:
            apes.append(abs(fc_map[et] - obs_v) / abs(obs_v) * 100.0)
    forecast_mape_pct = float(np.mean(apes)) if apes else None

    interlock_events = sum(1 for a in audits if a["action"] in ("ems_setpoint", "rbac_denied"))
    hardcoded_session_actors = sum(1 for a in audits if a["actor"] == "session")

    ready = (
        meter_count > 0
        and total_shadow > 0
        and comm_avail_pct >= float(min_comm_availability_pct)
        and audit_ok
        and fallback_count == 0
    )
    verdict = "READY_FOR_AUTO" if ready else "HOLD_IN_SHADOW"

    csv_path = out / "shadow_details.csv"
    with csv_path.open("w", encoding="utf-8", newline="") as fh:
        writer = csv.DictWriter(
            fh,
            fieldnames=[
                "run_id",
                "ts",
                "planned_kw",
                "executed_kw",
                "dev_kw",
                "soc",
                "temp_c",
                "grid_kw",
                "fallback_used",
            ],
        )
        writer.writeheader()
        for r in shadows:
            dev = round(float(r["planned_kw"]) - float(r["executed_kw"]), 3)
            writer.writerow({**r, "dev_kw": dev})

    mape_str = f"{forecast_mape_pct:.2f}%" if forecast_mape_pct is not None else "N/A（无配对观测/预测信念）"
    summary: Dict[str, Any] = {
        "site_id": site_id,
        "period_start": period_start,
        "period_end": period_end,
        "meter_samples": meter_count,
        "dispatch_runs": len(runs),
        "shadow_steps": total_shadow,
        "sample_completeness_pct": round(completeness_pct, 2),
        "comm_availability_pct": round(comm_avail_pct, 2),
        "fallback_count": fallback_count,
        "interlock_audit_events": interlock_events,
        "hardcoded_session_actors": hardcoded_session_actors,
        "forecast_mape_pct": round(forecast_mape_pct, 2) if forecast_mape_pct is not None else None,
        "mean_abs_exec_dev_kw": round(mean_abs_dev_kw, 3),
        "max_abs_exec_dev_kw": round(max_abs_dev_kw, 3),
        "audit_chain_ok": bool(audit_ok),
        "audit_chain_count": int(audit_count),
        "verdict": verdict,
        "csv_path": str(csv_path),
    }

    md_lines = [
        f"# 影子模式证据包报告（站点：{site_id}）",
        "",
        f"- **最终判定**：`{verdict}`",
        f"- **统计周期**：`{period_start}` 至 `{period_end}`",
        f"- **遥测样本数 / 完整率**：{meter_count} 条 / {completeness_pct:.2f}%",
        f"- **调度运行数 / 影子步数**：{len(runs)} 次 / {total_shadow} 步",
        f"- **通信可用率（门禁 >= {min_comm_availability_pct:.1f}%）**：{comm_avail_pct:.2f}%",
        f"- **降级回退次数（fallback_used=1）**：{fallback_count}",
        f"- **联锁/权限审计事件数**：{interlock_events}",
        f"- **预测 MAPE**：{mape_str}",
        f"- **计划与执行绝对偏差（均值 / 最大）**：{mean_abs_dev_kw:.3f} kW / {max_abs_dev_kw:.3f} kW",
        f"- **审计链校验**：`{'PASS' if audit_ok else 'FAIL'}`（共 {audit_count} 条；`"
        f"session` 硬编码数：{hardcoded_session_actors}）",
        f"- **明细导出**：`{csv_path.name}`",
        "",
        "```json",
        json.dumps(summary, ensure_ascii=False, indent=2),
        "```",
        "",
    ]
    md_path = out / "shadow_report.md"
    md_path.write_text("\n".join(md_lines), encoding="utf-8")
    summary["md_path"] = str(md_path)
    return summary


def main() -> int:
    ap = argparse.ArgumentParser(description="导出 30 天影子模式证据包（Markdown + CSV）")
    ap.add_argument("--db", default=str(ROOT / "config" / "tideshift_ts.sqlite"), help="TSStore SQLite 路径")
    ap.add_argument("--out-dir", default=str(ROOT / "reports" / "shadow"), help="输出目录")
    ap.add_argument("--site-id", default="default", help="站点 ID")
    ap.add_argument("--expected-steps", type=int, default=None, help="期望总步数（例如 30*96=2880）")
    ap.add_argument("--min-comm-pct", type=float, default=99.5, help="通信可用率准入阈值（%%）")
    args = ap.parse_args()

    rep = export_shadow_report(
        args.db,
        args.out_dir,
        site_id=args.site_id,
        expected_steps=args.expected_steps,
        min_comm_availability_pct=args.min_comm_pct,
    )
    print(json.dumps(rep, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
