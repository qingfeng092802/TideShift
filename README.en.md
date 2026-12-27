<!-- README_SYNC: source=b7a1cf8; updated=2026-12-26 -->
<p align="center">
  <a href="./README.md">简体中文</a> · English
</p>

<div align="center">

# TideShift

**Multi-agent C&I battery dispatch optimization and production-readiness reference system**

Thermal limits, SOC-banded degradation, dual-ledger billing, and a SunSpec/HIL edge loop in one reproducible repository.

**[Star TideShift on GitHub](https://github.com/qingfeng092802/TideShift/stargazers)** to bookmark future field-shadow milestones and help other storage engineers discover a reference implementation that keeps the hard constraints inside the model.

[![Stars](https://img.shields.io/github/stars/qingfeng092802/TideShift?style=flat&label=Stars)](https://github.com/qingfeng092802/TideShift/stargazers)
[![Version](https://img.shields.io/badge/version-4.3.2-orange)](https://github.com/qingfeng092802/TideShift/blob/main/src/__init__.py)
[![Python](https://img.shields.io/badge/Python-3.13-3776AB?logo=python&logoColor=white)](https://github.com/qingfeng092802/TideShift/blob/main/.python-version)
[![License](https://img.shields.io/badge/License-MIT-green)](LICENSE)
[![CI](https://github.com/qingfeng092802/TideShift/actions/workflows/ci.yml/badge.svg)](https://github.com/qingfeng092802/TideShift/actions/workflows/ci.yml)
[![Issues](https://img.shields.io/github/issues/qingfeng092802/TideShift)](https://github.com/qingfeng092802/TideShift/issues)
[![Last Commit](https://img.shields.io/github/last-commit/qingfeng092802/TideShift)](https://github.com/qingfeng092802/TideShift/commits/main)

</div>

> **Scope and honesty note**: TideShift is a reference implementation for engineering validation and discussion. Software-layer security hardening, dual-ledger accounting, official SunSpec Model 124/123 drivers, and a dual-container Docker HIL TCP loop all pass verification, but the system has **not yet run a 30-day shadow deployment on a physical site**. Bundled `load_kw` and `ambient_temp_c` series in `data/` are synthetic demo data (tariff provenance is documented in [`data/README.md`](data/README.md)). Do not use bundled numbers for live dispatch, settlement, or sizing decisions.

![TideShift end-to-end demo](docs/screenshots/tideshift-demo.gif)

> Recorded on 2026-12-22 via `tools/capture_demo_gif.py` and `tools/capture_screenshots.py` driving headless Edge through a real login and MILP solve (dispatch day `2024-07-15`, `v2.0.0` UI, Guangdong No. 331 tariff calendar; falls back to rule-based explanations when no LLM key is set). Additional `v2.2–v4.0` panels live in [`docs/v3-screenshots.md`](docs/v3-screenshots.md).

## What Changes Compared to Typical Demos

Anyone can plot a clean valley-charge / peak-discharge curve. The hard part is keeping the physical and accounting guardrails inside the solver instead of mentioning them in a slide deck.

| Area | Typical storage demo | TideShift |
|---|---|---|
| **Thermal safety** | Ignores temperature rise, or plots it after solving | 1-RC thermal recursion plus a 0-binary chordal epigraph LP for quadratic Joule heating `I^2 R(1+k)`, enforcing 45 C inside every MILP step |
| **Degradation** | Flat cost per kWh of throughput | SOC-band weighted exact piecewise-integral degradation in the objective; objective vs post-hoc gap is `0.0000 CNY` |
| **Solver speed & stability** | Minute-scale solves with no fallback | Direct `highspy` + CSC `passModel`, 16-day median `152.2 ms` (`mip_gap=0.01`, down from 65.6 s, **431x**), 8-thread **19.37 solves/s**; 200 consecutive solves with zero `MemoryError` |
| **Billing & anti-leakage** | Mixes cash bills with depreciation; assumes oracle load | Separate `CashBillStatement` and `ProjectEconomicsReport` plus explicit incomplete-day warnings; causal walk-forward MPC by default, optional 48h horizon and 5-strategy benchmark |
| **AI grounding & evals** | No hallucination check; raw exceptions leaked to users | `DecisionDigest` + `check_grounding()` unit-number back-check + chunk-safe `StreamingHtmlSanitizer`; rule and real-model evals published with known misses intact |
| **Protocol & edge loop** | Box-and-arrow architecture diagram only | Official `config/sunspec/model_124.json` & `model_123.json` discovery, FC3/FC16 block IO with `StorCtl_Mod` written last, non-blocking readback (3-strike downgrade to `manual`), standalone zero-FastAPI edge daemon, real `pymodbus 3.17` dual-container TCP HIL loop |

## Quick Start (5 Minutes)

### Requirements

- **Python 3.13** (the sole fully verified version; see `.python-version`)
- Windows, Linux, or macOS; binds `127.0.0.1:8800` by default with all frontend assets vendored locally for offline use

### 1. Install and start the web dashboard

```bash
git clone https://github.com/qingfeng092802/TideShift.git
cd TideShift
python -m venv .venv
source .venv/bin/activate        # Windows: .venv\Scripts\activate
pip install -r requirements.lock # pinned lock (CI / prod); or requirements.txt
python backend/server.py
```

Optional extras and editable install:

- Packaging metadata lives in `pyproject.toml`, kept in lockstep with `requirements.txt` by `tests/test_packaging.py`; `__version__` in `src/__init__.py` is the single version source.
- Only editable install (`pip install -e .`, exposing `tideshift` and `tideshift-manage`) is supported. **Non-editable `pip install .` is unsupported** because `web/` and `data/` resolve relative to the repository root.
- Dev/test tools: `pip install -r requirements-dev.txt`. Edge/HIL dependencies (`pymodbus` and `psutil`): `pip install -r requirements-hil.txt`.
- Launch scripts: `start_web.bat` / `restart_backend.bat` (Windows), `./start_web.sh` (Linux/macOS).

### 2. Authentication and passwords

Protected `/api/*` endpoints accept both `HttpOnly; SameSite=Lax` session cookies and `Authorization: Bearer` tokens for CLI/script compatibility.

- Default `ENERGY_AUTH_MODE=persistent`: if `ADMIN_INITIAL_PASSWORD` is unset on first boot, a random password is generated, printed once, and written to `config/INITIAL_PASSWORD.txt` (cleaned after password change).
- Containers and CI should set `ENERGY_AUTH_MODE=env` with `ADMIN_INITIAL_PASSWORD` (no password on disk; refuses to start with exit code 2 if unset).
- Sending `X-Auth-Mode: cookie` on login omits the plaintext `token` from the JSON response. Cookie writes enforce strict `Origin`/`Referer` same-origin checks (blocking `Origin: null` and cross-site origins; origin-less non-browser writes pass only with `X-Requested-With: TideShift`).

```bash
python -m backend.manage show-state
python -m backend.manage reset-password
```

> **Before public exposure**: rotate the admin password, terminate TLS at a reverse proxy (with `ENERGY_COOKIE_SECURE=true`), and restrict permissions on `config/` and `.solve_cache/`.

### 3. Run your first solve

Sign in at `http://127.0.0.1:8800` and trigger a solve. Bundled 30-day demo data (`data/`) runs out of the box (default midpoint dispatch day `2024-07-15`). Uploading your own CSV (auto-detects NREL ComStock, Chinese industrial load, or `timestamp,load_kw`; `>= 11` days required for ML forecasting) invalidates stale caches by data fingerprint.

### 4. Boot the dual-container HIL TCP loop (optional)

```bash
docker compose -f docker-compose.hil.yml up --build -d
docker compose -f docker-compose.hil.yml exec -T tideshift-edge python -c "import urllib.request; r=urllib.request.urlopen('http://127.0.0.1:9108/healthz', timeout=5); print(r.status, r.read().decode())"
docker compose -f docker-compose.hil.yml down -v
```

### 5. Run verification and evaluations

```bash
pytest                                             # fast suite (skips slow)
pytest -m repro                                    # 5 physics/headline regressions
python -m evals.run_eval                           # offline rule-mode eval (~45 s)
python tests/soak/run_72h_soak.py --fast-ci        # 300-tick quick soak gate
```

## Dashboard (8 Pages)

The web UI ships **8 pages** (Dashboard, Scheduling, Load Forecast, Battery Thermal, Demand Response, Sizing & Billing, Run Tracing, Settings) with Apple HIG light/dark themes, a sidebar chat agent, and data upload.

![Dashboard light theme](docs/screenshots/02-dashboard-light.png)

<details>
<summary>Show more screens (scheduling / thermal / dark theme / welcome)</summary>

<br/>

![Scheduling](docs/screenshots/03-scheduling.png)

![Battery thermal](docs/screenshots/04-thermal.png)

![Dashboard dark theme](docs/screenshots/05-dashboard-dark.png)

![Welcome](docs/screenshots/01-welcome.png)

</details>

See [`docs/v3-screenshots.md`](docs/v3-screenshots.md) for the `v2.2–v4.0` feature panels (microgrid, sizing/billing, market stacking & carbon Pareto, VPP aggregation, and dual-theme overview).

## Architecture

```mermaid
flowchart TD
    UI["Web UI (8 pages)<br/>vanilla JS + vendored ECharts"] -->|"Cookie / CSRF / Bearer"| API["FastAPI control plane<br/>backend/server.py"]
    API --> PIPE["Shared dispatch pipeline<br/>LoadForecast -> MILP -> DR -> Explainer"]
    API --> STORE[("TSStore (SQLite WAL v2)<br/>7 domain tables + schema_meta + hash-chain audit")]
    API --> PLAN["HMAC-SHA256 signed plans<br/>GET /api/edge/plans/latest"]
    PLAN --> EDGE["Standalone edge daemon edge/main.py<br/>zero FastAPI + P0-P4 arbiter + EdgeStore WAL"]
    EDGE <-->|"SunSpec 124/123<br/>FC3 / FC16 / StorCtl_Mod last"| HIL["HIL simulator / field PCS<br/>pymodbus 3.17 TCP"]
```

Key engineering pieces:

- **Optimization and dual ledgers**: `src/agents/storage_optimization_agent.py` (HiGHS CSC primary path and PuLP fallback share one formulation, adding optional `hvac_kw` in the grid balance, PV/EV anti-backfeed, reserve/regulation stacking, and carbon Pareto). `src/engine/billing_reconciler.py` separates `CashBillStatement` (no depreciation) from `ProjectEconomicsReport` (depreciation line-itemed separately), applies the No. 526 high-load-factor 10% discount, and reports incomplete days explicitly.
- **Forecasting, MPC, and rule packs**: `src/engine/mpc_runner.py` runs causal walk-forward control by default (up to `horizon_steps<=192` / 48h, multi-day SOC carryover, 5-strategy comparison, and optional `dr_events`). `config/market_rules/gd_2026.yaml` encodes No. 1583 (5-business-day quarterly change notice) and No. 526 rules while keeping unverified Guangdong No. 233 PDF fields as `null` (fail-closed).
- **Versioned storage and anti-leakage beliefs**: `src/data/ts_store.py` performs lossless v1-to-v2 schema migration (`schema_version="2"`). `beliefs` stores forecast revisions at true `belief_time` and confirmed `operator_override` entries without mixing in `meter` actuals, enabling leak-free `query_beliefs_as_of()`.
- **Operator overrides and AI guardrails**: `POST /api/schedule-override/parse` produces a draft only; human `confirm` writes to `beliefs` so the solver applies load multipliers. `src/utils/text_guard.py` repairs sign contradictions and sanitizes chunk-split HTML/script tags via `StreamingHtmlSanitizer`.
- **Standalone edge and HIL**: `src/adapters/sunspec_modbus.py` loads official `config/sunspec/model_124.json` and `model_123.json`, uses dynamic `SunS` discovery, stays within `<= 4` Modbus round-trips per steady-state tick, and drops to `manual` after 3 failed readbacks. `ModbusTCPAdapter` verifies writes via readback. `edge/main.py` defaults to read-only `shadow` behind a dual gate (`EDGE_CONTROL_ENABLED=true` and `control_mode="auto"`).
- **30-day shadow gate**: `scripts/export_shadow_report.py` enforces 7 hard checks (30+ covered days, sample completeness, real `edge_comm_stats` availability, MAPE, execution deviation, unbroken audit chain with zero `"session"` actors, and physical shadow steps), returning `HOLD_IN_SHADOW` whenever any check fails. Printable FAT/SAT checklists live in [`docs/COMMISSIONING_CHECKLIST.md`](docs/COMMISSIONING_CHECKLIST.md).

## Verified Measurements

### 1. Daily dispatch benchmark (`2024-07-30`, 1 MW / 2 MWh, Guangdong No. 331 calendar)

| Metric | Baseline (valley-charge / peak-discharge) | MILP (steady `SOC[96]==SOC[0]`) | No thermal limit (upper bound) |
|---|---:|---:|---:|
| Arbitrage revenue | 841.75 CNY | **1771.46 CNY** | 2003.78 CNY |
| Degradation cost | 133.33 CNY | **416.63 CNY** | 506.67 CNY |
| Net revenue (arb - deg) | 708.42 CNY | **1354.84 CNY** (`+91.2%`) | 1497.11 CNY |
| Peak cell/pack temperature | 38.69 C | **44.74 C** (<= 45 C limit) | 57.54 C (> 55 C shutdown) |
| Equivalent cycles | 0.5000 | **1.5624** | 1.9000 |

> Pinned by `tests/test_experiments_repro.py` (`pytest -m repro`) with `0.0000 CNY` objective-vs-report degradation gap. Default dashboard day `2024-07-15` is a different day under the same caliber (~488k vs 495k CNY/year like-for-like). Full ablations: [`docs/experiments.md`](docs/experiments.md).

### 2. Agent evaluation (rule router vs `deepseek-flash`)

| Metric | Offline rule mode (32 cases) | `deepseek-flash` (35 cases, 2026-09-19) |
|---|---:|---:|
| Task success (all 4 dims) | **0.969** (31/32) | 0.914 (**0.938** on shared 32 cases) |
| Tool-call accuracy | 0.969 | 0.971 |
| Number fidelity | **1.000** | **1.000** |
| Side-effect guard rate | 1.000 | 1.000 |
| Grounding catch rate | **0.750** (3/4) | 0.750 (3/4) |
| Grounding false-positive rate | 0.000 | 0.000 |

See [`evals/README.md`](evals/README.md), [`evals/reports/rule-latest.md`](evals/reports/rule-latest.md), and [`evals/reports/llm-latest.md`](evals/reports/llm-latest.md). For the parameter-search agent run (which honestly reports that heuristic search did **not** beat the default constraints), see [`docs/parameter-search-sample.md`](docs/parameter-search-sample.md).

### 3. Tests, soak, and real Docker HIL TCP run (2026-12-26)

| Check | Measured result |
|---|---|
| Host bare `pytest` | Baseline (2026-12-26): **535 passed, 1 skipped, 43 deselected** (`154.86 s`; 1 skipped because `pymodbus` is absent on host); `tests/` now has **53** `test_*.py` files (added `test_audit_fixes_20261227.py` on 2026-12-27) |
| Physical constants `pytest -m repro` | **5 passed** (`5.06 s`) |
| `ruff check .` | `All checks passed!` (exit `0`) |
| HiGHS `1.15.1` (200 consecutive solves) | `mem_errors=0`, P50 `153.66 ms`, P95 `167.92 ms`, RSS `106.18 -> 111.82 MB` |
| Fast soak (`--fast-ci`, 300 ticks) | `passed: true`, RSS delta `0.60 MB` (`0.54%`), `loop_p99_ms=0.149` |
| Container real TCP `pymodbus 3.17.0` tests | `test_sunspec_hil_edge.py` + `test_sunspec_tcp_hil_integration.py`: **8 passed, 0 failed, 0 skipped** (`6.97 s`) |
| Dual-container 120 s soak + fault injection | `cycles_total: 45 -> 170` (+125 ticks), `availability_pct=100.0%`, mem `hil-bess 23.87->23.89 MiB` / `edge 72.62->72.45 MiB`; disconnect fault `HTTP 200 -> 503 -> 200` |

CI (`.github/workflows/ci.yml`) runs `fast-tests`, `production-gates`, `hil-smoke` (asserting zero skipped TCP tests plus dual-container `/healthz`), `repro-tests`, `lint`, nightly/manual `full-tests`, and secret-gated `llm-eval`.

## Key Environment Variables

Copy `.env.example` for the full list.

| Variable | Default | Purpose |
|---|---|---|
| `ENERGY_HOST` / `ENERGY_PORT` | `127.0.0.1` / `8800` | Web bind address and port |
| `ENERGY_AUTH_MODE` / `ADMIN_INITIAL_PASSWORD` | `persistent` / empty | `env` mode keeps passwords off disk and refuses boot when unset |
| `ENERGY_COOKIE_SECURE` | `false` | Set `true` behind HTTPS in production |
| `ENERGY_CONFIG_DIR` / `ENERGY_TS_DB_PATH` | `config/` / `<cfg>/tideshift_ts.sqlite` | Mutable config and SQLite WAL locations (isolated in pytest) |
| `ENERGY_REQUIRE_PERSISTENCE` | `false` | When `true`, persistence failures return HTTP `503` |
| `DEEPSEEK_API_KEY` / `OPENAI_API_KEY` / `LLM_API_KEY` | empty | Optional LLM keys; falls back to rule templates when unset |
| `EDGE_CONTROL_ENABLED` / `EDGE_CONTROL_MODE` | `false` / `shadow` | Dual gate; only `true` + `auto` writes hardware |
| `EDGE_BUFFER_DB_PATH` | `edge_buffer.sqlite` | Edge WAL path (`/app/data/edge_buffer.sqlite` in container) |
| `REDIS_URL` | empty | Moves login rate-limiting state to shared Redis |

## Known Limitations

- **Synthetic demo data**: `load_kw` and `ambient_temp_c` are synthetic; the flat tariff base `0.65 CNY/kWh` is illustrative rather than any customer bill (see [`data/README.md`](data/README.md)).
- **Forecast baseline wins on synthetic data**: XGBoost (`3.12%` MAPE) trails the same-day naive baseline (`2.69%`) by `0.43` percentage points.
- **Unverified policy parameters**: Guangdong No. 233 fields lacking verified official PDF review stay `null` in `config/market_rules/gd_2026.yaml` and fail closed if DR assessment is requested.
- **AI grounding boundaries**: `check_grounding()` misses ratios phrased in `倍` (`0.750` catch rate), and chat output lacks derived-arithmetic checking. The single `deepseek-flash` run shows two conservative template-symbol fails plus one missing tool knob (cycle-count cap).
- **Scaling and field status**: the web control plane keeps session/progress state in process (`REDIS_URL` currently externalizes login rate-limiting only), so multi-worker scaling is unsupported today; 30-day physical-site shadow operation is still pending.

## Maintenance & License

- **Release history**: [`CHANGELOG.md`](CHANGELOG.md) ([Keep a Changelog](https://keepachangelog.com/zh-CN/1.1.0/)).
- **Upgrade plan archive**: [`docs/PRODUCTION_UPGRADE_PLAN.md`](docs/PRODUCTION_UPGRADE_PLAN.md).
- **Contributing**: follow [Conventional Commits](https://www.conventionalcommits.org/en/v1.0.0/) and run `ruff check .` plus `pytest` before opening a PR. Never commit `config/`, `.solve_cache/`, `.env`, or `logs/`.
- **License**: **MIT License** — see [`LICENSE`](LICENSE). Third-party notices for vendored Apache ECharts and ZRender live in [`THIRD_PARTY_NOTICES.md`](THIRD_PARTY_NOTICES.md) and [`licenses/`](licenses/).

---

If TideShift helps with your storage optimization, SunSpec testing, or agent evaluation work, consider starring it on [GitHub](https://github.com/qingfeng092802/TideShift/stargazers) or watching releases. Bug reports, field-tariff notes, and PRs are welcome via [Issues](https://github.com/qingfeng092802/TideShift/issues).
