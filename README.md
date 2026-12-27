<!-- README_SYNC: source=b7a1cf8; updated=2026-12-26 -->
<p align="center">
  简体中文 · <a href="./README.en.md">English</a>
</p>

<div align="center">

# TideShift 汐储

**面向工商业储能工程师与研究者的多智能体调度优化与生产准入参考系统**

把电池热约束、SOC 分段寿命衰减、双账本结算与 SunSpec/HIL 边缘控制放进同一条可复现链路。

**[如果它帮你少踩了一个坑，点亮 Star](https://github.com/qingfeng092802/TideShift/stargazers)** — 方便收藏跟踪后续现场验证与规则包更新，也让更多做储能调度的工程师更容易发现这个仓库。

[![Stars](https://img.shields.io/github/stars/qingfeng092802/TideShift?style=flat&label=Stars)](https://github.com/qingfeng092802/TideShift/stargazers)
[![Version](https://img.shields.io/badge/version-4.3.2-orange)](https://github.com/qingfeng092802/TideShift/blob/main/src/__init__.py)
[![Python](https://img.shields.io/badge/Python-3.13-3776AB?logo=python&logoColor=white)](https://github.com/qingfeng092802/TideShift/blob/main/.python-version)
[![License](https://img.shields.io/badge/License-MIT-green)](LICENSE)
[![CI](https://github.com/qingfeng092802/TideShift/actions/workflows/ci.yml/badge.svg)](https://github.com/qingfeng092802/TideShift/actions/workflows/ci.yml)
[![Issues](https://img.shields.io/github/issues/qingfeng092802/TideShift)](https://github.com/qingfeng092802/TideShift/issues)
[![Last Commit](https://img.shields.io/github/last-commit/qingfeng092802/TideShift)](https://github.com/qingfeng092802/TideShift/commits/main)

</div>

> **当前状态与边界**：本项目是用于交流、验证与工程化演进的参考实现。软件层安全加固、双账本、SunSpec Model 124/123 协议驱动与 Docker 双容器 HIL 真实 TCP 闭环已实跑通过，但**尚未在真实场站挂网完成 30 天影子模式**。内置 `data/` 的负荷与气温为合成演示序列（电价口径见 [`data/README.md`](data/README.md)），输出数字不构成现场调度、财务结算或容量规划依据。

![TideShift 端到端运行演示](docs/screenshots/tideshift-demo.gif)

> 上图为 `tools/capture_demo_gif.py` 与 `tools/capture_screenshots.py` 于 2026-12-22 驱动无头 Edge 完成真实登录与求解录制的演示（调度日 `2024-07-15`，`v2.0.0` 界面与 331 号文电价口径；未配 LLM Key 时自动降级为规则解释）。更多 `v2.2–v4.0` 面板见 [`docs/v3-screenshots.md`](docs/v3-screenshots.md)。

## 为什么做这个：常见 Demo vs TideShift

峰充谷放的演示曲线到处都有，但真正决定电池能不能安全运行、账能不能算平的那几条边界，经常留在模型外面。

| 维度 | 常见储能演示 | TideShift 的做法 |
|---|---|---|
| **热安全与产热** | 忽略温升，或事后画条曲线看看 | 一阶 RC 热递推 + 零二进制弦上 epigraph LP 逼近二次产热 `I^2 R(1+k)`，45 ℃ 作为 MILP 逐步硬约束 |
| **寿命衰减** | 固定单价乘总吞吐量 | 按 SOC 区间加权，精确分段积分衰减进入目标函数，目标与后验报表误差 `0.0000 元` |
| **求解速度与退化** | 动辄分钟级，或无回退 | 直连 `highspy` + CSC `passModel`，16 日中位数 `152.2 ms`（`mip_gap=0.01`，原 65.6 s，**431×**），8 线程 **19.37 solves/s**；200 次连续求解零 `MemoryError` |
| **结算与防泄漏** | 现金流与折旧混算，默认完美预知 | `CashBillStatement` 与 `ProjectEconomicsReport` 双账本强分离 + 非完整日显式告警；MPC 默认严格因果预测，可选 48h 视界与 5 策略对照 |
| **AI 解释与评测** | 不量幻觉，直接拼接上游异常 | `DecisionDigest` 事实摘要 + `check_grounding()` 单位数值回查 + 流式 HTML 跨 chunk 过滤；规则/真模型双档评测，如实公开失败项与盲区 |
| **协议与边缘控制** | 纸面架构图，没有硬件协议闭环 | 官方 `config/sunspec/model_124.json` 与 `model_123.json` 动态寻址、FC3/FC16 块读写与末写 `StorCtl_Mod`、非阻塞写后回读、独立零 FastAPI 边缘进程、`pymodbus 3.17` 双容器 TCP HIL 闭环 |

## 5 分钟快速开始

### 环境要求

- **Python 3.13**（唯一完整验证版本，见 `.python-version`）
- Windows / Linux / macOS；默认绑定 `127.0.0.1:8800`，前端资源本地分发，断网可跑全流程

### 1. 安装并启动 Web 服务

```bash
git clone https://github.com/qingfeng092802/TideShift.git
cd TideShift
python -m venv .venv
source .venv/bin/activate        # Windows: .venv\Scripts\activate
pip install -r requirements.lock # pinned lock (CI / prod); or requirements.txt
python backend/server.py
```

可选依赖与可编辑安装：

- 打包元数据位于 `pyproject.toml`（与 `requirements.txt` 同源，由 `tests/test_packaging.py` 强制校验；版本号唯一来源为 `src/__init__.py`）。
- 仅支持可编辑安装 `pip install -e .`（提供 `tideshift` 与 `tideshift-manage` 命令）；**不支持 `pip install .`**，因为 `web/` 与 `data/` 按项目根相对路径读取。
- 开发与测试依赖：`pip install -r requirements-dev.txt`；边缘/HIL（含 `pymodbus` 与 `psutil`）：`pip install -r requirements-hil.txt`。
- Windows 一键脚本：`start_web.bat`（重启 `restart_backend.bat`）；Linux / macOS：`./start_web.sh`。

### 2. 登录与口令管理

所有受保护 `/api/*` 接口支持 `HttpOnly; SameSite=Lax` Cookie 会话与 `Authorization: Bearer` 向下兼容。

- 默认 `ENERGY_AUTH_MODE=persistent`：首次启动若未设 `ADMIN_INITIAL_PASSWORD`，自动生成强随机口令并打印到控制台（同时写入一次性 `config/INITIAL_PASSWORD.txt`，首登改密后清理）。
- 容器/CI 推荐 `ENERGY_AUTH_MODE=env` 并显式设置 `ADMIN_INITIAL_PASSWORD`（不落盘，缺失则拒绝启动，退出码 2）。
- 浏览器登录带 `X-Auth-Mode: cookie` 时响应体不再返回明文 `token`；Cookie 写请求严格校验 `Origin`/`Referer` 同源（拦截 `Origin: null` 与跨站请求；无来源头仅放行显式 `X-Requested-With: TideShift`）。

```bash
python -m backend.manage show-state
python -m backend.manage reset-password
```

> **公网暴露前必做**：修改管理员口令、前置 HTTPS 反向代理（并设 `ENERGY_COOKIE_SECURE=true`）、限制 `config/` 与 `.solve_cache/` 目录访问权限。

### 3. 跑通第一次求解

登录后打开 `http://127.0.0.1:8800`，点击「开始求解」。内置演示数据（`data/`，30 天）开箱即用，默认调度日取中位日 `2024-07-15`；上传自有 CSV（自动识别 NREL ComStock / 中国工业负荷 / 标准 `timestamp,load_kw` 三种格式，历史数据需 `>= 11` 天）后按指纹自动失效旧缓存。

### 4. 启动 Docker 双容器 HIL 仿真闭环（可选）

```bash
docker compose -f docker-compose.hil.yml up --build -d
docker compose -f docker-compose.hil.yml exec -T tideshift-edge python -c "import urllib.request; r=urllib.request.urlopen('http://127.0.0.1:9108/healthz', timeout=5); print(r.status, r.read().decode())"
docker compose -f docker-compose.hil.yml down -v
```

### 5. 运行评测与复算

```bash
pytest                                             # fast suite (skips slow)
pytest -m repro                                    # 5 physics/headline regressions
python -m evals.run_eval                           # offline rule-mode eval (~45 s)
python tests/soak/run_72h_soak.py --fast-ci        # 300-tick quick soak gate
```

## 核心界面（8 个页面）

看板提供 **8 个页面**（数据总览 / 充放电调度 / 负荷预测 / 电池热管理 / 需求响应 / 选型与对账 / 运行追溯 / 系统设置），支持亮色（精密白）与暗色（调度石墨）Apple HIG 双主题，以及侧栏对话 Agent 与数据上传入口。

![数据总览（浅色主题）](docs/screenshots/02-dashboard-light.png)

<details>
<summary>展开查看其余核心截图（充放电调度 / 电池热管理 / 深色主题 / 欢迎页）</summary>

<br/>

![充放电调度](docs/screenshots/03-scheduling.png)

![电池热管理](docs/screenshots/04-thermal.png)

![数据总览（深色主题）](docs/screenshots/05-dashboard-dark.png)

![欢迎页](docs/screenshots/01-welcome.png)

</details>

更多面板截图（`v2.2` 进阶引擎、`v3.0` 光储充、`v3.1` 选型与对账、`v3.2` 收益叠加与碳排 Pareto、`v3.3` VPP 聚合、`v4.0` 双主题）见 [`docs/v3-screenshots.md`](docs/v3-screenshots.md)。

## 架构与数据流

```mermaid
flowchart TD
    UI["Web 看板 (8 页)<br/>原生 JS + 本地 ECharts"] -->|"Cookie / CSRF / Bearer"| API["FastAPI 控制面<br/>backend/server.py"]
    API --> PIPE["共享调度管线<br/>LoadForecast -> MILP -> DR -> Explainer"]
    API --> STORE[("TSStore (SQLite WAL v2)<br/>7 业务表 + schema_meta + 哈希链审计")]
    API --> PLAN["HMAC-SHA256 签名计划<br/>GET /api/edge/plans/latest"]
    PLAN --> EDGE["独立边缘进程 edge/main.py<br/>零 FastAPI + P0-P4 仲裁 + EdgeStore WAL"]
    EDGE <-->|"SunSpec 124/123<br/>FC3 / FC16 / 末写 StorCtl_Mod"| HIL["HIL 仿真器 / 真实 PCS<br/>pymodbus 3.17 TCP"]
```

关键工程组件：

- **优化与双账本**：`src/agents/storage_optimization_agent.py`（HiGHS CSC 主路径与 PuLP 回退路径同源，支持可选 `hvac_kw` 进电网平衡式、光储充防逆流、可平移负荷、调频/备用叠加、碳排 Pareto）；`src/engine/billing_reconciler.py` 强制拆分 `CashBillStatement`（不含折旧）与 `ProjectEconomicsReport`（单列折旧），接入 526 号文高负荷率 9 折与非完整日显式告警。
- **预测、MPC 与市场规则**：`src/engine/mpc_runner.py` 默认严格因果 Walk-Forward（支持 `horizon_steps<=192` 48h 视界、`days` 跨午夜传递 SOC、5 策略对照与 `dr_events`）；`config/market_rules/gd_2026.yaml` 收录 1583 号（按季提前 5 个工作日变更）/ 526 号规则，广东交易〔2026〕233 号未核实原件 PDF 的参数保持 `null`（fail-closed）。
- **时序与防泄漏信念**：`src/data/ts_store.py` 幂等从 v1 无损升迁至 `schema_version="2"`；`beliefs` 表按真实决策时刻 `belief_time` 记录预测版本与 `operator_override` 排班覆盖（严禁混写 `meter` 实测行），支持 `query_beliefs_as_of()` 零泄漏查询。
- **运维自然语言覆盖与 AI 护栏**：`POST /api/schedule-override/parse` 仅生成结构化草案，人工显式确认 `confirm` 后才写入 `beliefs` 并参与求解；`src/utils/text_guard.py` 提供符号矛盾修正与 `StreamingHtmlSanitizer` 跨 chunk 流式过滤。
- **独立边缘与 HIL**：`src/adapters/sunspec_modbus.py` 默认加载官方 `config/sunspec/model_124.json` / `model_123.json` 动态寻址，稳态单拍总 Modbus 往返 `<= 4` 次，连续 3 拍回读超差自动释放控制权降级 `manual`；`ModbusTCPAdapter` 同步补齐写后回读校验；`edge/main.py` 默认只读 `shadow` 且双门控（`EDGE_CONTROL_ENABLED=true` 且 `control_mode="auto"`）。
- **30 天影子门禁**：`scripts/export_shadow_report.py` 强制校验 7 项硬条件（`covered_days >= 30`、样本完整率、真实 `edge_comm_stats` 通信可用率、MAPE、执行偏差、审计链完整且无 `"session"` 占位 actor、存在真实物理执行记录），否则一律判 `HOLD_IN_SHADOW`。现场 FAT / SAT 签字清单见 [`docs/COMMISSIONING_CHECKLIST.md`](docs/COMMISSIONING_CHECKLIST.md)。

## 实测结果（全部标注口径与日期）

### 1. 日内调度基准复算（`2024-07-30`，1MW/2MWh，粤发改价格〔2021〕331 号日历）

| 指标 | 基准策略（谷充尖放） | MILP 优化（稳态 `SOC[96]==SOC[0]`） | 无热约束上界 |
|---|---:|---:|---:|
| 日套利收益 | 841.75 元 | **1771.46 元** | 2003.78 元 |
| 日衰减成本 | 133.33 元 | **416.63 元** | 506.67 元 |
| 日净收益（套利 − 衰减） | 708.42 元 | **1354.84 元**（`+91.2%`） | 1497.11 元 |
| 最高电池温度 | 38.69 ℃ | **44.74 ℃**（严守 45 ℃ 上限） | 57.54 ℃（越 55 ℃ 停机线） |
| 等效循环 | 0.5000 次 | **1.5624 次** | 1.9000 次 |

> 以上 5 项结果由 `tests/test_experiments_repro.py`（`pytest -m repro`）实时复算锁定，目标函数与后验报表衰减误差为 **`0.0000 元`**。默认调度日 `2024-07-15` 为不同日期、同一口径（年化约 `48.8 万元/年` vs `07-30` 同口径 `49.5 万元/年`）。详细实验与消融记录见 [`docs/experiments.md`](docs/experiments.md)。

### 2. Agent 评测（规则模式 vs `deepseek-flash`）

| 指标 | 离线规则模式（32 例） | 真实模型 `deepseek-flash`（35 例，2026-09-19） |
|---|---:|---:|
| 任务成功率（四维全对） | **0.969**（31/32） | 0.914（同分母 32 例 **0.938**） |
| 工具调用准确率 | 0.969 | 0.971 |
| 数字保真率 | **1.000** | **1.000** |
| 副作用守卫率 | 1.000 | 1.000 |
| 编造数字捕获率（`check_grounding`） | **0.750**（3/4） | 0.750（3/4） |
| 守卫误报率 | 0.000 | 0.000 |

完整报告与失败原因见 [`evals/README.md`](evals/README.md)、[`evals/reports/rule-latest.md`](evals/reports/rule-latest.md) 与 [`evals/reports/llm-latest.md`](evals/reports/llm-latest.md)。参数寻优 Agent 的真实运行（如实结论：启发式寻优**未跑赢**默认约束）见 [`docs/parameter-search-sample.md`](docs/parameter-search-sample.md)。

### 3. 测试、长稳与 Docker HIL 真 TCP 实测（2026-12-26）

| 验证项 | 实测结果 |
|---|---|
| 宿主机全量裸 `pytest` | 基线（2026-12-26）**535 passed, 1 skipped, 43 deselected**（`154.86 s`；`1 skipped` 因宿主机未装 `pymodbus`）；当前 `tests/` 共 **53** 个 `test_*.py`（2026-12-27 新增 `test_audit_fixes_20261227.py`） |
| 物理常数回归 `pytest -m repro` | **5 passed**（`5.06 s`） |
| 静态检查 `ruff check .` | `All checks passed!`（退出码 `0`） |
| HiGHS `1.15.1` 连续 200 次求解 | `mem_errors=0`，P50 `153.66 ms`，P95 `167.92 ms`，RSS `106.18 -> 111.82 MB` |
| 快速 Soak（`--fast-ci` 300 拍） | `passed: true`，RSS 增量 `0.60 MB`（`0.54%`），`loop_p99_ms=0.149` |
| 容器内真 TCP `pymodbus 3.17.0` 测试 | `test_sunspec_hil_edge.py` + `test_sunspec_tcp_hil_integration.py`：**8 passed, 0 failed, 0 skipped**（`6.97 s`） |
| 双容器 120s 稳态冒烟 + 故障注入 | `cycles_total: 45 -> 170`（+125 拍），`availability_pct=100.0%`，内存 `hil-bess 23.87->23.89 MiB` / `edge 72.62->72.45 MiB`；断连注入实测 `HTTP 200 -> 503 -> 200` |

CI（`.github/workflows/ci.yml`）已配置 `fast-tests`、`production-gates`、`hil-smoke`（含零 skipped 断言与双容器 `/healthz` 探活）、`repro-tests`、`lint`、`full-tests`（nightly / 手动全量）与 `llm-eval`（仅在配置 `DEEPSEEK_API_KEY` secret 时运行）。

## 常用配置项

完整示例见 `.env.example`。

| 环境变量 | 默认值 | 说明 |
|---|---|---|
| `ENERGY_HOST` / `ENERGY_PORT` | `127.0.0.1` / `8800` | Web 服务监听地址与端口 |
| `ENERGY_AUTH_MODE` / `ADMIN_INITIAL_PASSWORD` | `persistent` / 空 | `env` 模式下口令不落盘，未设拒绝启动 |
| `ENERGY_COOKIE_SECURE` | `false` | 生产 HTTPS 环境务必设为 `true` |
| `ENERGY_CONFIG_DIR` / `ENERGY_TS_DB_PATH` | `config/` / `<cfg>/tideshift_ts.sqlite` | 配置与时序库隔离目录（测试自动重定向临时目录） |
| `ENERGY_REQUIRE_PERSISTENCE` | `false` | 设为 `true` 时持久化失败直接返回 HTTP `503` |
| `DEEPSEEK_API_KEY` / `OPENAI_API_KEY` / `LLM_API_KEY` | 空 | 可选 LLM 凭据；留空则自动降级规则模板 |
| `EDGE_CONTROL_ENABLED` / `EDGE_CONTROL_MODE` | `false` / `shadow` | 边缘控制双门控；仅 `true` + `auto` 允许下发硬件 |
| `EDGE_BUFFER_DB_PATH` | `edge_buffer.sqlite` | 边缘 SQLite WAL 路径（容器内指向 `/app/data/edge_buffer.sqlite`） |
| `REDIS_URL` | 空 | 配置后登录限流切换至共享存储 |

## 已知局限与不适用范围

- **合成演示数据**：`load_kw` 与 `ambient_temp_c` 为合成序列；电价基准 `0.65 元/kWh` 是示例值，不代表任何户表实际到户价（见 [`data/README.md`](data/README.md)）。
- **负荷预测基线优势**：在规律过强的合成数据上，XGBoost（`3.12%` MAPE）输给同日朴素基线（`2.69%`），差距 `0.43` 个百分点。
- **政策待核实参数**：广东交易〔2026〕233 号文未取得官方原件 PDF 复核的参数在 `config/market_rules/gd_2026.yaml` 中保持 `null`，启用考核计算时显式报错拒绝估算。
- **AI 守卫边界**：`check_grounding()` 单位白名单不含“倍”，捕获率为 `0.750`；对话路径尚未接入可验算派生数字回查；真实模型评测仅实跑过一轮（`deepseek-flash`），两条失败由模板符号判定引起，另一条暴露了工具面不含“限制循环次数”旋钮。
- **部署与横向扩展**：主 Web 进程仍依赖进程内会话/求解进度状态（`REDIS_URL` 目前仅外置登录限流），不支持多 worker 水平扩容；尚未完成真实场站 30 天影子挂网验证。

## 维护、变更与许可

- **版本与变更记录**：[`CHANGELOG.md`](CHANGELOG.md)（遵循 [Keep a Changelog](https://keepachangelog.com/zh-CN/1.1.0/)）。
- **升级规划归档**：[`docs/PRODUCTION_UPGRADE_PLAN.md`](docs/PRODUCTION_UPGRADE_PLAN.md)。
- **提交规范**：遵循 [Conventional Commits](https://www.conventionalcommits.org/en/v1.0.0/)；PR 前请跑通 `ruff check .` 与 `pytest`。严禁提交 `config/`、`.solve_cache/`、`.env`、`logs/` 等凭据与运行期状态。
- **许可证**：本项目采用 **MIT License**，详见 [`LICENSE`](LICENSE)。随仓分发的 Apache ECharts 及其内嵌 ZRender 声明见 [`THIRD_PARTY_NOTICES.md`](THIRD_PARTY_NOTICES.md) 与 [`licenses/`](licenses/)。

---

如果这个项目对你的储能优化、协议联调或 Agent 评测有帮助，欢迎点亮 [Star](https://github.com/qingfeng092802/TideShift/stargazers) 或 Watch Releases；遇到复现问题或有真实场站口径建议，欢迎提 [Issue](https://github.com/qingfeng092802/TideShift/issues) 或 PR。
