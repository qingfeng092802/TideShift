# -*- coding: utf-8 -*-
"""30 天影子模式证据包导出脚本（7 项硬门禁，杜绝合成样本假放行）。"""
from __future__ import annotations

import argparse
import csv
import json
import sqlite3
import sys
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src.data.ts_store import TSStore  # noqa: E402


def _parse_iso_day(ts_str: str) -> datetime:
    s = str(ts_str).strip()
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    return datetime.fromisoformat(s)


def _read_edge_db(edge_db_path: Optional[str | Path]) -> tuple[Optional[float], int]:
    """读取独立边缘库的真实 Modbus 通信可用率与物理执行步数。"""
    if not edge_db_path:
        return None, 0
    p = Path(edge_db_path)
    if not p.exists():
        return None, 0
    con = sqlite3.connect(str(p))
    try:
        tables = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
        comm_pct: Optional[float] = None
        if "edge_comm_stats" in tables:
            row = con.execute("SELECT COUNT(*), SUM(ok) FROM edge_comm_stats").fetchone()
            total = int(row[0] or 0)
            ok_cnt = int(row[1] or 0)
            if total > 0:
                comm_pct = (ok_cnt / total) * 100.0
        phys_steps = 0
        if "edge_command_outbox" in tables:
            prow = con.execute(
                "SELECT COUNT(*) FROM edge_command_outbox WHERE status IN ('applied', 'shadow_logged')"
            ).fetchone()
            phys_steps = int(prow[0] or 0)
        return comm_pct, phys_steps
    finally:
        con.close()


def export_shadow_report(
    db_path: str | Path,
    out_dir: str | Path,
    *,
    site_id: str = "default",
    edge_db_path: Optional[str | Path] = None,
    expected_steps: Optional[int] = None,
    min_days: int = 30,
    min_comm_availability_pct: float = 99.5,
    max_mape_pct: float = 15.0,
    max_exec_dev_kw: float = 50.0,
) -> Dict[str, Any]:
    """读取 TSStore（及可选边缘 EdgeStore）证据并按 7 项硬门禁签发判定。"""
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

    if meters:
        covered_days = len({str(r["ts"])[:10] for r in meters})
        span_days = max(1, (_parse_iso_day(period_end).date() - _parse_iso_day(period_start).date()).days + 1)
        denom_steps = int(expected_steps) if expected_steps is not None else (span_days * 96)
        completeness_pct = min(100.0, (meter_count / max(denom_steps, 1)) * 100.0)
    else:
        covered_days = 0
        span_days = 0
        completeness_pct = 0.0

    # 独立统计 MPC 求解成功率（绝不冒充 Modbus 通信可用率）
    fallback_count = sum(1 for r in shadows if int(r.get("fallback_used", 0)) == 1)
    total_shadow = len(shadows)
    if total_shadow > 0:
        mpc_solve_success_pct: Optional[float] = ((total_shadow - fallback_count) / total_shadow) * 100.0
        diffs = [abs(float(r["planned_kw"]) - float(r["executed_kw"])) for r in shadows]
        mean_abs_dev_kw = float(np.mean(diffs))
        max_abs_dev_kw = float(np.max(diffs))
    else:
        mpc_solve_success_pct = None
        mean_abs_dev_kw = 0.0
        max_abs_dev_kw = 0.0

    # 真实 Modbus 通信可用率与物理执行步数仅来自边缘数据库
    comm_availability_pct, physical_shadow_steps = _read_edge_db(edge_db_path)

    # 预测 MAPE：按 meter_series 实测值与 beliefs 中预测信念按 event_time 配对
    obs_map: Dict[str, float] = {str(r["ts"]): float(r["load_kw"]) for r in meters}
    fc_map: Dict[str, float] = {}
    for b in beliefs:
        if not str(b["sensor_id"]).endswith(":load_kw"):
            continue
        src = str(b["source"])
        if src == "meter" or src.startswith("forecast") or src.startswith("mpc_forecast"):
            et = str(b["event_time"])
            if src == "meter":
                obs_map[et] = float(b["value"])
            else:
                fc_map[et] = float(b["value"])
    apes = [
        abs(fc_map[et] - obs_v) / abs(obs_v) * 100.0
        for et, obs_v in obs_map.items()
        if et in fc_map and abs(obs_v) > 1e-6
    ]
    forecast_mape_pct: Optional[float] = float(np.mean(apes)) if apes else None

    interlock_events = sum(1 for a in audits if a["action"] in ("ems_setpoint", "rbac_denied"))
    hardcoded_session_actors = sum(1 for a in audits if a["actor"] == "session")

    # 7 项硬门禁
    gates: Dict[str, bool] = {
        "covered_days_ok": covered_days >= int(min_days),
        "sample_completeness_ok": completeness_pct >= 99.5,
        "comm_availability_ok": (
            comm_availability_pct is not None and comm_availability_pct >= float(min_comm_availability_pct)
        ),
        "forecast_mape_ok": forecast_mape_pct is not None and forecast_mape_pct <= float(max_mape_pct),
        "exec_dev_ok": total_shadow > 0 and max_abs_dev_kw <= float(max_exec_dev_kw),
        "audit_chain_clean": bool(audit_ok) and hardcoded_session_actors == 0,
        "physical_source_present": physical_shadow_steps > 0,
    }
    failed_gates = [k for k, ok in gates.items() if not ok]
    verdict = "READY_FOR_AUTO" if not failed_gates else "HOLD_IN_SHADOW"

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

    comm_str = f"{comm_availability_pct:.2f}%" if comm_availability_pct is not None else "N/A（未提供边缘通信库）"
    mpc_str = f"{mpc_solve_success_pct:.2f}%" if mpc_solve_success_pct is not None else "N/A"
    mape_str = f"{forecast_mape_pct:.2f}%" if forecast_mape_pct is not None else "N/A（无配对观测/预测信念）"

    summary: Dict[str, Any] = {
        "site_id": site_id,
        "period_start": period_start,
        "period_end": period_end,
        "covered_days": covered_days,
        "span_days": span_days,
        "meter_samples": meter_count,
        "dispatch_runs": len(runs),
        "shadow_steps": total_shadow,
        "physical_shadow_steps": physical_shadow_steps,
        "sample_completeness_pct": round(completeness_pct, 2),
        "comm_availability_pct": round(comm_availability_pct, 2) if comm_availability_pct is not None else None,
        "mpc_solve_success_pct": round(mpc_solve_success_pct, 2) if mpc_solve_success_pct is not None else None,
        "fallback_count": fallback_count,
        "interlock_audit_events": interlock_events,
        "hardcoded_session_actors": hardcoded_session_actors,
        "forecast_mape_pct": round(forecast_mape_pct, 2) if forecast_mape_pct is not None else None,
        "mean_abs_exec_dev_kw": round(mean_abs_dev_kw, 3),
        "max_abs_exec_dev_kw": round(max_abs_dev_kw, 3),
        "audit_chain_ok": bool(audit_ok),
        "audit_chain_count": int(audit_count),
        "gates": gates,
        "failed_gates": failed_gates,
        "verdict": verdict,
        "csv_path": str(csv_path),
    }

    md_lines = [
        f"# 影子模式证据包报告（站点：{site_id}）",
        "",
        f"- **最终判定**：`{verdict}`",
        f"- **未通过门禁**：`{', '.join(failed_gates) if failed_gates else '无'}`",
        f"- **统计周期 / 覆盖天数**：`{period_start}` 至 `{period_end}`（{covered_days} 天 / 跨度 {span_days} 天）",
        f"- **遥测样本数 / 完整率**：{meter_count} 条 / {completeness_pct:.2f}%",
        f"- **真实 Modbus 通信可用率（门禁 >= {min_comm_availability_pct:.1f}%）**：{comm_str}",
        f"- **MPC 求解成功率 / 回退次数**：{mpc_str} / {fallback_count}",
        f"- **物理执行记录步数**：{physical_shadow_steps}",
        f"- **预测 MAPE（门禁 <= {max_mape_pct:.1f}%）**：{mape_str}",
        f"- **计划与执行绝对偏差（均值 / 最大 <= {max_exec_dev_kw:.1f} kW）**："
        f"{mean_abs_dev_kw:.3f} kW / {max_abs_dev_kw:.3f} kW",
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
    ap.add_argument("--edge-db-path", default=None, help="独立边缘 EdgeStore SQLite 路径（提供真实通信统计）")
    ap.add_argument("--out-dir", default=str(ROOT / "reports" / "shadow"), help="输出目录")
    ap.add_argument("--site-id", default="default", help="站点 ID")
    ap.add_argument("--expected-steps", type=int, default=None, help="期望总步数（例如 30*96=2880）")
    ap.add_argument("--min-days", type=int, default=30, help="最少覆盖天数")
    ap.add_argument("--min-comm-pct", type=float, default=99.5, help="通信可用率准入阈值（%%）")
    ap.add_argument("--max-mape-pct", type=float, default=15.0, help="预测 MAPE 上限阈值（%%）")
    ap.add_argument("--max-exec-dev-kw", type=float, default=50.0, help="最大执行偏差阈值（kW）")
    args = ap.parse_args()

    rep = export_shadow_report(
        args.db,
        args.out_dir,
        site_id=args.site_id,
        edge_db_path=args.edge_db_path,
        expected_steps=args.expected_steps,
        min_days=args.min_days,
        min_comm_availability_pct=args.min_comm_pct,
        max_mape_pct=args.max_mape_pct,
        max_exec_dev_kw=args.max_exec_dev_kw,
    )
    print(json.dumps(rep, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
