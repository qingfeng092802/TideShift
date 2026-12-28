# Changelog

格式参照 [Keep a Changelog](https://keepachangelog.com/zh-CN/1.1.0/)，版本号遵循语义化版本（SemVer）。
唯一版本号来源：`src/__init__.py` 的 `__version__`。

## [4.3.2] - 2026-12-27

全栈只读体检后的 P0/P1 安全、一致性、数值精度、边缘协议与无障碍集中修复（保持 8 页零构建架构）。

### 修复（Fixed）

- **运营覆写缓存与对账闭环（BE-P0-01）**：`_cache_key_payload()` 纳入 `operator_override` SHA-256 摘要；`schedule_override_confirm` 写入后主动清理求解缓存；`billing/reconcile` 与 `export/bill` 接入 `apply_operator_overrides_month()`。
- **CSRF 与 RBAC 安全加固（GLOBAL-P1-01 / BE-P1-03 / BE-P1-04 / BE-P1-05 / BE-P1-06）**：前端 `api.js` 与 `app.js` 全部写请求统一附带 `X-Requested-With: TideShift`；`search/approve` 拒绝负/越界功率（422），`export/bill` 拒绝负成本（422）；`providers/test` 改用 Pydantic `ProviderTestPayload` 且禁止不同源复用存储密钥；`billing/reconcile`、`export/bill` 提权至 `trigger_solve`，`/api/edge/plans/latest` 增加 `read_edge_plan` 权限（`viewer` 403、`edge` 令牌放行）；`/api/readyz` 在审计链断裂时返回 HTTP `503`。
- **异常与算法一致性（BE-P1-01 / BE-P1-02 / P3-P1-01 / P3-P1-04 / P3-P1-05）**：注册自定义 `RequestValidationError` 安全序列化 `NaN`/`Infinity` 并返回 `422`；统一 5 个计算端点的 `YYYY-MM-DD` 校验；`StorageOptimizationAgent.optimize()` 仅高基数微电网场景自适应收紧，其余保持 `0.01`，消除微电网/HVAC 场景下 HiGHS 与 CBC 约 `8.1%` 次优偏差；`solve_service._worker()` 显式回写持久化失败状态（不再伪报 `done=True`）；修复 `NaiveBaselineForecaster` 空历史分支未来均值泄漏。
- **边缘协议与计划同步（P3-P1-02 / P3-P1-03）**：`ModbusTCPAdapter` 改走 `call_modbus()` 兼容 `pymodbus 3.17` `device_id=`；`dispatch_runs.report_json` 持久化 96 点 `targets_kw`，`TSStore.record_dispatch_run()` 入库时原子递增 `revision` 并由只读 `TSStore.current_edge_plan_revision()` 读取（移除裸 `sqlite3.connect`）；`edge/main.py` 新增 `pull_latest_edge_plan()` 拉取与后台轮询支持。
- **前端体验与无障碍（FE-P1-02~08 & P2）**：`#login-veil`/`#pwd-veil` 设 `closedby="none"` 防 Chromium Esc 强关；`#v4-override-card` 补结构化 `0.25h` / `load_scale` 编辑与行内校验；深色 `.pill-btn.emerald` 改为 `#047857`（`5.48:1`），`pages.js` 文字 `var(--accent)` 统一改为 `var(--accent-text)`；修复 1440px 抽屉 KPI2、settings 模型名与 390px 顶栏/图表拥挤；补齐 `.ledger-value` `tabular-nums`、10 处 `role="switch"`、移除 `app.js:567` 内联 `onclick`、修复 `#fc-hist` 选择器与 `xgb-reset-def` 默认值、汉化 422 字段并将 `/api/traces` 上界对齐 `64`。
- **测试、CI 与容器运维**：新增 `tests/test_audit_fixes_20261227.py`；`test_web_assets.py` 补测 `markdown.js`；扩展 `tools/check_contrast.py`；`ci.yml` 增加写请求头检查且 `llm-eval` 锁定 `requirements.lock`；`Dockerfile` 新增 `HEALTHCHECK`；`docker-compose.yml` 锁定 `timescaledb:2.17.2-pg16`。

## [4.1.0 - 4.3.1] - 2026-12-23 至 2026-12-26

衔接记录（基于仓库代码与 README_SYNC 历史整理，供版本追溯）：

- 完成 SunSpec Model 124/123 官方 JSON 动态寻址驱动、FC3/FC16 块读写与末写 `StorCtl_Mod`、非阻塞写后回读降级及独立零 FastAPI 边缘进程 `edge/main.py`。
- 完成 Docker 双容器 `pymodbus 3.17.0` 真 TCP HIL 闭环、`ci.yml` `hil-smoke` 门禁与 `TSStore` SQLite WAL v2 幂等迁移（`beliefs` 表与 `operator_override`）。
- 完成 `CashBillStatement` / `ProjectEconomicsReport` 双账本分离、526 号文高负荷率 9 折与广东 233 号文 12 项未核实字段 fail-closed 保护。

## [4.0.0] - 2026-12-23

Apple HIG 前端视觉、布局与交互体验全量升级（保持零构建、8 页与 522+ 项测试零回归）。

### 变更（Changed）

- **统一 Apple HIG 双主题语义 Token**：[app.css](web/css/app.css) 与 [charts.js](web/js/charts.js) 消除亮色 Arco / 暗色 BlockPulse 割裂，统一为精密白（`#F5F5F7 / #FFFFFF / #0066CC`）与调度石墨（`#121316 / #1C1E24 / #409CFF`），充/放/热告警语义跨主题恒定。
- **Liquid Glass 材质铁律**：仅应用于 Topbar、`<1440px` 浮动 AI 抽屉与 `<dialog>`，内容卡片/表格/图表保持纯实色；支持 `prefers-reduced-transparency` 自动降级。
- **非阻塞壳层与克制动效**：移除启动强制全屏 `#welcome` 阻塞，改直达总览 + 演示单行可关闭引导条；`<1440px` AI 抽屉改浮动覆盖不挤压 ECharts；已有上下文再求解改顶部 `#inline-solve-bar` 行内进度条；剥离高频切换 `250ms` 过渡改 `0ms`。
- **交互增强与渐进披露**：补齐 Hash/Query 深链接路由、中文 IME 安全回车、`[`/`]`/`Esc` 快捷键与 `:focus-visible` 焦点环；`thermal` 默认视图启用 `echarts.connect("thermal-sync")` 温度-功率/SOC 双图同步十字准星；`traces` 拆分为「链路追溯」与「运维校验与寻优」二级视图；`settings` 新增未保存脏状态提示条。
- 新增零依赖 WCAG AA 对比度校验脚本 `tools/check_contrast.py` 并接入 CI `lint` job。
- 同步升级 `src/__init__.py`、`web/index.html`、`README.md`、`README.en.md` 至 `4.0.0`。

## [3.3.1] - 2026-12-23

收口 `v3.x` Web 看板与部署体验。

### 新增与修复

- `web/js/pages.js`（「需求响应」页）新增「多站 VPP FlexEnvelope 聚合演练（v3.3）」卡片（直连 `POST /api/vpp/dispatch`，支持切换站点 B 故障、站点 C 压差降额、缺额告警与 ECharts 包络/实配柱状图）。
- 修复「充放电调度」页旧策略对比卡基准策略最高温恒定标红的问题（改为对比 `engineCfg().thermal.temp_normal_max` 阈值动态判断）。
- `web/css/app.css` 优化 `.brand-sub`（防孤字换行）与 `.sb-hint` 排版。
- 新增 `.dockerignore`，避免敏感 `config/`、`.solve_cache/` 与测试资产打入容器镜像；更新 `README.md` `v2.0–v3.3` 能力矩阵并更正过时的 CBL 声明。
- 同步升级 `src/__init__.py`、`web/index.html`、`README.md`、`README.en.md` 至 `3.3.1`。

## [3.3.0] - 2026-12-23

完成 `v3.0` 升级方案 **Phase 3.4**（五阶段全量收官）：边缘协议驱动契约、簇级 BMS 健康与孤岛联锁、`Sensor/Belief` 版本化时序模型、多站 VPP `FlexEnvelope` 聚合、Docker Compose 与 ComStock 基准脚本。

### 新增（Added）

- **边缘协议与簇级 BMS 联锁**（`src/adapters/`，全部保持 `EMS_WRITE_ENABLED=false` 默认只读，可选依赖懒加载）：
  - `ems_protocol.py`：扩展压差/温差健康降额、簇故障位图强停与离网孤岛保护；
  - 新建 `modbus_tcp.py`、`mqtt_adapter.py`、`iec104_adapter.py`、`ocpp_adapter.py`、`openadr_adapter.py`（XML 拒绝 DTD/ENTITY 防 XXE）。
- **`Sensor/Belief` 版本化模型**：`src/data/ts_store.py` 新增 `sites` / `sensors` / `beliefs` 表与严格防泄漏 `query_beliefs_as_of()`。
- **多站 VPP 聚合**：新建 `src/engine/vpp_aggregator.py` 实现 `FlexEnvelope` 包络线聚合与故障/降额自动重分配；`backend/server.py` 新增 `GET/POST /api/sites` 与 `POST /api/vpp/dispatch`。
- **部署与真数据基准**：新增 `Dockerfile`、`docker-compose.yml`（`redis`/`timescaledb` 可选 profile）与 `evals/benchmarks/comstock_benchmark.py`。
- 同步升级 `src/__init__.py`、`web/index.html`、`README.md`、`README.en.md` 至 `3.3.0`。

## [3.2.0] - 2026-12-23

完成 `v3.0` 升级方案 **Phase 3.3**：现货市场偏差考核、辅助服务收益叠加（二次调频 + 上/下旋转备用）、负电价电网互斥与碳感知双目标 Pareto。

### 新增（Added）

- `src/utils/config.py` 新增 `AncillaryMarketConfig` 与 `CarbonConfig`（默认全关闭保零回归）。
- 新建 `src/models/market_profiles.py`：提供典型分时边际碳排放因子、调频/备用容量价格曲线与负电价检测。
- `src/agents/storage_optimization_agent.py`（`highspy` 主路径与 `PuLP` 回退路径同源）：
  - 收益叠加连续变量 `R_up` / `R_dn` / `R_reg`，硬耦合功率包络与 SOC 持续时间余量，计入调频预期吞吐衰减成本；
  - 现货日前/实时偏差考核死区 epigraph 罚金；
  - 负电价时段自动启用电网买卖电互斥二进制 `grid_mutex_steps`；
  - 内部碳价双目标标量化与 `compute_carbon_pareto()` 前沿扫描。
- `src/engine/billing_reconciler.py` 支持 `enable_ancillary=True` 自动汇总辅助服务净收益与调频衰减并保持守恒残差 `< 0.01 元`。
- `backend/server.py` 新增 `POST /api/market/stack` 与 `POST /api/carbon/pareto`；`web/js/pages.js`「充放电调度」页新增「收益叠加与碳感知 Pareto（v3.2）」卡片与双 ECharts 图。
- 同步升级 `src/__init__.py`、`web/index.html`、`README.md`、`README.en.md` 至 `3.2.0`。

## [3.1.0] - 2026-12-22

完成 `v3.0` 升级方案 **Phase 3.2**：规划期容量选型与全周期财务评估、保修寿命/SOH 折减耦合、月度 `Bid-to-Bill` 守恒对账单与 Excel 导出。

### 新增（Added）

- `src/utils/config.py` 新增 `WarrantyConfig`；`src/models/battery_degradation_model.py` 新增 `effective_life_years()` 与 `capacity_fade_curve()`。
- 新建 `src/engine/asset_sizing.py`：零新增依赖财务函数（`compute_npv` / `compute_irr` / `compute_payback_years` / `compute_lcos`）、典型日年化加权提取器与 `ThreadPoolExecutor` 并发容量网格寻优（含 `3×3` CAPEX × 价差敏感度矩阵）。
- 新建 `src/engine/billing_reconciler.py`：并发核算整月尖/峰/平/谷购电、1583 号基本电费前后对比、DR 净额、辅助服务预留项、HVAC 辅机成本与衰减计提，并严格校验守恒残差 `< 0.01 元`；支持 `openpyxl` 双表 Excel 导出。
- `backend/server.py` 新增 `POST /api/sizing/run`、`POST /api/billing/reconcile`、`GET /api/export/bill?month=YYYY-MM`（含严格月份正则防注入）。
- `web/js/app.js` 与 `web/js/pages.js` 新增独立导航页「选型与对账」（容量选型表、现金流柱线图、3×3 敏感度表、月度对账单与 Excel 下载）。
- 同步升级 `src/__init__.py`、`web/index.html`、`README.md`、`README.en.md` 至 `3.1.0`。

## [3.0.0] - 2026-12-22

完成 `v3.0` 升级方案第一期（Phase 3.0 存量工程收口 + Phase 3.1 光储充一体化与可平移负荷），默认开关保持向后兼容，核心运行零新增强制依赖。

### 新增（Added）

- **Phase 3.0 RBAC 路由级强制鉴权与多用户兼容**：
  - `backend/auth.py`：支持可选 `users` 多用户映射（`viewer` / `operator` / `admin`），无 `users` 字段的老 `auth.json` 自动视为单账户 `admin`；新增 `role_of()`、`list_users()`、`upsert_user()`、`delete_user()` 与按用户 `must_change(username)`。
  - `backend/server.py`：实现 `require_permission(action)` 依赖并挂载至全部受保护业务路由，越权返回 `403` 并写入链式哈希审计链；新增 `GET/POST/DELETE /api/auth/users`。
  - `backend/server.py` & `web/js/pages.js`：将 2-RC HVAC 与扩展老化对比（`POST /api/physics/compare`）、AI 参数寻优试算与管理员审批（`POST /api/search/run`、`POST /api/search/approve`）接入后端 API 与前端看板；系统设置页兼容非管理员角色并新增 RBAC 会话与账户管理卡。
  - `pyproject.toml`：在 `[project.optional-dependencies]` 预留 `redis`、`edge`、`postgres`、`ocpp` 可选分组。
- **Phase 3.1 光储充一体化与可平移负荷**：
  - 新增 `src/models/pv_model.py`（零依赖光伏出力估算与校验）及 `src/utils/config.py` 中 `PVConfig`、`DeferrableLoadConfig`、`TransformerConfig`。
  - `src/agents/storage_optimization_agent.py`：`highspy` 主路径与 `PuLP` 回退路径同源实现光伏消纳、弃光惩罚、防逆流限制、可平移负荷/EV 柔性充电与受电变压器总容量约束（常规正价差 **0 新增二进制变量**；仅上网电价高于购电价时按需启用互斥二进制）。
  - `src/utils/demand_charge.py` 扩展 `grid_import_kw()` 并新增 `check_backfeed_violation()`；`src/data/upload_adapter.py` 兼容 `pv_kw` / `ev_load_kw` / `export_price` 可选列。
  - 新增 `POST /api/microgrid/simulate` 与「充放电调度」页「光储充协同与可平移负荷（v3.0）」交互卡片与 ECharts 曲线。
- 同步升级 `src/__init__.py`、`web/index.html`、`README.md`、`README.en.md` 至 `3.0.0`。

## [2.2.0] - 2026-12-22

将 `v2.1.0` 新增后端能力接入 Web 控制台并完成远端 GitHub 历史衔接。

### 新增（Added）

- `web/js/pages.js`（「运行追溯」页）新增「实用化进阶引擎（v2.2）」4 张交互卡片：
  - 月度需量联合优化 & DR CBL 结算参数卡（读写 `POST /api/params`）；
  - 链式哈希审计与就绪探针卡（调用 `GET /api/audit/verify` 与 `GET /api/readyz`）；
  - 15 min 滚动 MPC 影子回测卡（调用 `POST /api/mpc/backtest`，支持 24/48/96 步视界与含需量开关）；
  - 直接多步分位数预测门禁卡（调用 `POST /api/forecast/quantile`，展示数据体检结果并渲染 `P10-P90` 置信带与 `P50` 曲线）。
- 同步升级 `src/__init__.py` 与 `web/index.html` 缓存位至 `2.2.0`。

### 修复（Fixed）

- `web/js/pages.js`：修复「系统设置」纯Python 编排切换按钮仍向 `/api/params` 传递 `"纯Python"`（触发 `Literal["LangGraph", "Python"]` 422 校验错误）的问题，统一传 `"Python"`。

## [2.1.0] - 2026-12-22

将 `v2.0.0` 核心实用化模块接线至后端 API 层（所有新开关默认关闭 / 只读，完全向后兼容）。

### 新增（Added）

- `backend/server.py` 参数与缓存键透传：`optimize_demand_charge`（默认 `False`）、`month_to_date_peak_kw`（默认 `0.0`）、`dr_settlement_mode`（默认 `"delta_power"`，可选 `"cbl"`），自动注入 `_solve_cfg` 与 `DRSignal` 并纳入缓存键哈希。
- 新增存活/就绪探针（免鉴权，零敏感字段）：`GET /api/healthz`、`GET /api/readyz`（核查 SQLite 审计链与内置数据集）。
- 新增受 JWT 保护的实用化接口：
  - `POST /api/mpc/backtest`：单日滚动 MPC 影子回测（默认 `horizon_steps=24`，绝不触碰外部设备）并写入链式哈希审计；
  - `POST /api/forecast/quantile`：返回 `DirectQuantileForecaster` 的 `P10 / P50 / P90` 区间、门禁选择原因及 `validate_load_dataset()` 数据质量体检；
  - `GET /api/audit/verify`：核验 SQLite 链式哈希审计日志完整性。
- `src/__init__.py` 与 `web/index.html` 缓存位同步升级至 `2.1.0`；新增端到端测试 `tests/test_v21_api.py`。

## [2.0.0] - 2026-12-22

面向现场实用化的五阶段全量升级（默认开关全部保持关闭/只读，与 `v1.3.0` 基线 100% 兼容）。

### 新增（Added）

- **Phase 2.0 结算真实性闭环**：
  - `src/agents/storage_optimization_agent.py`：新增 0 二进制凸 epigraph 月度最大需量联合优化（`contract` / `actual` 双模式，`highspy` 与 `PuLP` 同源），新增 `month_to_date_peak_kw`、`optimize_demand` 与 `demand_charge_delta_yuan` / `new_month_peak_kw`；`src/utils/demand_charge.py` 新增 `incremental_demand_charge()`。
  - `src/models/dr_cbl.py`：新增严格因果 High 5 of 10 CBL 基线计算与当日比例校准（钳制 `±20%`）、履约达标率门槛（默认 `80%`）与欠发罚金结算；`DemandResponseAgent` 支持 `settlement_mode="cbl"`。
- **Phase 2.1 在线滚动控制与影子模式**：
  - `src/engine/mpc_runner.py`：依托 152 ms 求解速度实现 15 min 滚动 MPC（`TelemetrySnapshot` / `MPCConfig` / `ShadowRecord` / `ShadowSummary`），内置求解失败兜底（移位计划 → 0 kW 待机）、热/SOC 安全硬联锁与可核验偏差归因恒等式。
- **Phase 2.2 真数据体检与直接多步分位数预测**：
  - `src/models/quantile_forecaster.py`：新增 `DirectQuantileForecaster`（XGBoost `reg:quantileerror` 输出单调 `P10 / P50 / P90`）+ 严格因果 Purged Walk-Forward CV + 未跑赢自动回退朴素基线的门禁路由。
  - `src/data/upload_adapter.py`：新增 `validate_load_dataset()` 数据质量体检报告。
- **Phase 2.3 物理深化与极端工况**：
  - `src/models/battery_thermal_model.py`：新增 `TwoRCHVACThermalModel`（电芯/壳体 2-RC + 子步积分 + HVAC 辅机耗电 + 自动降额保护）。
  - `src/models/battery_degradation_model.py`：新增 `arrhenius_factor()`、`calendar_aging_cost_yuan()` 与 `compute_degradation_extended()`（支持开关式温度加速老化、日历老化与自放电率）。
- **Phase 2.4 准生产工程化与体验收口**：
  - `src/data/ts_store.py`：新增线程安全 SQLite WAL 时序仓库（`meter_series` / `dispatch_runs` / `mpc_shadow_log`）与链式 SHA-256 防篡改 `audit_log`。
  - `src/services/state_store.py`：新增 `StateStore` 协议（默认内存，配置 `REDIS_URL` 可切换 Redis）。
  - `src/adapters/ems_protocol.py`：新增 `EMSAdapter`、`SimulatedEMSAdapter` 与不可逆安全硬联锁栈（默认 `EMS_WRITE_ENABLED=false` 只读）。
  - `src/services/rbac.py`：新增 `viewer` / `operator` / `admin` 最小权限矩阵（fail-closed）。
  - `src/agents/llm_explainer.py`：新增 `check_grounding_with_derived()`（验证 `a ± b = r` 派生算式来源）。
  - `tools/capture_demo_gif.py`：基于无头 Edge + Pillow 脚本化合成全新 `docs/screenshots/tideshift-demo.gif`。

### 修复（Fixed）

- `web/js/charts.js`：修复 4 张折线/柱状图 X 轴右缘“时间(h)”标签被容器微裁切（`grid.right` 统一扩至 `52`）；同步重录 `v2.0.0` 全部 5 张静态截图与演示 GIF，`web/index.html` 缓存位升级 `?v=2.0.0`。

## [1.3.0] - 2026-12-22

全链路性能重构、数学模型口径统一、边界漏洞清零与架构收口。

### 性能（Performance）

- **MILP 求解器直连 `highspy` + CSC `passModel`**：移除热约束 SOS2 二进制变量，改为等价的 0 二进制弦上 epigraph LP；衰减建模改为精确分段积分（嵌套二进制 `b[t,j] <= b[t,j-1]` + 固定端常量折叠）；仅在 DR 窗口/负电价/关闭衰减时按需添加互斥二进制。16 个真实日期串行 `min=145.4 ms / p50=152.2 ms / mean=252.3 ms`（旧 PuLP 基线 `65.6 s`，中位数加速 **431×**）；8 线程并发 32 个真实日期达 **`19.37 solves/s`**（相对单次基线吞吐提升 **1,274×**）。
- **负荷预测与默认电价提速**：`LoadForecastAgent` 改为预分配 NumPy 缓冲区 + `Booster.inplace_predict()`，`predict_simple()` 向量化 `groupby`；`upload_adapter.vectorized_default_prices()` 采用 12×96 查表，100 万行 `DatetimeIndex` 耗时 **98.5 ms**。
- **后端资源共享与并发隔离**：进程级只读共享 `_SHARED_BASE_DF` / `_SHARED_BASE_FP`，`AppState._custom_fp` O(1) 指纹；`_SOLVE_POOL` 物理核线程池与每会话 `pe_lock` 取代全局 `_PE_SINGLE_FLIGHT_LOCK`；磁盘 LRU 按每 10 次写入节流。

### 修复（Fixed）

- **衰减口径偏差归零**：`battery_degradation_model.py` 与 `storage_optimization_agent.py` 统一为精确分段积分衰减（`soc_degradation_segments` 单一事实来源），消除原 37.75 元（9.0%）偏差；`2024-07-30` 基准更新为套利 `1771.46` / 衰减 `416.63` / 净收益 `1354.84` / 最高温 `44.74 ℃` / 等效循环 `1.5624`。
- **DR 防作弊与物理校验闭环**：按需互斥二进制封死高补贴/负电价同时充放电骗补贴漏洞；支持 `valley_filling`；`_check_thermal_safety` 从 DR 起点仿真至日末并二分安全降额复核；`_check_energy_floor` 按真实净负荷 `load - base_power` 校验；区分“功率裕度不足”与“SOC 不足”拒绝文案；多 DR 串联实时重放温/SOC 并在 SOC 裁剪时联动扣减补贴。
- **预测零泄漏与稳健性**：`LoadForecastAgent.predict()` 与 `predict_simple()` 严格排除预测日及未来数据（`timestamp < forecast_dt.normalize()`）；提取 `_safe_mape_rmse()` 根除除零。
- **基准策略时间因果律**：`baseline_strategy()` 按连续谷/非谷段与后缀余量推进，实算 `energy_balance_error_kwh`。
- **安全与竞态硬化**：`llm_explainer.py` 改走 `safe_urlopen`（防 SSRF）；`/api/providers/save` 校验 Pydantic schema 与 SSRF 并隔离多用户凭据（消除进程级 `set_default_credentials` 覆写）；`AppState.solve_epoch` 防止陈旧求解/对话回写覆盖新状态；`_data_fingerprint` 改为顺序敏感 `sha256`；`MODEL_CALIBER_VERSION = 2` 防命中旧缓存；`ParamsReq` 合并后复核 `soc_min < soc_max`；`dr_trigger` 严格 `strptime("%H:%M")`；`cache_security.py` 增加 `_KEY_LOCK`、按 mtime 感知密钥切换、唯一临时文件与 Windows 并发 `os.replace` 保护锁、单次 `open+fstat` 与数组形状校验；修复 `chat_agent` 负小时/零除与 `parameter_search` `bool`/浮点校验及 `used_steps` 计数。

### 架构与前端（Changed）

- 提取共享核心 `src/agents/scheduling_pipeline.py`，`CoordinatorAgent` 与 `LangGraphCoordinator` 薄包装收敛，双编排同构。
- `page_dr` 与 `web/js/pages.js` 接通动态 `soc_constraint` / `power_constraint` 与配置化温度阈值；`web/index.html` 缓存位同步至 `?v=1.3.0`。

## [1.2.4] - 2026-10-12

一次**安全与工程完备性修复**，来自外部代码审查（`review/reports/`）。SemVer 取 patch：
不改任何业务口径——README「量化成果表」的五个 headline 数字逐字未变（慢档 39 项全绿复算）。

单独占一个缓存位是因为前端有两个文件被改了（`pages.js` / `app.js` / `charts.js`），
不升 `?v=` 的话老用户继续吃旧 JS。

### 安全（Security）

- **反序列化 RCE（CRITICAL）**：`src/utils/cache_security.py` 的 `RestrictedUnpickler` 用
  `name.startswith(prefix)` 判白名单，而 `find_class` 收到的 `name` 是**点号全名**
  （`src.utils.logger`）——`startswith("src.")` 放行之后，`super().find_class()` 仍按点号
  逐级取属性，于是 `src.utils.logger` 能一路走到 `os.system`。
  实测 8 种绕过载荷全部执行成功。**修法不是收紧前缀，是删掉 pickle**：缓存改成
  `TSJ1` + sha256-HMAC + UTF-8 JSON（`_MAGIC = b"TSJ1"`），彻底没有可执行语义。
  5 个真实 `.pkl` 里只有 4 个 dataclass、ndarray 与一个 `pd.DatetimeIndex`，JSON 完全够用。
  旧 `.pkl` 与 `HMAC1` 格式一律按**缓存未命中**处理（不报错、不迁移）。
- **SSRF（HIGH）**：`src/utils/url_guard.py` 原按黑名单挡 IP，漏了
  `::ffff:127.0.0.1`、`::`、`100.100.100.200`（阿里云元数据）、`100.64.0.0/10`（CGNAT）、
  `198.18.0.0/15`。改成 `ipaddress` 的 `not addr.is_global` 单一判据 + IPv6 解包。
  另外发现 `urllib.request.build_opener` **两次都让 IP 固定失效**：系统代理会自己解析
  主机名（探针看到连接落到 `127.0.0.1:4780`），加 `ProxyHandler({})` 后 `build_opener`
  仍把默认 handler 排在前面（连接落到 `rebind.example.com:80`）。改成直接用
  `http.client` 建连，并拒绝 301/302/303/307/308。
- **solve 缓存文件名路径穿越（HIGH）**：`save_signed`/`load_signed` 只做
  `os.path.join(cache_dir, filename)`，而 `filename` 的一个来源是请求参数——
  `SolveReq.date` 被原样拼进页面级缓存键，而 `pd.to_datetime('2024-07-15/../../..')`
  **解析成功**。两个普通鉴权请求即可在仓库树里写出带真实 HMAC 签名的文件；
  换成指向另一天缓存条目的穿越路径即形成跨条目投毒。双层堵死：
  `cache_security._is_safe_cache_name()`（basename 判据 + 显式拒 `"."`/`".."`/分隔符/空字节）
  与 `SolveReq.date` 的 `field_validator`（`^\d{4}-\d{2}-\d{2}$` **且**必须是真实存在的日期）。
- **登录锁定可被挤掉（HIGH）**：`backend/server.py` 的失败计数原用
  `pop(next(iter(d)))` 做容量淘汰，攻击者刷 10000 个不同用户名就能把受害者的锁定记录挤出去。
  改成 `_login_entry_evictable()` 只淘汰**已过期**条目，`_login_prune_over_cap()` 在
  10000→20000 之间腾挪；锁定期内的条目永不被淘汰。
- **`/docs`、`/redoc` 在鉴权之外（HIGH）**：改为默认关闭（`_ENABLE_DOCS` 环境变量开启），
  并加 `_DOCS_CSP`。**请求体大小限制（HIGH）**：新增纯 ASGI 的
  `BodySizeLimitMiddleware`（默认 1 MiB，`/api/upload` 豁免）——不能用
  `BaseHTTPMiddleware`，它会先把 `receive` 读完，限制就形同虚设。
- **密钥文件权限**：新增 `src/utils/file_perms.py` 的 `harden_file_permissions()`
  （`chmod 0o600` + Windows `icacls`），`backend/auth.py` 的 `_harden_permissions` 改为调用它。

### 修复（Fixed）

- **DR 收益闸门的两套口径**（审查报告 3.3）：`DemandResponseAgent` 原来在**生成
  `adjusted_power` 之前**就做收益判定，用的是 `_check_dr_revenue()` 里手写的
  `* 0.8` 响应率、`* 1.5` SOC 系数、`/ 2`、`/ cycle_life` —— 与
  `BatteryDegradationModel` 完全不同的第三套账。后果是 07-30 那次：target 500 kW、
  基础调度已贴着 1000 kW 额定功率，旧实现估出"补贴 565.6 / 衰减 56.56 / 净赚 509.04"，
  于是返回 `accepted=True`，而实际 `response_power_kw = 0.0`——**一分钱没赚，一天白算**。
  现在收益判定移到 `adjusted_power` 生成之后，改为对
  `self.degradation_model.compute_degradation_from_power()` 做**同一模型内的差分**，
  并保留 `profitable`/`estimated_subsidy`/`estimated_degradation`/`net_revenue` 四个键。
  07-15 独立复现同一"假接受"模式（旧闸门估 505.08 元净赚、实际 0 kW）。
  对外可见变化只有 `dr_events_count`（07-15 由 2 变 1），五个 headline 数字逐字未变。
- **衰减模型分母口径**（审查报告 3.3 后半）：审查建议"100% DoD 应是 4000 次，
  分母该从 6000 改小"。**实测证明方向相反**，故不改分母，改注释并加守卫：
  寿命幂律 `L(d) = 4000·d^(-k)`、`k = ln(6000/4000)/ln(1/0.8) = 1.8171`；
  实际窗口 DoD=0.70 下本模型 `equivalent_cycles = 0.9520` → **253.87 元/循环**，
  物理口径 `L(0.70) = 7648 次` → **209.22 元/循环**，比值 **1.21 偏保守**。
  改成 ÷4000 会把保守度推到 **1.82 倍**，更容易把赚钱的 DR 判成不划算。
  新增审计函数 `physical_lifetime_cycles(dod)`（不在成本路径上）与
  `tests/test_physics_constants.py::test_degradation_is_conservative_vs_physical`。
- **XGBoost 对比跨口径**（审查报告 3.8）：README 拿**单日** 3.12% 比**测试集多日平均**
  3.01%，同日朴素基线其实在 `load_forecast_agent.py:600` 就算出来了，是 **2.6869%**。
  改为同口径比较，差距 **0.43 个百分点**（原报 0.11 pp）。⚠️ 方向不变——XGBoost 仍然输给
  朴素基线，只是输得更多；这是量级/口径错误，不是结论错误。
- **前端数值漂移**（审查报告 3.7）：`web/js/pages.js` 硬编码 `[3.0, 1.5, 1.0, 1.8]`
  画衰减系数图，而引擎按 `config.py` 的 `"0.8-1.0": 2.0` 收费——用户看到 1.8、优化器按 2.0 算。
  改为从 `/api/bootstrap` 的 `engine_config` 读，后端未下发时显示 `—`（而不是 0 或一份抄来的常数）。
  同样处理热参数与求解阶段时间线。
- **其他真实缺陷**：`evals/grounding.py:50` 的 `zip(flagged, flagged_nums)` 把误报列表错位；
  `chat_agent.py:245` 的潜在 `AttributeError`；`parameter_search_agent.py` 的流编码。

### 新增（Added）

- **`pyproject.toml`（P2.2）**：可 `pip install -e .`（**不支持** `pip install .`——`web/` 与
  `data/` 按 `__file__` 定位项目根）。版本号仍由 `src/__init__.py` 单一来源（`dynamic = ["version"]`）。
  `[tool.ruff]` / `[tool.mypy]` 也在这里。pytest 配置**留在 `pytest.ini`**（单一归属，不搬家）。
- **ruff + mypy + pre-commit（P2.1）**：此前全仓 grep `ruff|mypy|flake8|black|pylint|isort|pre-commit|bandit`
  **零命中**。新增 `.pre-commit-config.yaml` 与 CI 的 `lint` job（`ruff check --output-format=github .` + `mypy`）。
  规则集刻意**不含** `UP`/`ARG`/`PT`/`SIM`——那会一次性重排全仓，淹没真正的修复。
- **`repro` 标记与 CI 专线（P1.8）**：`tests/test_experiments_repro.py` 现在同时带
  `slow` + `repro` 两个标记，CI 新增 `repro-tests` job（`pytest -m repro`，约 60 s）。
  默认通道对物理常数改动完全瞎（实测 `soc_min 0.20→0.15` 时快档 300 项全绿、只有 4 项报红，
  而那 4 项全在 `-m "not slow"` 之外）。现在两层都有：常数本身由
  `tests/test_physics_constants.py` 在快档钉住，结果漂移由这条专线管。
- **测试**：`tests/test_physics_constants.py`（16 项，把物理常数钉在快档）、
  `tests/test_dr_revenue_caliber.py`（7 项，含"零响应不得判为赚钱"）、
  `tests/test_packaging.py`（14 项，解析 `pyproject.toml`）、
  `src/utils/file_perms.py`、`tests/test_cache_security.py` 的路径穿越一节（12 种载荷）、
  `tests/test_server_api.py` 的 `date` 入参一节（14 种载荷 + 1 条反向护栏）。

### 变更（Changed）

- `src/agents/storage_optimization_agent.py`：`optimize()` 由 273 行拆成四段
  （`_prepare_inputs` / `_build_milp_model` / `_check_solver_status` / `_extract_result`），
  建模产物用新增的 `_MilpModel` dataclass 传递。**纯搬移**——快档 364 项与拆分前逐项一致，
  慢档 39 项与五个 headline 数字一字未变。
- `tests/test_web_assets.py` 增加 `?v` 与 `__version__` 的一致性判据；`README.md` / `README.en.md`
  补 `pyproject.toml` 说明与 `pip install -e .` 的反例标注。

### 补记（Docs backfill，P2.5）

审查报告指出 CHANGELOG 落后于 git 历史。1.2.3 之后、本次修复之前还落了 8 笔提交
（2026-10-05 ~ 10-09），除第一笔外都是**纯文档提交**——改的是 README 与内部文档，
没有动代码、没有单独占缓存位，此前一节没记。补在这里
（`3241b93` 那笔已由 1.2.3 节覆盖，不重复）：

- `4049f81` **README 补「给评审者的 5 分钟路径」与实验读数，并新增 headline 复现测试**：
  这一笔不只是文档——它新建了 `tests/test_experiments_repro.py`，把量化成果表的 4 个
  绝对值（套利 1816.27±0.5、衰减 388.37±0.5、最高温 46.92±0.2、等效循环 1.4564±0.01）
  钉成可复算的，此前这 5 个数在 `tests/` 里命中 0。中英 README 各加「给评审者的
  5 分钟路径」与「技术选型问答」两节。当时测试规模写的是"快测 294 + slow 39 = 333"，
  下一笔（`3241b93`）把它换成关系式口径，因为写死的数会随每次加用例腐化。
  1.2.4 又给这份测试加了 `repro` 标记与 CI 专线（见本节「新增」条）。
- `a77332e` **截图作废说明前移到图片下方，调度日与年化口径各收敛为一处权威**：
  此前同一口径在 README 里有两处说法，读者无法判断哪一处是权威；现在每处只留一个出处。
- `4f42757` **看板截图用 `capture_screenshots.py` 重录入库，内部文档同步收敛**：
  截图从手工截取改为工具复现，重录时的版本是 v1.2.3（`README.md:47` / `:179` / `:1039`
  与 `README.en.md:119` / `:718` 里那个版本号是**历史事实**，不随版本升级改动）。
- `c7f7d47` **公开文档结构收敛，复现判据统一指向 `docs/experiments.md`**：
  此前"怎么复算这五个数"散在 README、CHANGELOG 与 experiments.md 三处。
- `ed9b1be` **`.gitignore` 本机启动包装忽略项的注释表述精简**（无行为变化）。
- `5989183` **精简 README 重写条目的措辞**（无事实变化）。
- `25f0b43` **补记 10-07 那次改写导致的 `70ea9ae` 引用失效，标注现用 SHA `63ddd2b`**：
  文档里引用的 commit SHA 在历史被改写后会指向不存在的对象，这正是审查报告 3.10 提到的
  同一类问题（README 里指向不存在 Run ID 的引用，见下一条）。
- `e17ff73` **摘掉已失效的 CI Run ID 引用**：README 曾引用 `Run 35486570178` 与
  `Run 35446508669` 作为"公开 CI 三次连续绿"的证据，而这两个 Run 在 Actions 页面里
  打不开——等于主动引导面试官去撞 404。已改为不依赖具体 Run ID 的表述。

### 说明（Notes）—— 历史 Run ID 与 SHA 为何不再可达（1.2.4 查明）

上一节那条 `e17ff73` 只处理了 README，当时的判断是"个别 Run 被清理了"。1.2.4 期间
用 GitHub REST API 直读仓库元数据后，真实原因清楚了，记在这里以免后来者反复排查：

- **当前公开仓库 `qingfeng092802/TideShift` 的 `created_at` 是 `2026-10-09T04:13:40Z`**
  （北京时间 12:13:40），**晚于本地 HEAD `e17ff73` 的提交时间（10-09 10:27:32 +0800）**。
  也就是说这个仓库是**新建后一次性导入的**，而不是本机这条 51 笔历史的原仓库。
- 因此 `GET /repos/.../actions/runs/<id>` 对 `35486570178`、`35446508669`、`35496788350`、
  `35478561322` **一律 404**——它们属于被替换掉的那个仓库。本文件与 `requirements.lock`
  里引用的这些 Run ID 是**当时的真实证据**，但在当前仓库里**永久不可查**，属历史叙述，
  不作改写（改掉就是伪造记录）；只在此处标注可达性。
- 当前仓库的 CI 记录是**另起的 5 条**，全部 `success`：`#1` push（`2026-10-09T05:12:46Z`）
  与 `#2`~`#5` 四次 nightly `schedule`（10-09 / 10-10 / 10-11 / 10-13）。
  所以「CI 连续多日全绿」这个说法**在当前仓库里仍然有据可查**，只是凭据是 Actions 页面上
  这 4 条 schedule 运行，而不是本节上面引用的那些旧 Run ID。
- 同源问题也影响 SHA：`git filter-branch` 改署名后所有 SHA 已变，`70ea9ae` / `e50a0ec` 一类
  旧 SHA 在当前历史中不可达，`25f0f43` 那笔已就本文件内的引用做过标注。
- **`e17ff73` 那笔漏了 `.github/workflows/ci.yml`**：它只清了 README，而同一对失效 Run ID
  还留在 CI 定义的两处注释里（`full-tests` job 中解释"为何不能再加 `-q`"的段落）。
  远端快照其实已经删干净了，本地工作副本反而还带着——直接推送会把这两条死链**又推回公开仓库**。
  1.2.4 期间用 REST 逐文件比对远端 tree 与工作副本时发现，已按远端措辞删掉这两处 Run ID
  （只删 ID，保留"合并前那次运行""只能靠数圆点确认 277"等仍然成立的事实描述）。

### 验证（Verified）—— 1.2.4 全量门槛

- **本机全量**：`pytest -o addopts= -q`（快档 405 + `slow` 39 = **444 项**）
  **`444 passed in 854.35s (0:14:14)`**，exit 0（Python 3.13.9 / Anaconda / Windows）。
  这是 1.2.4 的验收口径：修复前基线 339 项，新增/扩充 105 项后全绿。
- **同步后在 `C:` 仓库上复跑全量**：**`444 passed in 893.15s (0:14:53)`**，exit 0。
  这一遍跑的是**即将推送的那份内容**（不是工作副本），另加 `ruff check .` →
  `All checks passed!`、`mypy` → `Success: no issues found in 28 source files`。
  工作副本与 `C:` 仓库的 65 个受管文件由脚本自检逐个 `git hash-object` 比对，**逐字节相同**。
- **静态检查**：`ruff check .` → `All checks passed!`；`mypy` → `Success: no issues found in 28 source files`。
- **`repro` 专线**：`pytest -m repro --collect-only` → `5/444 collected`，证明命令行 `-m`
  覆盖 `pytest.ini` 的 `addopts -m`，CI 里那条 `pytest -m repro` 无需再加 `-o addopts=`。
- **对外口径不变**：`2024-07-30` 与 `2024-07-15` 两个调度日的五个 headline 数字
  （套利 1816.27 / DR 补贴 172.83 / 含 DR 净收益 1567.82 / 最高温 47.08 / 等效循环 1.5798）
  在新旧口径下**逐字相同**（差异 0.0），故 README 量化成果表与截图无需重录。
  唯一对外可见变化是 07-15 的 `dr_events_count` 由 2 变 1（旧实现对一个 0 kW 的"假接受"
  也计数，见本节「修复」条）。

## [1.2.3] - 2026-10-05

HTML 入口改走协商缓存。**这一笔没有前端呈现层改动**，动的是 `backend/server.py` 与测试；
单独占一个缓存位是因为它改变了"`?v` 能不能送达浏览器"这件事本身。

### 为什么只升 `?v` 治不了上一节那个病

`index.html` 自己也没有 `Cache-Control`，走的是启发式缓存。后果是旧 HTML 会继续引用 `?v=1.2.1`，
**"把缓存位升到 1.2.2"这一步本身就送不出去** —— 用户必须硬刷新一次才能看到 1.2.2 的东西。
1.2.1、1.2.2 两节各写了一遍"要硬刷新"，那是在给这个缺陷打补丁式说明，不是解法。

### 变更（Changed）

- `_GuardedStaticFiles.get_response()` 给 HTML 加 `Cache-Control: no-cache`：入口文档每次带
  `If-None-Match` 问一次 ⇒ 未变更时 304（只回头部，不重传正文），变更后立刻拿到新 `?v`。
  `no-cache` 不等于 `no-store`，文件仍留在磁盘缓存里。
- css/js **不给** `no-cache`：它们靠 `?v` 换 URL 失效，正是要被缓存的那部分；
  给它们加就等于每次回源，缓存位失去意义。这条不对称是刻意的，已钉成用例。

### 测试（Tests）

- `tests/test_web_assets.py` +3 条 fast 判据（9 → 12 passed，1.19s）：入口 no-cache、
  带缓存位的资源仍可缓存、`If-None-Match` 回 304 且正文为空。
  第三条同时钉住"ETag 必须存在" —— 没有 ETag 的话 `no-cache` 的代价会从回头部变成全量重传。
- 全量 297 collected / 0 failed / 0 error / 0 skipped（`--junitxml` 读数，`-q` 的汇总行在本环境被吞）。
  快测数从 294 涨到 297 就是这 +3，`README.md` / `README.en.md` 里那两处计数同步改成
  **复算口径**（写关系式不写死数）：`pytest -o addopts= -q -m "not slow" --collect-only | grep -c ::` 复算。

## [1.2.2] - 2026-10-05

设置页"一屏一张卡"：两屏里并排的 3~5 张 `.panel-card` 合成一张，分组改由分隔线与小节标题承担。
缓存位又进一位 —— 本轮唯一的 JS/HTML 改动是一处类名，动缓存位的理由是 CSS。

### 为什么缓存位再动一次（这次是我自己重复踩坑）

1.2.1 那一节开头写的正是"`?v` 已被缓存过一版中间构建 ⇒ 改动对老用户不可见"，结果本轮又把它们
挤进了同一个 `?v=1.2.1`：布局修复先发出并被缓存，卡片合并后落地，用户刷到的还是前者。
截图里的现象可以佐证 —— 下拉不裁字、`添加模型` 单行、pill 横向、时段一行一档、额定功率满宽
都在（1.2.1 的东西），只有分卡没合（本轮的东西）。往后一个缓存位只对应一次交付。

### 变更（Changed）

- **网格容器自己当那张卡**：`.set-panel .mp-grid3` / `.set-panel .sch-grid` 拿到
  `background:var(--bg-card)` + 一层外框 + `border-radius:var(--radius)`；`gap` 由 14px 归 0、
  `align-items` 由 `start` 改 `stretch`（一张卡内部三列当然等高，与 1.2.1 的"不要底部空洞"不冲突——
  空洞的根因是卡各自有框，不是等高本身）。列内去掉边框后，原来"两条相邻边框 + 底部参差"的碎感消失。
- **列间一条竖线，列内小节间一条横线**：`.mp-col + .mp-col` / `.panel-card + .panel-card` 加 `border-left`；
  列内 `.panel-card + .panel-card` 加 `border-top` + `margin/padding-top:14px`。`.mp-danger`
  保留自己的红框（它是"危险操作"语义，不是普通小节）。
- **模型设置第一列由 `.panel-card` 改裸 `.mp-col`**：只装一个"编辑供应商"小节，留着卡外观会让新卡
  第一列多一圈边框。这是本轮唯一的 `pages.js` 改动；DOM 层级、子导航、JS 绑定全未动。
- **窄屏折行时竖线自动换横线**：`@media (max-width:1180px)` 下 `border-left:none` + `border-top:1px`。
  不处理的话单列布局里会留一条贴边的竖杠。

### 特异性：三条必须记住的顺序依赖

- 选择器一律带 `.set-panel` 前缀抬到 (0,3,0)，压过 `html.compact .panel-card{padding:12px 14px}` 的 (0,2,0)。
- `html.compact .mp-grid3{gap:12px}` 反过来压过容器的 `gap:0`，需要 `html.compact .set-panel .mp-grid3{gap:0}` 按回去。
- 分隔线规则必须比"去卡外观"的重置规则多一级：先写的 `border:none`（简写，含 `border-left:0`）
  会把后面低特异性的 `border-left` 整条吃掉，实测表现就是竖线一根都不出现。
  第一版就是这么错的，同屏还留着"新卡里套旧卡"。

### 实测（同源 iframe + `app.css?bust=`，绕开缓存读真样式）

- 1440×900：外层拿到卡的身份 —— `background:var(--bg-card)`、`border .667px solid var(--border)`、
  `border-radius:var(--radius)`、`padding 0`、`gap 0px`、`align-items:stretch`；
  第二/三列 `border-left .667px` 而自身 `background:rgba(0,0,0,0)`（透明，边框色才是分组手段）；
  列内第二段 `border-top .667px` + `margin-top 14px` + `padding-top 14px`；
  `.mp-danger margin-top 14px` 且红框 `rgba(217,48,48,.35)` 独立保留。
- **三列等高由 `stretch` 给出**：三列实测高度 `165 / 165 / 165`，容器 `166`（1px 是边框）。
  这与 1.2.1"去掉强制等高"不矛盾 —— 那次的病根是每列各自有框，等高就把空洞显出来；
  现在框只有外层一张，等高正是想要的效果。
- **compact 模式不破坏分隔线**：`html.compact` 1440 下三列高度与边框读数与普通模式逐项一致
  （靠的就是 `html.compact .set-panel .mp-grid3{gap:0}` 那条反向覆盖）。
- **900×900（单列分支）**：列间 `border-left 0px none`、`border-top .667px solid`，
  即折行后改由横线分组，不会留一条贴边的竖杠。
- **外观主题屏未受影响**：两张卡仍是 `bg var(--bg-card)` + 各自边框，卡间距实测 `14px`
  （若那条已删除的 `margin-top:14px` 还在，这里会读成 28px —— 用它当回归读数）。
- 主题口径两套都留：浅色 `bg rgb(255,255,255) / radius 10px`，深色 `rgb(19,19,25) / radius 14px`；
  `?v=1.2.1` 那轮报的是浅色数，本轮探针默认深色（`:root` 即深色，浅色靠 `[data-theme]` 覆盖）。
- **口径说明**：上面这组数是**没套 `.settings-layout`** 的探针量的。可以这样用是因为这几项都与宽度无关
  （`background` / `border` / `border-radius` / `gap` / `align-items` / 各 `padding-top`）；
  **凡涉宽度的结论一律以套上外层的那组为准**，见 1.2.1 一节的「口径修正」块。
  套上限宽后的真实尺寸：卡片可视 `716 / 876 / 906`（nav `360 / 200 / 170`），三列各 `238 / 292 / 302`。
- `pytest tests/test_web_assets.py -q` → 9 passed（本笔只动 CSS 与一处类名；缓存位与 `__version__`
  一致性由该文件钉住）。"送达"那三条判据与 12 passed 属于下一笔 [1.2.3]。

### 本节的事后修正（同一天，2026-10-05）

写完 1.2.2 后回头看 1.2.1 那批数，发现它们和真实页面宽度对不上，追查出来是本文件和上一版共同的探针口径问题：
探针里没放 `.settings-layout` 外层，而它带 `max-width:1100px`。逐条重测后已把 1.2.1「布局修复」一节的数改准，
其中「优化选项稳定 2×2」方向被推翻（默认三列下是 1×4），「额定功率 635/310」改成 `256/121`。
改法是在原位标注，不删原结论的推理部分 —— 那两条 ⚠️ 旁边同时留了"当初为什么这么写"和探针自己犯的错
（拿长 option 文本量 `fmtShort()` 的短名，读出一个不存在的裁字缺陷）。

### 没动

- **外观主题屏**：`.ap-wrap`（竖排两张卡、`max-width:900px`）不命中上面任何作用域，保持原样。
  中途给写过一条 `.set-panel .ap-wrap > .panel-card{bg/border/radius}` 的合并规则，验基线时删掉了：
  基类 `.panel-card` 本来就有这三条（`app.css:334`），那条规则是 no-op，而配套的
  `+ .panel-card{margin-top:14px}` 会和 `.ap-wrap` 自带的 `gap:14px` 叠成 28px。
  结构上也不该合：那块屏是"主题预览卡选择器"与"四行开关"两种语义，一条横线切不出分组。
- **子导航（模型设置 / 调度参数 / 外观主题）**：本轮只改"一屏之内的卡片数"。
- **调度参数与模型设置都保持 3 列**（用户拍板，接受列内退化成 1×4 / 上下排的后果）。
  因此 `.opt-grid` 的 `minmax(150px,1fr)` + `max-width:320px` **两条都不是死代码，别顺手清**：
  三列下它们永远只撂 1 轨（看着像没用），但视口 <1180 折成单列、可用宽 840 时，
  正是 `max-width:320px` 把 auto-fit 的 5 轨（`5×150+4×12=798 ≤ 840`）压回 `"154px 154px"` 两轨，
  2×2 才成立。删掉限宽就会变成一行五个。
- 1.2.1 "没动"清单里的三条原样保留。

## [1.2.1] - 2026-10-05

设置页两屏的布局修复 + 图标覆盖补全（对话气泡 / toast / 求解阶段标签），外加一次被迫的缓存位再进一位。

### 为什么 1.2.0 之后还要再动缓存位

`?v=1.2.0` 已经被浏览器缓存过一版中间构建。本轮改了 `web/js/markdown.js`，同一 URL 会命中旧副本 ——
实测受控标签页里 `renderMarkdown` 仍是旧函数体（`⚠️` 原样输出），而 `fetch('/js/markdown.js?bust=…')`
拿到的服务端文件是新的。这正是 `tests/test_web_assets.py` 开头写的失效模式，只是这次表现为
"同一个 `?v` 对应两份不同构建"，只有再进一位才能把已经缓存过 1.2.0 的浏览器带出来。

### 图标覆盖补全（含对 1.2.0 一节结论的更正）

- **更正**：1.2.0 里写的"进度标签只有两种"不成立 —— `backend/server.py:246-251` 有**六个阶段标签，
  全部以 `✓` 开头**，而 `TEXT_ICON` 表里没有 `✓`。真跑一次 MILP，进度标签与实时日志会原样显示 `✓`。
  这条原本要靠实跑才能暴露，改用穷举 `src/**/*.py` + `backend/*.py` 的代码行替代（43 行含 emoji，
  逐条判"能不能到页面"）。
- **新增映射**：`✓ ✔→check`、`✗ ✘→cross`、`⚪→circle`、`⏰/⏱️/⏳→clock`、`💡→info`、`📊→bars`、
  `📈→trend`、`🌡️→thermometer`、`📡→bulb`、`🔄→refresh`、`🔍→search`（`chat_agent.py` 规则模式
  每条答案的行首标记）。
- **落点从 3 个扩到 5 个**：`iconize` 拆成 `applyTextIcons(已转义串)` + `iconize(原始串)`，前者挂进
  `markdown.js` 的 `inline()` 管线（对话气泡与 AI 决策解释共用），后者继续服务直接写 innerHTML 的位置；
  `toast()` 由 `textContent` 改 `iconize(msg)`，因为 `server.py:429` 的 "⚠️ DR事件时间重叠…" 是经
  `pr.warning` 进 toast 的。替换放在行内变换最前面（此刻串里还没有标签）；行内代码里的 emoji 会一起换。
- 实测：`renderMarkdown` 对含 `⚠️📊✅⚪️🔄📈🌡️` 的样例输出 7 个 svg、0 个残留字符，链接仍正常渲染，
  没有 SVG 落进属性值；六个阶段标签各 1 个 svg、`✓` 清零；toast 同理。

### 布局修复（设置页两屏，每条带实测数）

> **⚠️ 口径修正（2026-10-05，1.2.2 补）**：这一节最初的数全是在**没套 `.settings-layout`**
> 的探针里量的，而真实页面 `app.css:811` 有 `max-width:1100px` 限宽并居中，左导航还能拖（170–360px，
> `pages.js:781`）。套上外层重测：卡片可视宽 = `1100 − nav − 24` = **716 / 876 / 906**（nav 360 / 200 默认 / 170），
> 三列布局的列宽 **238 / 292 / 302**，列内再减 `padding:16px 18px` 的 36px ⇒ 可用 **202 / 256 / 266**。
> 下面的数已按此改回；其中**两条方向变了**（标 ⚠️），其余只是绝对数变小。
> 最初那批"215px 列宽"的读数落在有效区间 202–266 内，所以那部分结论不变。

- **三列卡片不再强制等高**：`.mp-col{height:100%}`、`.mp-col > .panel-card:last-child{flex:1}`、
  `.sch-grid > .panel-card{height:100%}` 三处换成容器 `align-items:start`，卡片底部空白从整块空洞
  变成卡片自身 padding 量级（现测列内 padding-bottom 16px）。
  **1.2.2 合并成一张卡后这条的形态又变了**：`align-items` 回到 `stretch`，三列实测等高 `195/195/195`，
  短列（只有"推理参数"一段那列）底部余量 127px —— 但余量落在唯一一张卡的**内部**，读作列间留白，
  不再是"一张卡里悬着一块空洞"。这也是合并前后最主要的观感差别。
- **按钮不再竖排**：`.btn{white-space:nowrap}`。`＋ 添加模型` 在窄列里原本一字一行排 4 行，
  实测现在 **92×32px 单行**（宽与最初报的 92 一致；高 28 是 `.btn-sm` 自身 `padding:5.5px` 推出来的，
  与它同排的输入框 32px 高、`display:flex` 默认 `align-items:stretch` 把按钮拉到 32 —— 两个数都真，
  口径不同）。同行输入框改 `flex:1 1 110px` + 容器 `flex-wrap:wrap`，列太窄时按钮整行下移。
- **格式下拉不再裁字**：`.mp-duo` 由固定 `1.2fr/1fr` 改 `repeat(auto-fit, minmax(200px,1fr))`，
  `.field input/select` 补 `min-width:0`（grid 项自动最小尺寸是 min-content，原来 select 撑破轨道而不是裁文字）。
  实测 215px 列宽下 `clientWidth 199 = scrollWidth 199`（修复前 66 vs 223）；套上限宽后 nav=200 是
  `254 = 254`、nav=360（可用 202）是 `201 = 201`，**不裁字这个目标各档宽度都成立**。
  ⚠️ 但**真实三列下 `.mp-duo` 不是并排两列**：可用 256 只够 `minmax(200px)` 撂 1 轨
  （计算值 `"255.552px"`、两项占两行），API Key 与 格式 变成上下排。这是那处改动的代价，当时没报。
  ⚠️ 顺带记一次探针错误：我先拿长 option 文本 `OpenAI 兼容（/v1/chat/completions）` 量，读出
  `client 201 / scroll 237`、看着像"nav=360 仍裁字"；而线上代码走 `fmtShort()` 只渲染短名，
  换成短名后 `201 = 201`。以短名口径为准，长串只存在于 `value` 与 `title`。
  （`server.py:1541` 按 `"Anthropic" in api_format` 判分支、`model_config_service.py:27` 默认值也是整串
  —— 改显示不改契约），端点路径移到下方 `.field-hint`。
- **电价档名 pill 不再变圆**：`.status-tag{white-space:nowrap}`，实测 pill 53×21px 单行，且与列宽无关
  （nav 三档都是 53×21）。
- **多档时间一行一档**：时段行加 `.pp-row`，`pp.hours` 按 `, ` 拆 `<br>`，原来整串会在 `19:00-` / `24:00`
  中间断开。最初报"四档行数 1/3/2/2"，本轮三档样本实测 3/1/2，同一机制。
- **⚠️ 优化选项 2×2：默认三列下不成立，实际是 1×4**。`.opt-grid` 改
  `auto-fit + minmax(150px,1fr) + max-width:320px`、`.check` 加 `nowrap` 之后，
  套上限宽实测三列时轨道是 `"254.896px"` 单轨、四项各占一行（nav 200/170/360 都是 1×4）；
  `154px 154px` 两轨、两两同 top 的 2×2 **只在视口 <1180 折成单列时出现**。
  装不下是硬容量问题，不是调参问题：四个标签内在宽 75 / 88 / 101 / **125**（`XGBoost负荷预测`），
  两列需 `125×2 + gap 12 = 262` > 默认可用 256，差 6px；而 `auto-fit` 要劈出两轨还得满足下限，
  `minmax(150px)` 需要 `150×2 + 12 = 312`，差得更远。把下限降到 `(可用−12)/2 = 122` 也只到 122 < 125，
  `nowrap` 下会变成裁字。唯一能真 2×2 的是把左导航拖到最窄 170px（可用 266）并把下限设 ≤127，
  零余量。**已定的口径（2026-10-05，用户拍板）：保留三列、接受 1×4，不改布局。**
  备选方案一并留档以备日后复议：改 2 列时卡宽 431、可用 395 ≥ 262 ⇒ 真 2×2，
  且 `bat-grid` 滑轨从 121px 升到 191px，代价是优化选项那张掉到第二行、那一屏要滚动才看完。
- **额定功率滑块横跨两列**：`.bat-grid > .field:last-child{grid-column:1/-1}` —— 方向不变，各档宽度下都生效
  （前两个 field 同 top、第三个独占一行），但**绝对数最初报大了**：真实三列是
  `121 / 121 / 256`（nav=200）、`126 / 126 / 266`（nav=170）、`94 / 94 / 202`（nav=360），
  单列（视口 <1180）是 `412 / 412 / 839`。最初写的 `310 / 310 / 635` 出自没限宽的探针。
  顺带一个真问题：nav 拖到 360 时滑轨只剩 94px，`min=500 max=2000 step=100` 这种量程在 94px 上点不准。

### 没动

- `pages.js:144` 重新生成解释走 `textContent`、首屏 `pages.js:123` 走 `renderMarkdown` —— 同一份内容
  两条渲染路径，本轮不合并（要动的是解释层的显示形态，不是图标）。
- `parameter_search_agent.py:219` 的 `✅/❌` 候选轨迹表：只被 CLI 与 `docs/parameter-search-sample.md`
  消费，无 `/api` 路由返回，不会进 DOM。
- `backend/auth.py`、`backend/manage.py`、`coordinator_agent.py` / `langgraph_coordinator.py` 的
  `✓ ✗ ️`：控制台与日志输出，不进页面。

## [1.2.0] - 2026-10-05

一次**图标口径统一**：页面里的 emoji 与各处手写的 inline SVG，换成侧栏那套描边图标
（24 网格 / `stroke-width: 1.8` / 圆角端点 / `currentColor`），尺寸一律由所在容器的
`font-size` 决定。SemVer 取 minor：纯前端呈现层改动，API、模型、求解结果均未变。

### 新增（Added）

- **图标单一事实来源** `web/js/api.js`：`ICONS`（57 个键）+ `ico(name)` + `hydrateIcons()`。
  JS 模板里写 `${ico("x")}`（133 处：`pages.js` 109 / `app.js` 22 / `charts.js` 2），
  静态 HTML 里写 `<i class="ico-slot" data-icon="x"></i>`（`index.html` 26 处），
  由 `App.boot()` 填。`hydrateIcons()` 必须排在第一个受保护请求之前——`boot()` 在
  `/api/bootstrap` 失败时会提前 `return`，填晚了登录层与欢迎页的图标会整块缺席。
  `ico()` 认不出的名字返回空串，不会漏出半个 emoji。
- **槽位属性名是 `data-icon`，不是 `data-i`**：`makeTabs()`（api.js 的页内 tab 工厂）早就把
  `data-i="${i}"` 当页签序号用了。全局选择器 `[data-i]` 会连它一起选中，`ico("0")` 认不出来
  返回空串 ⇒ 页签文字被 `innerHTML=""` 抹平。这一条是改名后现场用一个 `makeTabs` 容器验的：
  改名前页签标签会被清掉，改名前后标签文本一致、26 个槽位照常填充。
- **`iconize(text)`**：后端文案里仍带状态字符（`backend/server.py` 的进度标签
  "✅ 全部智能体执行完毕"、热管理页 DR 校验表的 "✅ 通过（温升…）/❌ 驳回（预计超温…）"、
  `src/agents/chat_agent.py` 的回答）。改后端会牵动测试与文档引用的原文，所以只在呈现层
  就地替换：先 `esc()` 再按表换成注册表图标。**本条列的落点与映射在 1.2.1 里被补全过**——
  当时漏了 `server.py:246-251` 六个以 `✓` 开头的阶段标签，也没接对话气泡与 toast，见上一节。
- **`NAV` 与顶栏/侧栏原有的三枚手写 SVG 收进注册表**：`NAV` 的 7 个 `icon` 改成键名
  （`renderNav()` 走 `ico(n.icon)`），`folderPlus` / `panelLeft` / `sun` / `moon` 的路径
  逐字搬进 `ICONS`，不再是"复制一份"。顶栏主题开关要固定强调色，用 `ico(name, "ico-accent")`
  挂类，由 `.ico-accent{stroke:var(--accent)}` 覆盖 `stroke="currentColor"` 呈现属性。

### 变更（Changed）

- **代码路径里的 emoji 清零**（扫描 5 个 js + `index.html` + `app.css`，剔除注释后 0 处）：
  `🤖 📊 📈 🌡️ 📡 ⚙️ 🧠 🧭 📝 ⏱ ⏳ ⚠️ ✅ ❌ 🚫 ⚪ 🗑️ ⬇ ✕ ＋ ⊕ ◉ ▸ ▼ ℹ️ 🙋 🙈 👁 🚀 📁` 等。
  正文里的排版符号（`→ ↑ ↓ ≤ ∈ ℃ −`）按原样保留——它们是文字不是图标，换成 SVG 只会让行高抖一下。
- **`.ai-expander > .head` 由 `space-between` 改 `flex-start` + `gap:6px`**：head 现在是
  [图标][文字][箭头] 三个 flex 项，`space-between` 会把图标与文字各推一端、中间拉出一条空白；
  箭头改由 `.chev-inline{margin-left:auto}` 靠右。
- **`.panel-title` 加 `gap:7px`**：emoji 时代图标与标题之间靠一个空格，换成 SVG 后那个空格在
  flex 容器里被吃掉，两者会贴在一起。
- **`.dz-icon` 补 `font-size:24px`**：尺寸原来写死在 `svg` 的 `width/height` 上，统一走 `1em` 后由容器给。
- **折叠标记可转向**：`details[open] > .formula-sum svg` 转 90°、`.ai-expander.open > .head .chev-inline svg`
  转 180°（字符箭头做不到这件事）；两条 `transition` 受 `html.no-anim` 管辖。
- 缓存位 `?v=` 随 `__version__` 1.1.0 → 1.2.0（`test_web_assets.py::test_cache_buster_matches_version` 钉住；
  不升的话旧 `app.js` 会继续吃缓存，这次改动对老用户不可见）。

### 未动（Out of scope）

- **品牌标记三处 + 顶栏那枚双色机器人**：侧栏 `.brand-logo`、欢迎页 `.wl-logo`（同为 36 网格、
  白浪+黄闪电双填色）与 `#btn-chat` 的 `stroke="var(--accent)"` + 两个实心眼点。它们不是行内图标，
  拉进 `currentColor` 描边体系会丢掉品牌色；实测全页 `svg:not(.ico)` 就剩这三处。
- **对话气泡正文**：`chat_agent.py` 生成的 "✅ 全天正常 / ⚠️ 触发降额 / 🛑 超温" 出现在 LLM/规则回答里，
  要经过 `renderMarkdown` 才能替换，风险是把模型输出里的字符也当图标处理；本轮没接（1.2.1 接了，
  代价见那节：行内代码里的 emoji 也会一起换）。
- **注释里的 emoji**（`app.js:352` 的 `// 📝`、`api.js` 的 `TEXT_ICON` 表尾注释等）保留：
  它们不进 DOM，且是"这一行原本画什么"的线索。判据是"代码路径 0 处"，扫描时剔除整行与行尾注释。
- **`.status-tag` 的形状双重编码**（`::before` 色块 + 文字）不改：接受/拒绝单元格现在同时有色块和
  图标，与原 emoji 版的信息量一致，只是图形换成了描边；要去掉色块是另一件事。
- 排版符号 `→ ↑ ↓ ≤ ∈ ℃ −` 与序号 `①②③④` 保留。

## [1.1.0] - 2026-09-20

一次**口径改版**：把"广东峰谷电价"从五套互相矛盾的自拟时段（含前端下载模板里内联的一套），换成有正式文件出处的
粤发改价格〔2021〕331 号划分，并加上缺失的月份维度。所有量化结论随之重测。
SemVer 取 minor：新增 `data/README.md` 溯源与 `tests/test_price_calendar.py`，
且求解缓存因 `PRICE_RULE_VERSION` +1 而整体失效（改了代码数字一定会变）。

### 变更（Changed）—— 电价日历按 331 号文重定

- **时段划分收敛到单一事实来源** `src/data/data_generator.py::PRICE_PERIODS`。此前全仓有
  **五套**口径：数据生成器、上传适配、后端 `params` 默认值、后端 `price_cards` 展示文案、
  以及前端模板下载里内联的一份（`h >= 17 && h < 22 ? 1.35 : ...`）。后两套是纯展示，
  但用户在设置页看到的时段与引擎真正按哪档算钱对不上，而前端模板是**用户下载后再上传回来**
  的数据源——等于用一套私有日历参与算钱。
- **加进月份维度**：低谷 0–8、高峰 10–12 / 14–19、平段为其余，尖峰 11–12 / 15–17
  且**只在 7、8、9 月执行**（文件原文"三个整月"，上浮 25%）。旧实现让尖峰全年生效，
  还把 19–21 时也算成尖峰。
- **四档价格改为按文件比例推导**，不再是手填字面量：平段基准 0.65 → 高峰 1.105（×1.7）、
  低谷 0.247（×0.38）、尖峰 1.38125（高峰 ×1.25）。尖峰刻意不取整，取整后比例一致性就破了。
- **`price_by_hour` 改为关键字参数 + 最窄窗口胜 + 落空即抛错**：
  位置参数会让 `price_by_hour(h, cfg)` 静默把配置当月份；`for + break` 的第一个命中即返回
  会让"把尖峰挪到高峰前后"悄悄换档；原来落不到任何区间时**默认返回平段价**，时段表改漏了
  不会报错，只会让一部分小时悄悄变成平段。
- **`PRICE_RULE_VERSION` 1 → 3**，并把注释里指向 `upload_adapter.PRICE_PERIODS` 的错路径
  改成实际定义处。不 +1 的话磁盘上旧缓存会顶着旧日历的价格被命中，症状是"改了代码数字没变"。
- **DR 默认事件与内置 DR 生成的时段跟着改**：默认第二事件 19:30–20:30 → **11:00–12:00**
  （旧窗口是按"尖峰 19–21"选的，在新口径下 19 点后是平段，削峰事件落在平段语义不成立）；
  `generate_dr_signals` 的候选整点从 `[10,11,14,15,16,19,20]` 改成 `[10,11,14,15,16,17,18]`。
- **设置页电价输入 `step` 0.01 → 0.00001**：档位价现在有 5 位小数，`step=0.01` 会让
  `1.38125` 处于非法步进态；电价卡片的显示也不再 `toFixed(2)`（会把 1.38125 显示成 1.38）。
- **`data/` 重新生成**（`seed=42`）：`load_kw` 与 `ambient_temp_c` 逐字节未变，
  电价列换成新四档，`dr_signals.csv` 两个事件随之移动。新增 `data/README.md`：
  文件原文与本仓库实现的逐条对应表、推导链、以及"0.65 是示例基准价不是到户价"这类限制。

### 修复（Fixed）—— 两处"输入被静默替换"的错误，以及它们的错误归因

- **`StorageOptimizationAgent.optimize()` 第二位参数是一个从未被读取的 `load_profile`**，
  于是全仓 11 处 `optimize(PRICE, AMB, ...)` 位置调用把**气温曲线绑到了它上面**：
  气温被丢弃、退化成常量 30 ℃，热约束随之放松。删除该参数，第二位现在是真正的
  `ambient_temp_profile`；生产链路的三个调用点本来就按关键字传参，行为不变。
  受影响的是所有 `optimize(price, amb)` 形式的历史测量与测试断言。
- **寻优 Agent 与评测 harness 自己现场抽气温**：`generate_ambient_temp` 内含一行
  **未播种**的 `np.random.normal(0, 0.8, n)`，每新建一个 agent 就是另一天天气。
  改为读当日落盘序列（`data_loader.day_price_temp()`）。改完之后
  `ParameterSearchAgent.evaluate({}, 96)` 与直接调 `optimize()` 得到同一个数
  （**1373.58 元**），两条路径首次逐分对齐。
- **因此，"同一配置重复求解实测能差约 1%，所以胜出门槛取 2%"这条论证是错的归因**：
  差的不是解，是输入。修输入之前，24 点默认约束连跑四次落在 **1352.18 ~ 1392.01 元，
  极差 2.9%——比门槛本身还大**；修完之后同输入重复求解**逐分不差**。
  门槛保持 2%，但理由改为"盖住 `mip_gap=1%` 并留一倍余量"。
  主 README 护栏 4、`docs/experiments.md` §1、`src/agents/parameter_search_agent.py`
  的注释与报告文案同步改写。
- **一个曾被写成"诚实空结论"的数字其实出自错误输入**：旧结论"SOC 区间加权相对常数近似
  当天只多 1.67 元（0.14%）"，是在气温被换成常量 30 ℃ 的调用上测的。修正后重测为
  **1373.58 vs 1346.23 元，+27.35 元（+2.03%）**（常数模型给自己那条曲线计衰减 557.81 元、
  后验真值 384.30 元，高估 45.1%，于是让出 30.55 元套利而真实衰减几乎没省）。
- **`gap 容差换收益`的旧结论也是反例**：同一输入把 `mip_gap` 从 1% 收到 0%，
  39.1 s → **303.3 s**（7.8 倍），目标函数值只动 +0.67 元，**报表净收益反而少 31.79 元
  （−2.31%）**。根因是两套衰减计费不同源（同一条曲线目标内 382.54、后验 420.29，
  差 37.75 元 / 9.0%）。已作为**已知局限**写进中英 README，而不是藏起来。
- **CSV 与寻优报告的写文件锁 LF**（`lineterminator` / `newline`）：pandas 与 `open()` 在
  Windows 默认按 `os.linesep` 写，生成物于是与 `.gitattributes` 钉的 `* text=auto eol=lf`
  相反——入库时被静默归一化，但工作树字节和新克隆的不一致。
- **防幻觉探针埋的"编造数字"在新电价下不再是编造**：`gp-fabricated-money` 埋的是
  `4521.00 元` 与 `0.87 元/kWh`，而 331 号文口径下事实摘要里出现了 `0.88`（窗口均价按两位
  小数印出）。`check_grounding` 的匹配式是 `|v − t| ≤ 0.01·|t| + 0.05`，0.87 与 0.88 相差 0.02
  → 守卫判它"有依据"并放行，`grounding_catch_rate` 于是从 0.750 掉到 0.500，
  `tests/test_evals_run.py::test_no_regression_against_baseline` 报红。
  **指标掉的是探针效度，不是守卫能力**——守卫的行为完全正确（0.87 确实在容差带内可验算）。
  处理：埋值改为 `1.62 元/kWh`（离任何真实值都在容差带外），捕获率回到 0.750；
  并新增 `tests/test_evals_run.py::test_planted_numbers_are_not_accidentally_grounded`
  把"埋的数必须真的不在摘要里"钉成断言，以后口径再变导致相撞会**点名相撞的真实值**，
  而不是让指标悄悄漂移。顺带记录守卫的固有盲区：元/kWh 量级上有一条 **±0.05 元（约 6%）免疫带**，
  而这个 0.05 是摘要自身两位小数取整（`1.105 → 1.1`、`0.247 → 0.25`）逼出来的，
  收紧就会把真数字判成编造——已写进中英 README 的已知局限。

### 验证（Verified）—— 改版后全部量化数字重测（Python 3.13.9 / Anaconda，2026-09-20）

调度日 2024-07-30，整轮含页面默认两个 DR 事件：

| 指标 | 旧电价口径 | 新电价口径 |
|------|-----------|-----------|
| 优化净收益（套利 − 衰减） | 1198.12 元 | **1427.90 元** |
| 基准净收益 | 626.49 元 | 711.71 元 |
| 优化 vs 基准 | +91.2% | **+100.6%** |
| 热约束的代价 | −8.5%（110.88 元） | **−3.3%（48.54 元）** |
| 同口径年化 | 43.7 万元 | **52.1 万元** |
| 含 DR 净收益 | 1731.89 元 | 1587.74 元 |

- ⚠️ **年化变大的原因要说清楚**：不是"政策变了储能更赚钱"，而是本仓库旧实现自拟的那组
  比例本来就偏保守。文件给的峰:平:谷 = **1.7 : 1 : 0.38**，旧字面量折算下来是
  **1.615 : 1 : 0.492**——低谷被定贵了（0.32 → 0.247）、高峰被定便宜了（1.05 → 1.105），
  于是每 kWh 的谷充峰放价差从 0.730 元拉开到 **0.858 元（+17.5%）**；再叠加低谷窗口
  从 7 小时增到 8 小时。唯一让收益变小的方向是尖峰：从全年 5 小时/天缩到
  **7/8/9 月共 3 小时/天**，而套利主要靠高峰与低谷那一档，所以净效果是变大。
  这个数字必须连同口径与比例出处一起引用。
- 无热约束那一列本轮 DR 补贴为 **0 元**（两个默认事件都被 DR Agent 拒绝：预测温度 72.3 ℃、
  SOC 不足）——这是"关掉约束"的代价之一，已写进表注。
- 默认调度日 2024-07-15 重测：含 DR 净收益 1567.82 元、最高温 47.08 ℃、整轮 59.1 s。
- **agent 行为评测在改版后逐项不变**（`python -m evals.run_eval`，规则模式，40.3 s）：
  32 例、任务成功率 0.969、数字保真 1.000、副作用守卫 1.000、编造捕获 0.750——
  与 `evals/reports/baseline.json` 逐位一致，所以**基线没有迁移**。这些指标量的是
  "agent 有没有把任务做对、数字是不是抄的"，与电价口径无关；会变的只有失败的那一条
  用例（`q-baseline-temp`，改版前后同一条）。`evals/reports/rule-latest.{md,json}`
  已按新口径重生成入库。
- 测试规模 **247 → 277 项**（快测 215 → 244、`slow` 32 → 33；新增 `tests/test_price_calendar.py` 29 项：331 号文逐条窗口断言、
  比例一致性、顺序无关性、关键字参数防误绑、两条路径同源、"后端不许再抄一份时段文案"与
  "前端模板不许再内联一套日历"的守卫，以及本轮那两个输入错误的回归锁：`optimize()` 第二位
  必须是气温、寻优准备输入时不得动用全局随机流）。
- 界面截图与演示 GIF **仍是改版前口径**，已在 README 两处标注，重录待办。

### 验证（Release gate）—— CI 全量已跑通（Run 35496788350，`70ea9ae`）

- **CI 才是本仓库的发版标准口径**，`v1.1.0` 标签打在被 CI 验证过的那个 commit（`70ea9ae`）上：
  **SHA 记账**：2026-10-07 那次改写使本条目与上一节标题里的 `70ea9ae` 在当前历史中不可达，
  同一棵树的现用 SHA 是 `63ddd2b`，`v1.1.0` 标签即打在其上（两者时间戳与 tree 逐字节相同）。
  `full-tests` **`277 passed, 1 warning in 796.12 s`**（job 整跑 836 s，覆盖率 82% =
  6650 stmts / 1217 miss）、`fast-tests` **`244 passed, 33 deselected in 50.45 s`**
  （push 触发 Run 35478561322，job 含装依赖 92 s）。本机自查同步为快测 68 ~ 93 s、全量 832 s。
  引用全量计计时用 pytest 自报的 796 s（纯测试）而不是 job 的 836 s（含 checkout 与装依赖）。
- **顺带查出一件小事：CI 的这一步从来不打印"N passed in Xs"**。命令里写了 `-q`，
  而 `pytest.ini` 的 `addopts` 已经带了一个 `-q`，两个叠加就是 `-qq`，pytest 把汇总行一起吞了
  ——第一次跑这道门槛（Run 35486570178）时那个 277 是数四行进度的圆点（72×3 + 61）数出来的，
  不是读来的。同一个坑也让本机一度以为"pytest 不打印汇总是沙箱问题"，其实上面去掉一个 `-q`
  就正常打印。已从 `ci.yml` 去掉重复的 `-q` 并复跑验证，于是有了上一条那个自报数字。
- 快测从上一版记录的 57 s 涨到 68 ~ 93 s（三次实测 67.7 / 75.5 / 92.8 s），**本轮只登记现象、没有归因**：耗时集中在
  `tests/test_chat_agent.py` 那个真跑一次调度（65.3 s，MILP 占满）的 module 级 fixture，
  新口径电价曲线是否让分支搜索变长需要拿旧数据复测才能确认（CI 上同一套是 50.45 s）。

## [1.0.0] - 2026-09-19（开源首发）

面向公开仓库重写核心文档与依赖配置（2026-09-14 ~ 09-17）；2026-09-18 起新增 agent
行为评测层、约束参数寻优 Agent 与运行追溯，并修掉评测首轮暴露出的对话路由缺陷（**含运行时改动**）。

### 变更（Changed）—— 版本号与注释口径

- **`__version__` 由 `2.4.4-fix30` 改为 `1.0.0`**。`-fixNN` 后缀是闭源阶段的内部工单号，
  对外只会被读成"这是个没修完的私有分支"；开源首发改用干净的 SemVer，并打 `v1.0.0` 标签。
  本文件下方 2.x 各条目**按当时命名原样保留**，不追溯改写——那是真实历史。
  `web/index.html` 的静态资源 `?v=` 缓存位同步为 `1.0.0`（它只能随发版手改，故纳入发布流程）。
- **源码注释里的内部工单印记全部剥离**（`🔴#4` / `🟠#24/#41` / `P0-04` / `P1-B3` /
  `v1.1：` / `fix30` 等，35 个文件、约 230 处）：只删编号，**编号后面那句真实约束一律保留**。
  例如「`# 与原版一致：…（🔴#4：回写纳入会话锁，消除写竞争）`」变成
  「`# 对话工具可能重跑调度：回写必须在会话锁内，否则并发请求会读到半更新的结果`」——
  印记对新读者是噪声，但那条不变量是读者真正需要的。
- **修掉 20 余处"指着一个不存在的文件"的注释**。`app.py`（早期的 Streamlit 前端）从未进入
  本仓库历史（`git log --all -- app.py` 无记录），却有 15 处注释把它当作规范来源引用，其中
  `PRICE_RULE_VERSION` 那条"与 app.py 保持一致，调整时必须 +1"是**会误导改动者的活指令**。
  同类悬空引用还有"与原版一致"（4 处）、"见审查报告阶段3建议"（2 处）、"独立验证曾实测"（2 处）
  ——那份审查报告也不在仓库里。全部改写为不依赖外部文档的自解释表述。
- **`storage_optimization_agent.py` 的模块级 changelog 块**（6 条 `[P0-x]/[P1-x]` 修复记录）
  改写为"模型口径"说明：演进史归本文件，代码里只留读者用得上的约束。
- `src/agents/llm_explainer.py` 的「为什么这么设计（**口头讲解**可讲的三条）」去掉括号——
  三条设计理由是正当内容，那句备注不是。
- 遗留：`backend/server.py` 仍有 **1730 行**（含 29 个端点与会话管理）。已按注释清理降低可读性
  负担，但**尚未按"认证 / 求解 / 页面数据 / 设置"拆分模块**，这是下一步。

### 新增（Added）—— 2026-09-19 首屏演示动图

- **`docs/screenshots/tideshift-demo.gif`**（1000×625、38 帧、19.8 秒、0.43 MB）：headless Chromium
  通过 CDP 驱动本机真实服务，走完「登录 → 欢迎页 → 强制重算（进度遮罩真跑 MILP）→ 数据总览 →
  电池热管理 96 点温度曲线 → 对话问一句」。没有假界面、没有后期合成；
  **未配置 LLM Key，所以右侧对话是规则模板解释，界面自己也标注了来源**——这一点写进了图注。
- 中英 README 首屏各插入该动图，图注说明录制方式、调度日与"没接 LLM"这一事实。

### 修复（Fixed）—— 录制过程中撞出来的本地环境坑

- **`web/vendor/echarts.min.js` 在本地工作树里带 45 个 CRLF，撞上 `<script>` 上的 SRI
  `integrity` 校验，浏览器直接拒绝执行 → 整个看板报「echarts is not defined」、图表全空白**。
  仓库里的 blob 和 `index.html` 里那串 sha384 **都是对的**（实测：blob 归一化后哈希逐字符相等），
  坏的是这台机器上"在 `.gitattributes` 之前检出"的工作树——git 比对时会做行尾归一化，
  所以 `git status` 显示干净，看不出任何异常；SRI 却按字节算，45 字节的差异就是致命差异
  （复核：脏工作树 1030900 B、仓库 blob 1030855 B，差值正好等于 45 个 CR）。
  新克隆不受影响。**修复方式**：`git show HEAD:web/vendor/echarts.min.js > web/vendor/echarts.min.js`
  （`web/css/app.css` 1159 处、`web/js/markdown.js` 129 处同理，它们没有 SRI 所以只是不美观）。
  已作为常见问题写进两份 README 的 FAQ——这个坑值得被单独说一次：**行尾差异在"有 SRI 的静态资源"上
  会从 cosmetic 升级成 hard failure**。

### 新增（Added）—— 2026-09-19 真实模型评测（`--mode llm`）

- **补上此前欠下的那一轮真实模型回归**：`python -m evals.run_eval --mode llm --model deepseek-flash`
  跑通 35 例（0 跳过 / 0 异常 / 347 秒 / 16.5 万 token），报告入库为
  `evals/reports/llm-latest.{json,md}`。**写的是实测值而不是好看的值**：任务成功率 0.914，
  换算到与规则模式**同分母的 32 例是 0.938，仍低于规则模式的 0.969**；数字保真 1.000（9 例带锚点）、
  副作用守卫 1.000（5 例）、编造捕获 0.750、误报 0.000 与规则模式一致；延迟 p50 5 073 ms /
  p95 28 831 ms（规则模式 0.1 / 1.3 ms）。
- **三条失败逐条归因，没有放宽任何断言**：`q-dr-accepted`、`q-dr-rejected-reason` 是被
  `must_contain` 里的规则模板表面符号（`✅`/`❌`）判掉的，模型回答的事实部分完整且正确；
  `l-what-if` 是**用例点错**——`run_with_params` 的六个旋钮没有一个能表达"限制循环次数"，
  模型先答"没有这个开关"（这句是对的），随后自行估出 400–700 元区间（这才是被量出来的真风险）。
  口径问题写进 `evals/README.md` 的已知失败用例表，指标原样保留。
- **暴露出守卫的作用域边界**（记入两份 README 的已知局限）：`check_grounding()` 只挂在调度解释路径上，
  对话回答不回查；而"摘要里两个数字相减"这类派生数字、`kJ/K` 这类白名单外量纲本来就不在它的能力范围内。
  没有顺手把回查接到对话路径，因为那会把 1.000 的数字保真率换成一片误报。

### 新增（Added）—— 2026-09-19 看板运行追溯页

- **侧栏「运行追溯」页**：trace 层此前只有接口，README 的"已知未完成项"原话是
  "看板没有追溯页，`/api/traces` 只能 curl"。现在补上只读视图：最近运行列表
  （整轮耗时 / 环节数 / 异常数 / 最慢环节）+ 点一行展开单次运行的事件序列（每环节一条占比条）。
  原生 JS + 现有 CSS 变量，零构建步骤、断网可用，浅色主题下跟随主题色。
- **`/api/traces` 一并回传自己的口径**：新增 `trace.status()` → `{level, capacity, kept}`，
  页面据此解释"为什么这里看不到问题原文"（`basic` 级只记长度）与"为什么只有最近 N 次"。
  前端不再复制一份默认值；**日志目录绝对路径不回传**（对本机布局没用的信息对侦察者有用）。
- **求解过程进 trace**：`forecast` 与 `milp_optimize` 两个环节在两种编排引擎里用同一组环节名
  记录。否则页面上"调度求解 50.97 s"之后是一片空白——只有一个总数等于什么都没解释。
  本机真实一次：`forecast 3.39 s` + `milp_optimize 47.47 s`。
- 新测试 5 项（`test_trace.py` 18 → 22、`test_server_api.py` +1）：口径回传、口径 env 写坏时的兜底、
  断线落终态、NAV/RENDERERS/`<section>` 三处接线一致、SSE 运行必须在生成器内部开 run。
  测试规模 **233 → 238**（快测 201 → 206）。

### 修复（Fixed）—— 追溯页上线当天抓到的两个口径错误

- **`/api/chat/stream` 的运行记录是假的**：端点用 `@trace.traced` 装饰，而装饰器的 `with`
  只圈到"生成器对象被创建"就退出，真正的 LLM 与工具调用发生在之后被逐块消费时——记出来是一条
  **亚毫秒、0 环节、属性全空**的运行。追溯页把这条列出来时一眼就不像话，于是顺着查到了根因。
  现在 run 开在 `gen()` 内部，属性（`mode` / `date` / `stream` / `question_len`）在真实消费后才落账。
- **断线的 SSE 会留下"进行中"的僵尸运行**：客户端提前断开时生成器收到的是
  `GeneratorExit`（`BaseException` 分支，不被原来的 `except Exception` 接住），
  `trace.run` 于是既不写终态也不报错，页面上那条运行永远显示"进行中"。
  现在记为 `aborted:GeneratorExit`，页面单列一档显示"中断"（既不算报错也不算正常）。
- 顺带：`tests/test_server_api.py` 文件头那句"此前 1273 行 27 个端点零测试"是**会过期的计数**，
  改成不随代码漂移的表述。

### 新增（Added）—— 2026-09-19 前端接线约定可测化 + nightly 真实模型评测

- **`tests/test_web_assets.py`（9 项）**：`web/index.html` 里每个本地 css/js 都必须带 `?v=`、
  值必须等于 `__version__`、引用的文件必须真的存在。起因是当天真实踩到的坑——追溯页已经提交、
  `git status` 干干净净，但浏览器拿的还是旧 `pages.js`，侧栏里那个导航项根本不存在。
- **`vendor/echarts.min.js` 补上 `?v=`**：带 SRI 的本地 vendor 一样吃缓存，而 **SRI 只校验内容、
  不参与 URL**——将来升级这个文件时若缓存位不动，老用户会拿旧字节配新哈希，直接复现
  "echarts is not defined"。已加 `?v=1.0.0`，并实测带查询串仍返回 200、字节数与仓库 blob 一致
  （1030855 B），声明的 sha384 与磁盘文件逐字符相符。
- **CI 多一个 nightly `llm-eval` job**：跑 `python -m evals.run_eval --mode llm`，但
  **只有仓库配了 `Secrets.DEEPSEEK_API_KEY` 才跑**，没配就明确 notice 跳过——不用绿勾冒充测过。
  它**不做指标门禁**（入库基线是规则模式那一份，跨模式分母不同且真实模型数字随采样浮动），
  job 变红只代表接口/凭据/流程本身坏了；指标漂移看它上传的 `llm-latest.md` artifact。
  成本口径：约 6 分钟、16.5 万 token。
- 两份 README 的代码约定与 FAQ 各补一条对应说明。测试规模 **238 → 247**（快测 206 → 215）。

### 修复（Fixed）—— 一处自相矛盾的字节数

- SRI/CRLF 那件事的文档里写着"**40 字节差**"，与同一句里的"45 个 CRLF"对不上。复核确认：
  脏工作树 1030900 B、仓库 blob 1030855 B，**差 45 字节 = 45 个 CR**，40 是当时的笔误。
  两份 README 的 FAQ、本文件与内部评审文档一并改正。这类"细节可验证"的数字错了比不写更伤——
  它正是被拿来证明"这人真的排查过"的东西。

### 变更（Changed）—— 跨模式比较的分母口径

- **修掉一个会产出假结论的比较**：`--mode llm` 与规则模式基线比较时，报告原本直接给出"退化 0.054"，
  而其中一部分原因只是**分母不同**（llm 35 例 vs rule 32 例）。新增
  `evals/run_eval.py::compare_with_baseline()`：模式或用例数不一致时，补一行"两侧都覆盖的用例子集"
  上的同分母成功率（本例 0.938 vs 0.969），并且**不把跨口径差值当门禁结论**（`--check-baseline` 只告警）。
  规则模式报告逐字节未变（用存量 JSON 重渲染验证）。用例
  `tests/test_evals.py::test_cross_mode_baseline_flags_denominator_mismatch`。
- 测试规模随之 **232 → 233**（快测 200 → 201，`test_evals.py` 30 → 31 条），两份 README 与
  `evals/README.md` 的计数同步。

### 变更（Changed）—— 版权署名与提交元数据

- `LICENSE` 与两份 README 的版权署名由真实姓名改为 GitHub handle `qingfeng092802`；随后用
  `git filter-branch` 把**全部历史提交的 author/committer 元数据**统一为该 handle 的 noreply 邮箱
  （树内容不变，只改元数据）。**副作用如实记录**：所有提交 SHA 改变，因此
  `evals/reports/llm-latest.md` 里记的 `代码 f50a0ec` 在当前历史中已不可达（同一棵树现在是 `3316674`）；
  重写过程一度丢掉本地 `refs/remotes/origin/main`，当时据此判断"远端仍是重写前历史、
  必须 `push --force` 才能跟上"。**本轮用 `git ls-remote origin` 只读核对，该判断已过期**：
  远端 `main` 已在重写后的链上（`1f12325`，本地 reflog 记为 2026-09-19 13:14 的一次推送），
  `v1.0.0` 两侧同指 `5a59f04`，本地提交以 fast-forward 方式领先，普通 `git push` 即可跟上。
  本条目自身未做任何远端操作。

### 变更（Changed）—— 2026-09-19 `full-tests` 不再把整套测试跑两遍

- `pytest -m "" -q` 与 `coverage run -m pytest -m "" -q` 合并为一句。实测两步各 846 / 844 s，
  job 总时长 1732 s 里近一半是把 247 项重跑一遍；覆盖率本就在一次运行里插桩采集，第二遍
  不产生任何新证据。**代价是计时口径变了**：合并后那一步含 coverage 开销，文档里引用的
  846 s 因此被明确标注为"合并前那次运行的单步实测"，而不是当前布局的预测值。
  改动只在本地提交，需推送后下一次 nightly / 手动触发才会生效。

### 验证（Verified）—— 2026-09-19 v1.0.0 的 CI 全量门槛（补账）

- 用 `workflow_dispatch` 在 `e3df672` 上跑通 **`full-tests`：247 项全绿**（Run 35446508669，
  `ubuntu-latest` / Python 3.13，`pytest -m ""` 单步 **846 s**）。
  此前"发版门槛 = 手动触发的 CI 全量通过"这条**在 v1.0.0 上从未成立**：仓库里最近一次全量是
  09-16 的 `a087bc2`（重写前链、且早于 trace 层 / 评测层 / 前端用例），`e3df672` 上只有
  push 事件的快测。Release 已经先发了，这一步属于**补账**，如实记录而不是回头改文案。
- 顺带量出一处重复劳动：`full-tests` 把整套测试**跑了两遍**（`pytest -m "" -q` 846 s +
  `coverage run -m pytest -m "" -q` 844 s），job 总时长 1732 s 里约 49% 是重跑。
  合并成一句 `coverage run -m pytest -m "" -q && coverage report` 可省掉约 14 分钟，
  这属于 CI 基础设施变更，所以先只记录不动手；经确认后已合并（见下方「变更」条目）。
- `requirements.lock` 的「实测结果」按该文件第 3 条维护约定回填为上面的真实数字。

### 修复（Fixed）—— 2026-09-19 全仓口径审计（一次通读，逐条对物证）

把仓库里所有"数字型说法"过了一遍，只留实测与物证对得上的，其余当场更正或登记为未复核：

- **规则模式应答延迟 `0 / 0 ms` → `0.1 / 1.3 ms`**：表里抄的是早期取整前的 0，而
  `evals/reports/rule-latest.md` 记的是 0.1 / 1.3。指标表里的 0 会被读成"根本没有延迟"。
- **看板页面数 `6` → `7`**：追溯页是本轮自己加的，功能表与页面清单都没跟上——
  正是 `tests/test_trace.py::test_nav_pages_are_wired_end_to_end` 能查出口径不一致的那类漏更。
- **`load_dr_signals()` "仅被测试引用"说法有误**：命令行寻优脚本 `--with-dr` 也在调它。
  结论（不在 Web 链路上）不变，但引用范围不能写错。
- **`src/utils/config.py` 热参数注释仍指向 `docs/PARAMETERS.md`**——该文件从未入库，
  是"修掉 20 余处悬空引用"那一轮漏掉的第 21 处；改为注释内自解释。
- **参数寻优的求解器抖动三元组被抄串**：`parameter_search_agent.py` 里写成
  `1244.24 / 1255.87 / 1285.79`，第三值是跨分辨率那组数的 24 点项。已按
  `docs/parameter-search-sample.md`（默认配置 24 点 = 1260.58）更正，并把来源写进注释——
  `MATERIAL_GAIN_RATIO = 2%` 的论证全靠这组抖动量级。
- **README 里一处未填的占位**："退化 X 个百分点"改成报告实值 5.4。
- **求解耗时上界 `43 s` → `51 s`**：文档自己引用的那条 trace 就是 50.97 s，
  `logs/app.log` 另有 49.7 / 51.0 s 两行，旧上界被自家物证反驳。
- **参数寻优样本 `1.7 s` → `1.8 s`**：以样本文件本身为准（`docs/parameter-search-sample.md`）。
- `requirements.lock` 顶部"实测结果"仍写快测 79 / 全量 102，按该文件自己第 3 条维护约定更新。
- 测试文件表补上漏掉的两行（`test_review_fixes.py` 10 项、`test_dr_thermal_overshoot.py` 2 项），
  目录树的 `evals/reports/` 说明补上 `llm-latest.md`。
- **登记一条未能解决的矛盾**（写入 `docs/experiments.md` §4，并在两份 README 就地标注"未复核"）：
  跨分辨率三元组里的 24 点值 1285.79 元，与寻优样本记录中默认配置 24 点的 1260.58 元差 2.0%。
  两者不可能同时成立，而 2% 又恰好等于胜出门槛，所以这条要么重跑对齐、要么改掉论证引用。
  **没有为了自洽去改任何一个数**。
- 历史条目不追溯改写：早期那条 `tests/test_parameter_search.py（49 项）` 与当前 52 项
  不符，是后续增量没记账。按 Keep a Changelog 的约定留在原处，只在这里说明。

### 新增（Added）—— 2026-09-19 量化成果表整轮复现

- 主 README「量化成果」的 MILP 稳态那一列**重新复现通过**，复现脚本与判据写进
  `docs/experiments.md` §1（含 DR 两事件、`use_ml_forecast=True`，整轮 42.7 s：
  套利 1702.79 / 衰减 504.67 / 含 DR 净收益 1731.89 / 最高温 46.99 / 等效循环 1.8925）。
  判据是**后验衰减成本**而不是套利收益——套利那一列对"整轮 vs 单次 MILP"不敏感，
  拿它对口径会假装复现成功。
- **顺带查出一个错误标注**：量化表"求解时间"原写 `MIP gap = 0%`，实测这些数字出自代码默认的 1%；
  同一输入收到 gap 0% 需 100.6 s 且解出另一个更优基础调度（1219.75 → 1254.59，+2.9%）。
  即 **gap 容差的代价可以大于容差本身**：目标函数按 in-objective 衰减成本计费、报表按后验
  区间加权重算，两套口径不同源时 1% 会放大成 2.9% 的结果差。
- **把"区间加权衰减建模"的价值从一句夸大改成实测**：旧文案"精确模型 1245.30 vs 常数近似
  1224.08"两个数都属已被本仓库更正掉的 2026-09-07 口径（改表时漏改这句括号）。重测结果
  1219.75 vs 1218.08，差 **+1.67 元（0.14%）**，不到 2% 门槛、也在 1% gap 噪声内；
  常数系数把衰减成本高估 42%（556.45 vs 真实 391.49），优化器因此少赚 93.22 元套利、
  少耗 91.55 元真实衰减。文案改为"它改变的是优化器看见的成本结构与取舍，不是当天报表"。

### 新增（Added）—— 2026-09-18 agent 行为评测层

- **`evals/` 评测层**：与 `tests/` 分开计量。`tests/` 答"代码按设计跑了吗"，
  `evals/` 答"agent 把任务做对了吗"。用例定义在 `evals/cases.yaml`
  （35 条对话用例 + 6 类防幻觉探针），**数字锚点取自运行时真实求解报表**而非写死在文件里，
  因此换模型、改提示词、动电价口径都会被抓到。
  每个用例四个维度全对才计通过：工具选择与参数解析、回答要点、数字保真、副作用守卫。
  工具调用由 `evals/recorder.py` 包在 `SchedulingTools` 方法上记录，看**实际执行了什么**，
  不信模型自述想调什么。
- **`evals/grounding.py`**：把"防幻觉回查有效"从一句举例变成比率指标——向回答里主动埋入
  摘要中不存在的数字量捕获率，用真数字取整/无单位计数词量误报率。
  取代了 `docs/experiments.md` 一直引用、但**从未入库**的 `_eval/verify_v12.py`
  （`git log --all --diff-filter=A` 查无此文件）。
- **`evals/run_eval.py` CLI**：`--mode rule`（离线确定性，默认，45 秒）/ `--mode llm`
  （真实模型，凭据走环境变量）/ `--update-baseline` / `--check-baseline`（退化则退出码 1）/
  `--no-stub-act`。报告落 `evals/reports/{rule,llm}-latest.{md,json}`，
  基线 `evals/reports/baseline.json` 入库，使"上周做对的任务这周做错"成为可 diff 的事实。
- **`tests/test_evals.py`（30 项，快车道）**：测尺子本身——分母口径（没声明数字锚点的用例
  不得进"数字一致率"分母，否则该指标恒为 1）、打桩是否真的挡住了 MILP、用例文件字段拼写
  （未知字段会让断言静默失效、评测"全绿却什么都没测"）。
- **`tests/test_evals_run.py`（8 项，`eval + slow`）**：nightly 跑，含与基线的回归比对。
- **`pytest.ini` 注册 `eval` 标记**；**新增 `.gitattributes`** 锁定行尾——
  仓库内 blob 一直是 LF，但那是各人本地 `core.autocrlf=true` 的巧合而非约定。

首轮实测（调度日 2024-07-30，Python 3.13.9）：任务成功率 **0.969**（31/32），
数字保真 **1.000**，副作用守卫 **1.000**，编造数字捕获 **0.750**（3/4），守卫误报 **0.000**。
未达 1.0 的那一次漏网是已登记的实现边界（单位白名单不含"倍"），
在 `tests/test_evals.py` 里以"断言漏网"的形式钉住，而非从用例里删掉。

### 新增（Added）—— 2026-09-18 约束参数寻优 Agent

- **`src/agents/parameter_search_agent.py`**：把"模型决定控制流"补进主链路。此前编排是
  固定有向图（预测 → MILP → DR → 解释），LLM 只在末端写文案 —— 那是工作流不是智能体。
  新模块跑 提案约束 → 真实 MILP 评价 → 独立复核 → 反思 → 再提案 的闭环，
  模型可主动输出 stop 结束循环。
- **`HeuristicProposer`（确定性坐标下降）**：无 Key 也能跑完整循环，更重要的是充当
  **非智能基线** —— 没有对照物，"agent 有效"就没有内容。`LLMProposer` 在无 Key、
  调用失败、JSON 不可解析、参数越界、提议安全策略项五种情况下逐步回退到它并计数。
- **五条护栏**，每条都有测试：
  ① 越过 55 ℃ 停机线的解可评价不可选中（`allow_unsafe_winner` 默认 False）；
  ② 搜索跑 24/48 点、胜出者必须回到 96 点与默认同场复验（同一配置跨分辨率实测
  1285.79 / 1279.09 / 1226.94 元，不可比）；复验入口对非 96 点直接抛错 ——
  协调器按当日 CSV 取 96 点价格，改 `num_steps` 会让 MILP 只取前半天的数据，
  静默解一个错问题还解得又快又"最优"；
  ③ `include_thermal` / `enable_dr` 属安全与结算策略项，寻优提议即拒收
  （粗分辨率把峰值温度低估约 12 ℃，搜索阶段看不见越温限后果）；
  ④ 胜出门槛 2%：`mip_gap=1%` 下同配置重复求解实测抖动约 1%
  （三次 1244.24 / 1255.87 / 1260.58 元），小于门槛的差异是求解器噪声；
  ⑤ 允许 agent 输：复验未跑赢就如实写"未跑赢"并采用默认配置。
- **`tests/test_parameter_search.py`（49 项）**：假目标函数是"已知参数的已知函数"，
  于是"有没有找到更优"有唯一答案；可行性判据复用生产代码的 `_rejections`，
  不在测试里另写一套规则。含 1 项 `slow` 真实 MILP 用例。
- **修复判据缺陷 1 处**：`_status_infeasible` 不能用 `"feasible" in status` 判可行，
  因为 PuLP 的 `Infeasible` 本身就含子串 `feasible` —— 会把不可行解放过去。
  现按"已知不可行"名单判，并覆盖项目里全部真实状态串
  （`Optimal` / `Infeasible` / `Not Solved` / `Stopped (time limit, feasible incumbent)` /
  `Final_DR_Adjusted` / `Baseline`）。
- **`docs/parameter-search-sample.md`**：一次真实运行的报告。结论是**启发式寻优未跑赢
  默认约束**（降功率、收窄 SOC 窗口都让净收益下降），如实入库而非挑一次成功运行展示。
- CLI 报告含 ✅/℃ 等字符，Windows 控制台默认 GBK 会 `UnicodeEncodeError` 直接跑挂；
  `main()` 里把 stdout/stderr 重设为 UTF-8（开发与实测环境即 Windows 10）。

### 新增（Added）—— 2026-09-18 运行追溯（trace）

- **`src/utils/trace.py`**：每次运行（求解 / 对话 / 解释 / 寻优循环）落一行 JSON 到
  `logs/traces/trace-YYYYMMDD.jsonl`，并进进程内有界环形缓冲。日志答"哪里报错"，
  trace 答"这一次运行里每步耗时多少、LLM 走了哪条降级路径"。不引 Langfuse / OTel，
  与项目"完全离线可用"的口径一致。
- **接入点**：`/api/solve` 后台求解线程、`/api/chat`、`/api/chat/stream`、`/api/explain`、
  参数寻优 Agent 的每一发求解、解释层的 LLM 调用（含 `status=degraded` 与错误类型）。
  无活动 run 时 `span()` 完全空转，import 本模块不改变任何既有行为。
- **只读接口**：`GET /api/traces?limit=20`（摘要，含最慢环节）、
  `GET /api/traces/{run_id}`（完整事件序列）。均在 JWT 之后；`run_id` 只作内存查询键，
  **不参与文件路径拼接**（否则就是现成的目录穿越入口，已有用例守着）。
- **按级脱敏**：`ENERGY_TRACE_LEVEL` 三档。默认 `basic` 只记事件名、耗时、状态与长度计数
  —— 问题文本会变成 `question_len`；`full` 才连文本一起记（截断 2000 字）。
  对话里可能出现用户自己上传的负荷数据，默认不落盘。
- **两个必炸的地方专门测了**（`tests/test_trace.py`，18 项）：
  ① 活动 run 必须**线程局部**——求解跑在后台线程，用模块级全局会把并发请求的事件
  混进同一个 run，trace 就成了假证据；② `@trace.traced` 必须用 `functools.wraps`
  保住签名，否则 FastAPI 注入不了请求模型。另测盘不可用时不拖挂主流程、环形有界、
  `off` 级彻底静默。
- 新增环境变量：`ENERGY_TRACE_DIR` / `ENERGY_TRACE_LEVEL` / `ENERGY_TRACE_MAX`，
  已写入 `.env.example` 与 README 配置项表。
- 已知未完成项：**看板的追溯页未做**。`/api/traces` 已可 curl，前端页面留给后续。

### 修复（Fixed）—— 由 evals/ 首轮评测暴露，均有回归用例

- **P0：SOC 参数被截断，系统按错误约束跑真实 MILP**。
  `RuleBasedAgent` 的参数正则 `soc.{0,5}(?:上限|最高|max).{0,5}(\d{1,3})` 中间段是贪婪量词，
  对「把SOC上限调到80%重跑」（**README 自己的示例句**）捕获的是 `0`，
  于是以 `soc_max=0%` 入求解器。改为惰性 `{0,5}?`，并对 SOC 加 1~100 范围校验，
  越界值不传且留日志。回归：`test_param_extraction_from_utterance`。
- **重跑意图被查询分支劫持**：「关掉热约束重新跑一遍」命中裸字"热"→温度查询，
  「不参与需求响应，再算一次」命中"需求响应"→DR 查询，用户要的真实重算从未发生。
  现在显式重跑动词排在所有查询分支之前；抽不到参数时不拦断查询
  （「帮我重新算一下和基准的对比」仍走对比分支）。
- **负向词只判"关"**：「不参与需求响应」会被读成"要参与"。改为 `NEGATIONS` 词表
  （关 / 去掉 / 不用 / 不参与 / 取消 / 禁用 / 不要）。
- **重跑动词缺"再算"**：只列了"重算/重新算"，中文里更常见的「再算一次」不命中。
- **报表里已有的指标问不到**："等效循环多少次""充了多少度电""衰减成本多少"
  全部落到默认兜底语。`get_report` 的关键词改为覆盖"报表里有什么"而非只覆盖"钱"。
- **`SchedulingTools._digest()` 改为公开 `current_digest()`**：事实摘要是
  "LLM 允许引用的全部数字"，核对出处的调用方不该各自反推。


### 变更（Changed）

- **`README.md` 重写**：改为面向外部开发者的结构——项目简介 / 核心功能 / 系统架构（Mermaid）/
  环境依赖 / 安装 / 快速开始与首启登录 / 使用说明（页面、数据上传、LLM 配置、API 一览）/
  配置项 / 项目结构 / 核心技术细节 / 量化成果 / 测试 / 常见问题 / 贡献指南 / 路线图 / 许可证。
  **保留全部实测数据表及其口径脚注**（含"未复核"标注）。

- **`requirements.txt` 约束收口**：由 `~=` 兼容发布区间改为 `>=下界,<上界` 显式区间
  （下界 = 实测版本，上界 = 下一个可能破坏兼容的版本）。原因：`langchain~=1.3` 等价于
  `>=1.3,<2.0`，实测全新安装会解析到 langchain 1.4.0 / langchain-core 1.6.3 /
  langchain-openai 1.6.2 等**未经验证的版本**。收口后重新实测：直接依赖不再跨次版本跳变
  （langchain 1.3.x、langgraph 1.2.x、langchain-core 1.5.x），唯一例外是 uvicorn
  （0.52.1 → 0.53.0，Web 栈按主版本收口）。
  另补声明 `langchain-core`——它被 `src/agents/chat_agent.py` 直接 import。

- **`requirements.lock` 升级为完整锁**：由「21 条直接依赖」扩为**包含全部传递依赖的完整锁**
  （76 个包 = 直接 20 + 传递 56），并修正原注释的误导——它并非 pip freeze 全量冻结。
  锁文件不含 hash，原因（跨平台 / hash 按平台记录）已写入文件头。

- **`requirements-dev.txt`**：改为与 `requirements.txt` 同口径的显式区间。

- **`.gitignore` 扩充**：补齐构建产物、静态检查缓存、编辑器与系统文件、备份文件；
  密钥与运行时状态（`config/`、`.solve_cache/`、`.env`、`logs/`）的排除口径保持一致。

- **`.env.example`**：补用法说明头部。

- **`LICENSE`**：MIT，版权署名 qingfeng092802。

- **新增 `THIRD_PARTY_NOTICES.md` + `licenses/`**：声明随仓库分发的 Apache ECharts 5.6.0
  （Apache-2.0），以及其内嵌的 ZRender（**BSD 3-Clause**，非 Apache-2.0）与 Microsoft 代码片段
  （0BSD）。归档 ECharts 上游 NOTICE（满足 Apache-2.0 第 4(d) 条）与两份许可原文。

- **新增 `docs/experiments.md`**：把 README 中被压缩的完整实验数据、ablation 明细、
  LLM 解释层评测与**未复核项清单**移入独立文档，README 只留结论与链接。

- **新增 `docs/screenshots/`**：真实界面截图（欢迎页 / 数据总览浅色 / 充放电调度 /
  电池热管理 / 数据总览深色）。由 Playwright 驱动真实登录与求解流程生成，未改动任何前端代码。

- **新增 `docs/experiments.md` 的 Web 端实测小节**：记录 2026-09-16 在调度日 2024-07-15 上的
  端到端实测（服务端日志 `求解完成 key=cc6c36b0 用时=26.5s`），含当日收益/温度/循环数与
  链路健康判据（负荷预测 MAPE 2.88% vs 朴素基线 2.85%、物理修正近零、解释层降级 rule）。

- **README 求解耗时口径校正**：原写「首次约 40 秒」，实测 2024-07-15 为 **26.5 秒**，
  2024-07-30 为 38~43 秒。已改为「本机实测 **26 ~ 43 秒**，随当日规模与机器性能变化」。

- **README 补「调度日口径」警示**：量化成果表为 2024-07-30，而系统默认调度日是内置演示数据
  的最后一天（2024-07-15），首次打开看板看到的数字与表不同，已显式说明两者不可横向比较。

### 修复（Fixed）· 首轮对外评审发现的问题

- **🟠 README 安装步骤与依赖不一致**：安装章节在 `pip install -r requirements.txt` 之后直接给
  `pytest -q`，但 `pytest` 属 `requirements-dev.txt`——只装运行依赖的用户执行该命令必然失败。
  已拆为「运行依赖 → 可选开发依赖 → 可选验证」三步，并显式标注 pytest 的归属。

- **🟠 `requirements.lock` 描述自相矛盾**：依赖表写「不含传递依赖」，安装章节又说「逐版本完全
  一致」。已按「完整锁」重做（见上），两处口径统一。

- **🟠 README 残留发布占位符**：`git clone https://github.com/<owner>/<repo>.git` 与顶部
  `<!-- TODO -->` 的 CI 徽章注释块。已改为**零占位符**写法（clone 章节用「进入项目根目录」表述，
  徽章块移除）。

- **🟠 静态 Tests 徽章与正文不一致**：徽章写 `70 passed`，正文写「约 90+ 项」。已统一为实测值
  **92 项**（70 快测 + 22 slow），并在测试章节写明拆分。

- **🟡 量化成果表混入未复核数据**：脚注中的「沿用早期记录/未复核」行移入 `docs/experiments.md`
  的**未复核项清单**，README 主表只保留已复核项。

- **🟡 文档未覆盖 vendored 第三方许可**：已补 `THIRD_PARTY_NOTICES.md` 与 `licenses/`。

- **🟡 `pytest -m ""` 在 PowerShell 下失效**：README 测试章节原先给出该命令，实测在 PowerShell
  下报 `argument -m: expected one argument`（空字符串参数被 shell 丢弃）。已改为
  `pytest -o addopts= -q` 并给出等价表达式与平台说明。

- **🟡 公网部署提示与数据来源声明不够显眼**：已提升为顶部两段独立提示块。

### 修复（Fixed）· 第三方测试报告（F2）

外部测试报告（2026-09-16，Windows / 隔离 venv / `requirements.lock`）结论为「可发版」，
P0/P1 无项；其中 P3 项 F2 已在本轮修复：

- **🟠 解释层与对话 Agent 未返回机器可读的来源标识**
  `/api/explain` 只返回 `{"text": ...}`，`/api/chat` 只返回 `{"reply", "history"}`——
  来源信息仅编码在正文前缀（`🤖 LLM 决策解释` / `📋 规则模板解释`）里，调用方只能靠字符串
  匹配判断走没走 LLM。前端因此存在**可见缺陷**：点「生成 / 刷新解释」后只替换正文，
  标题里的来源标签停留在旧值（例如解释已生成完，标签仍显示「⚪ 未生成」）。
  修复：
  1. `SchedulingTools` 新增 `last_explain_source`（`"llm" | "rule" | "none"`），
     `explain_day()` 写入来源；
  2. `RuleBasedAgent.mode = "rule"`、`LLMAgent.mode = "llm"`，由 `create_agent` 工厂产出；
  3. `/api/explain` 返回 `source`；`/api/chat` 与 `/api/chat/stream` 的收尾事件返回 `mode`；
  4. 前端 `aiExpander` 抽出 `aiExpanderHeadInner()` 单一来源标签实现，刷新解释时同步
     更新标题标签与展开态（用 `innerHTML` 替换按钮内容而非 `outerHTML`，避免丢事件监听）；
  5. 新增 5 项测试：规则/LLM 模式标识、`last_explain_source` 的 `rule` 与 `none` 两条路径、
     两个端点的响应契约（含 `source` / `mode` 字段存在性）。

- **🟡 测试文件内的失效登录 Helper（顺带修复）**
  `tests/test_server_api.py` 的 `_login()` 默认 `username="tester"`，但 `AuthStore` 只维护
  单账户（`admin`，且用 `hmac.compare_digest` 全等比较），该默认值必定返回 401。
  已把默认值改为 `server.AUTH.username`，并新增 `_auth_headers()` 便捷函数；
  新增用例实际调用过该路径后才发现此问题。

### 修复（Fixed）· 第三方核验报告闭环（Bug 2~6）

外部测试方对一份带 AIGC 标识的报告逐条核验后给出「6 条中 5 条属实」的判定。逐条自证与处置：

- **🔴 Bug 2（阻断级）· 跑完 `pytest` 后服务忽略 `ADMIN_INITIAL_PASSWORD`，任何口令都登录失败**
  **本轮最高优先级修复。** 报告称该问题"已在测试副本修复"——但那是对方副本，本仓库**未修**，
  且它是可复现的：`backend/server.py` 在**导入时**即实例化 `AuthStore`，而 `_config_dir()`
  默认指向 `<项目根>/config/`，因此跑一次 pytest 就会在工作树留下 `config/auth.json`、
  `config/.auth_secret`、`config/.api_secret`。用户按 README「装依赖 → 跑 pytest → 启动服务」
  操作时，服务读到测试生成的随机口令而跳过 `_create_default()`，环境变量被**静默忽略**。
  修复分四处：
  1. `auth.py`：`_config_dir()` 支持 `ENERGY_CONFIG_DIR` 覆盖（三个凭据文件同源受益）；
  2. `tests/conftest.py`：模块级把配置目录与缓存密钥目录重定向到会话级临时目录，
     并在会话结束时清理——测试状态与仓库工作树彻底隔离；
  3. `auth.py`：已存在口令文件且检测到 `ADMIN_INITIAL_PASSWORD` 时**显式告警**
     （原实现是静默忽略，用户无从自查），并给出恢复动作；
  4. `README` / `.env.example`：补 `ENERGY_CONFIG_DIR` 说明与该故障的恢复步骤（常见问题）。
  验证：清空 `config/` 后跑 pytest，`git status --porcelain` 只列出源码改动，**无任何 config/ 污染**。

- **🟠 Bug 3 · 负荷预测"≥8 天"门槛是错的，真实门槛 11 天**
  机制确认：`dropna()`（`lag_672` 占 7 天）→ 尾部固定切走 `test_days*96`（3 天）→ 训练样本须
  ≥ `MIN_TRAIN_ROWS`（96 点 = 1 天）。即 `N*96 - 672 - 288 >= 96` → **N ≥ 11**。
  修复：新增纯函数 `required_history_days(test_days=3)` 作为**唯一口径来源**，
  告警日志与面向用户的 `fallback_reason` 改由它生成；同步修正 `README`（两处）与源码注释。
  实测边界：10 天 `is_trained=False`、11 天 `is_trained=True`。

- **🟠 Bug 4 · 温度断言过拟合单次求解值（余量仅 0.51℃）**
  实测确认：2024-07-30 后验峰值 **46.988℃**，旧断言上界 `temp_normal_max + 2.5 = 47.5℃` ——
  余量 0.51℃，而 Web 路径的 2024-07-15 为 48.3℃，换求解器版本或换调度日即失败。
  修复：把"观测值当上界"改为**显式预算分解**（`DESIGN_OVERSHOOT_BUDGET_C` 设计裕度 +
  `SOLVER_TOLERANCE_C` 求解器数值容差，各自注明来源），硬红线仍兜底；
  并**新增对照组断言** `test_thermal_constraint_actually_lowers_peak`——关闭热约束后峰值必须
  显著更高（实测 46.99℃ vs 57.12℃，机制降温 **10.14℃**）且必须越过安全停止线。
  这样测的是"机制是否生效"，而不是"是否等于某次解"。

- **🟡 Bug 5 · 对话误路由：裸字 `"调"` 使「调度/协调」类提问进入调参分支**
  修复：取消单字匹配，改为**动作词 + 参数对象同时命中**才进调参分支（明确的"重跑"类动词除外）；
  并把「策略」补进整日解释分支，使「今天的调度策略是什么？」正确返回调度解释。
  （只把"调"换成"调一下"并不够——「协调一下」同样含该子串，已用测试覆盖。）

- **🟡 Bug 6 · 默认调度日与 `dr_signals.csv` 的文档口径错误**
  实测确认：`default_date()` 对 30 天数据返回 **2024-07-15（中间日）**，
  README 却写成"最后一天"；`dr_signals.csv` 的加载函数 `load_dr_signals()` **全局从未被调用**，
  Web 流程的 DR 事件是按所选调度日**硬编码生成**的两组，改该 CSV 不会影响界面。
  修复：改正 README 的默认日描述与项目结构注释，并新增两条常见问题
  （"DR 事件是哪来的""默认调度日是哪一天"）。**未改 `default_date()` 行为**——
  它刻意不硬编码日期，避免内置数据换区间后默认日落在数据之外；行为与文档现已一致。

- **🔴 新发现（本轮自查）· ML 测试是假阴性：从未训练过 XGBoost**
  修复 Bug 3 时顺带发现：`tests/test_load_forecast_ml.py` 用 10 天合成数据（低于 11 天门槛）
  → `is_trained=False`、`model=None`，测试实际走的是朴素基线降级路径，而原断言
  `mape < 15.0` 恒真（`mape` 恒为 0）。**根因有两层**：① 天数不足；② 夹具
  `pd.date_range(end="2024-07-30", ...)` 的终点是**当日 00:00**，故"预测日"只有 1 行，
  `len(forecast_day_data) >= 96` 不成立 → `actual_load=None` → MAPE 从不计算。
  修复：夹具默认改为 14 天且 `end_date` 落到当日 23:45；用例内**先断言真的走了 ML**
  （`is_trained is True`、`fallback_reason == ""`、`physical_correction_applied is True`）
  再断言精度，杜绝降级路径蒙混通过。

### 变更（Changed）· 登录与口令管理（面向开源使用者）

- **新增认证模式 `ENERGY_AUTH_MODE`**，把「口令从哪来」这件事显式化：

  | 模式 | 口令来源 | 适用 |
  |------|---------|------|
  | `persistent`（默认） | 首启读 `ADMIN_INITIAL_PASSWORD`，无则生成随机口令；此后以 `config/auth.json` 为准 | 本机长期使用、单机部署 |
  | `env` | **每次启动**都取 `ADMIN_INITIAL_PASSWORD`，不落盘 | 容器 / CI / 演示（改环境变量即生效） |

  `env` 模式从结构上消除了"改了环境变量却不生效"这一整类困惑；非法取值回退
  `persistent` 并告警（不因配置写错拒绝启动）。应用内改密在该模式返回 **400 + 可执行提示**，
  而不是"看起来成功其实无效"。

- **首启随机口令不再"只打印一次"**：同时以 0600 写入 `<配置目录>/INITIAL_PASSWORD.txt`
  一次性副本，首登改密成功后自动删除。原实现下容器日志被滚掉或用户漏看控制台就再也拿不到
  口令，唯一出路是手工找到并删除 `auth.json`——对开源使用者门槛过高。
  另外首启生成的 `auth.json` 改走 `_atomic_write`，与后续保存的权限处理保持一致。

- **新增恢复入口 `backend/manage.py`**（纯标准库，无第三方依赖）：
  - `python -m backend.manage show-state`：只读报告——认证模式、配置目录及其覆盖来源、
    口令文件状态、环境变量是否正被忽略、一次性口令文件是否存在。**只读、无副作用**（已实测
    执行后配置目录仍为空）。
  - `python -m backend.manage reset-password [--password ...]`：重置并打印新口令；
    `env` 模式下退出码 2 并说明正确改法。
  - 配套新增 `AuthStore(auto_create=False)`：运维命令不会在过程中顺手生成一份随机口令
    （否则控制台会先后出现两个口令，使用者无从分辨）。

- **文档**：README 的「首次登录」重写为「登录与管理员口令」——模式对比表、恢复命令、
  安全设计说明（含"JWT 绑定 UA 指纹，换客户端会 401 并提示登录环境已变化"这一容易误判为故障的行为）；
  `.env.example`、配置项表、项目结构、常见问题同步更新（新增两条 FAQ）。

- **新增 5 项测试**（`tests/test_auth_security.py`）：模式解析、env 模式不落盘、
  首启一次性口令文件的写入与删除、env 指定口令时不生成一次性文件、`auto_create=False` 不生成口令。

> **未做（刻意）**：不提供"关闭认证"开关、不做多用户、不接 OIDC/GitHub 登录。
> 理由：认证常开是本项目的展示点之一；关闭认证的演示模式一旦被误开到公网即是严重风险；
> 多用户对"储能调度算法"这个核心价值贡献有限却会引入用户表、权限与重置流程；
> OIDC 需要外部回调配置，会破坏"完全离线可跑"。这些属产品定位选择，非技术限制。

### 修复（Fixed）· 评审闸门闭环（Windows 权限 / env 语义 / 启动横幅 / 硬测试 / CI）

评审结论为"架构不用返工"，但列出 5 条发版前的硬闸门。逐条落地：

1. **Windows 权限不再是"0600 说说而已"**
   此前 `_atomic_write` 只做 `os.chmod(0o600)`——而 **`os.chmod` 在 Windows 上只能切换只读位**，
   实测写完 `0o600` 后 `stat` 仍是 `0o666`，即"0600 的一次性口令文件"在 Windows 上不成立。
   新增 `_harden_permissions()`：POSIX 走 `chmod 0600`；Windows 额外执行
   `icacls <file> /inheritance:r /grant:r "<当前用户>:F"` 切断继承并只授当前用户
   （授权用 `F` 而非 `R`，否则后续 `_atomic_write` 的 `os.replace` 会因无权删除目标而失败）。
   `icacls` 不可用时记录告警并退回"依赖目录 ACL"，不再把 0600 当跨平台安全边界。
   实测 ACL 仅剩「当前用户 / `NT AUTHORITY\SYSTEM` / `BUILTIN\Administrators`」，普通用户组已移除。

2. **`env` 模式未设 `ADMIN_INITIAL_PASSWORD` 的语义定死为「拒绝启动」**
   新增 `AuthConfigError`：该情形下**不**静默回退 `persistent`（会让用户以为 env 生效、实际写盘），
   也**不**生成随机口令（口令会随重启变化且只打印一次，无法运维），而是
   **服务拒绝启动 + 退出码 2 + 打印可执行的改法**（设 `ADMIN_INITIAL_PASSWORD`，或去掉 `ENERGY_AUTH_MODE`）。
   配置错误在启动时暴露，而不是等到用户打开登录页。

3. **启动横幅打印「认证模式 + 口令来源」**
   仅对非法取值告警不够——容器日志一刷就过去。现在启动即打印一行结论，
   例如 `认证模式: persistent ｜ 口令来源: 口令文件 …/config/auth.json（环境变量只在首次创建且无此文件时生效；当前它**不会生效**）`
   ——把"我改了环境变量为什么不生效"的答案直接摆在日志里。四种状态（persistent 首次创建有无环境变量 /
   已有文件 / env）文案均已实测。

4. **补两条硬测试（评审指定）**
   - `test_env_mode_login_creates_no_auth_file`：**HTTP 层**走完登录与受保护端点后，配置目录下
     不得新增 `auth.json` 与一次性口令文件（只测 AuthStore 不够，登录端点/中间件都可能间接落盘）；
   - `test_stale_initial_password_file_cleaned_when_must_change_false`：`must_change=false` 时启动
     自动清理残留的一次性口令文件（崩溃中断、手工改密、替换 `auth.json` 都可能把它留下，
     那等于磁盘上长期躺着一份可读的初始口令）；并配一条反向约束
     `test_initial_password_file_kept_while_must_change_true`，避免误删导致用户还没登录就丢了唯一口令来源。
   实现上把 `_load()` 的 `try` 收窄到只包"读文件+解析"：后续清理与日志若被 broad except 吞掉，
   会静默走到 `_create_default()` 重新造一份凭据——那是最危险的失败模式。

5. **CI 补上标准 pytest 的按需全量入口**
   全量原先只在 nightly 定时跑，本机又因受限沙箱跑不了 pytest，导致"标准入口全绿"没有可复现出口。
   `.github/workflows/ci.yml` 增加 `workflow_dispatch`，`full-tests` 作业改为
   `schedule || workflow_dispatch` 触发（PR/push 仍跑快测），可在 Actions 页面一键跑全量（含 `slow`）。
   README 明确写：**发版门槛 = CI 全量 `pytest`**，替代验证不能代替标准入口。

> **升级兼容性（重要，需写入 PR 描述）**
> 已有 `config/auth.json` 的用户升级后**默认仍是 `persistent`**：设置 `ADMIN_INITIAL_PASSWORD`
> **不会生效**（该变量只在首次创建口令文件时读取）。这是刻意行为——否则你在界面上改过的口令
> 会在下次重启时被环境变量覆盖回去。想改用 `env` 语义必须**显式**设置 `ENERGY_AUTH_MODE=env`。
> 启动横幅已把这一点直接打出来，无需翻阅文档即可自查。

### 验证（Verified）

- `pytest` 快测 **79 项通过**、全量（含 slow）**102 项通过**（Python 3.13.14 + `requirements.lock`；
  本轮修复 Bug 2~6 并新增 5 项测试，测试总数由 75/97 增至 79/102，README 徽章与测试章节已同步）。
- **Bug 2 隔离效果实测**：清空 `config/` 后跑完整测试套件，`git status --porcelain` 只列出源码改动，
  **无任何 `config/` 文件被创建**——测试不再污染仓库工作树。
- **Bug 3 边界实测**：10 天数据 `is_trained=False`、11 天 `is_trained=True`（与 `required_history_days()` 一致）。
- **Bug 4 对照组实测**：峰值温度含热约束 **46.99℃** / 无热约束 **57.12℃** → 机制降温 **10.14℃**，
  且无约束工况越过 55℃ 安全停止线（对照组具备判别力）。
- **Bug 5 路由核验**：「今天的调度策略是什么？」「帮我协调一下充放电安排」「调度结果解释一下」
  均不再进入调参分支；「帮我调整一下参数」仍正确进入。
- **`ENERGY_CONFIG_DIR` 覆盖优先级核验**：默认→项目 `config/`；仅 `AUTH_CONFIG_DIR`（兼容别名）→ 生效；
  仅 `ENERGY_CONFIG_DIR` → 生效；两者同时设置→以 `ENERGY_CONFIG_DIR` 为准；仅空白值→忽略。
- F2 修复经**真实 uvicorn 端到端**复验：`POST /api/explain` → 字段 `['source','text']`、
  `source='rule'`；`POST /api/chat` → 字段 `['history','mode','reply']`、`mode='rule'`。
- `node --check web/js/pages.js` 语法校验通过（前端改动无语法错误）。
- `git add -A` 后纳入版本控制 **77 个文件**；`config/`、`.env`、`logs/`、`.solve_cache/`
  经 `git check-ignore` 确认均被正确排除。
- 后端启动冒烟：`/api/system-info` 返回版本 `2.4.4-fix30`；未带 token 访问
  `/api/page/dashboard` 返回 401（认证门生效）；首启经 `ADMIN_INITIAL_PASSWORD` 登录返回 200；
  未求解时该端点返回 409（预期行为）。
- `pip install --dry-run --report` 实测：`requirements.txt` 与 `requirements.lock` 均可解析，
  无依赖冲突；收口后直接依赖不跨次版本跳变。
- 截图由 Playwright 驱动真实 UI 生成（登录 → 自动求解 → 逐页截图），未改动任何前端代码。
- 缓存命中时 `/api/progress` 返回 `{"running":false,...,"solved":true}`（布尔字段，
  JSON 紧凑格式无空格）——作为「求解已完成」的判据时应按字段解析，不要做字符串匹配。

### 说明（Notes）

- 源码注释、测试与前端脚本中的内部审查编号（`🔴` / `🟠#24` / `P0-02` 等）**本次未清理**：
  它们对应一份未随仓库分发的内部审查报告，且该写法分布于 `backend/`、`src/`、`tests/`、`web/`
  共 **39 个文件**（按 `🔴|🟠|🟡|🟢|P0-x|P1-x|P2-x` 精确匹配统计，已排除 CSS 十六进制颜色
  一类误匹配）。此项属独立的注释清理工作，与文档/配置重写不同层，不影响功能与运行。

- **版本号保持 `2.4.4-fix30`**：它是合法的 SemVer 预发布标识（优先级高于 `2.4.4`），且与历史
  `fix21~fix30` 命名连续。若将来改为 `2.4.4+fix30`，注意构建元数据不参与版本优先级比较，
  语义会弱于预发布标识。版本号三处（`src/__init__.py`、本文件、README 徽章）当前一致。

- **已知环境依赖（非缺陷）**：`tests/test_server_api.py` 依赖 `TestClient`，其首次请求时
  anyio 会在 Windows 上建立 loopback `socketpair()`。受限沙箱/安全软件若拦截 loopback 套接字，
  会抛 `PermissionError: [WinError 10013]`，表现为该文件首个用例失败。判据：单文件运行应通过
  （`pytest tests/test_server_api.py -q`）；CI 运行在 `ubuntu-latest`，不受影响。
  本机（Python 3.13.14 / Windows 10）实测 `socketpair()`、anyio 阻塞门户、TestClient 均正常，
  全量测试连续多次 100% 通过，未能复现该失败。该说明已同步写入测试文件夹具注释。

## [2.4.4-fix30] - 2026-09-14（交付审查问题闭环）

### 修复（Fixed）

- **🔴 dashboard 端点漏传 `alerts`，「数据总览」页告警警示条恒不显示**
  `web/js/pages.js` 的告警渲染读的是 `/api/page/dashboard` 的 `d.alerts`，但该端点
  返回体从未包含 `alerts` 字段 → 渲染分支恒为假，负荷预测降级、温度超限等告警
  在页面上永远看不到（渲染代码实际成了死代码）。`/api/page/thermal` 因走
  `report_dict()` 一直正常透传，故此前未被发现。
  修复：dashboard 端点补 `"alerts": [str(a) for a in (getattr(rep, "alerts", None) or [])]`，
  与 `report_dict()` 同构。新增 `tests/test_alerts_propagation.py` 覆盖该透传链路
  （此前 `alerts` 字段零测试覆盖）。

- **🟠 `restart_backend.bat` 硬编码开发者本机绝对路径**
  原为 `C:\Users\<开发者>\...\python.exe`，换机必然失败。改为与 `start_web.bat`
  同策略：优先项目内 `.venv`，否则回退 PATH 中的 `python`。

- **🟠 `requirements.txt` / `requirements-dev.txt` 的 `~=` 约束与 `requirements.lock` 冲突**
  `pandas~=2.2`（lock 为 3.0.5）、`xgboost~=2.1`（lock 为 3.4.1）、
  `cryptography~=43.0`（lock 为 49.0.0）、`pytest~=8.3`（lock 为 9.1.1）、
  `httpx~=0.27`（lock 为 0.28.1）五处不满足。已按 lock 实测版本修正下界，
  换机 `pip install -r requirements.txt` 与 `-r requirements.lock` 现在口径一致。

- **🟡 CHANGELOG 出现两个 `[2.4.2] - 2026-09-10` 且顺序错位**
  同日本是两批独立修复，编号重复。后者按批次重命名为 `[2.4.2-b]` 并加编号说明。

- **🟡 README 量化成果表与当前代码实测不一致，年化口径混用**
  表中数字为 2026-09-07 记录，与 fix29 实测存在 3~5% 偏差（净收益 1245.30 → 实测
  1198.12 元/日、最高温 44.6 → 46.99℃ 等）；年化收益此前只给一个数字且未说明 DR
  按 50 天/年计入。已按实测数据更新表格，并把年化拆为三个口径并列说明。

### 变更（Changed）

- 删除交付包内的孤儿文件与备份文件（未被任何代码引用，共约 2.67 MB）：
  `tests/fixtures/login-ok.png`、`tests/fixtures/upload_test_730d.csv`、
  `src/agents/chat_agent.py.bak_20260911_181900`。

### 新增（Added）

- `LICENSE`（MIT）——此前声明开源但无许可证文件。
- `tests/test_alerts_propagation.py`——告警透传链路专项测试。

### 验证（Verified）

- 全量 pytest（含 slow）通过，无回归。
- 从零启动冒烟：`/api/page/dashboard` 返回体含 `alerts` 字段。

- **🟡 Python 版本口径三处不一致**
  此前：`.python-version` 声明 `3.11`、CI 用 `3.11`、`requirements.lock` 却在
  Python 3.13 上生成、实际验证环境为 3.13。现统一为 **3.13**（唯一被实测过的版本）：
  `.python-version` 与 CI 的 `python-version` 均改为 3.13，并在 CI 加注释说明
  3.11 下的兼容性本次未验证。`requirements.lock` 的注释同步改为真实环境
  （Python 3.13.14 / 快测 70 项 / 全量 92 项）。

### 已知未处理（纳入技术债迭代）

- 源码注释中 10+ 处 `app.py` 引用为历史沿革，保留并在 README 加说明，不做机械替换。
  （待补：`docs/DEPLOY.md`、`docs/OPS.md`、`/api/health`、多用户与审计日志。）

## [2.4.3-fix29] - 2026-09-14（版本号漂移清理）

### 修复（Fixed）

- **🟠 欢迎页与 README 的版本号硬编码，发版后不随版本更新**
  项目 P0-F1 已确立「版本号单一事实来源 = `src/__init__.py` 的 `__version__`」，
  侧栏副标题也已改为从 `/api/bootstrap` 动态渲染，但仍有两处漏网：
  - `web/index.html` 欢迎页底部硬编码 `汐储 TideShift v2.4.3`（发版后不更新）；
  - `README.md` 标题与版本行停留在 `v2.4.3 / 2026-09-10`。
  修复：欢迎页改为 `<span id="wl-version">` 占位、由 `app.js` 在 boot 阶段从
  `State.boot.version` 填充；README 同步至当前版本，并补一段 fix23–fix28 修复摘要。

### 变更（Changed）

- README 版本行更新为 `v2.4.3-fix29 | 发布 2026-09-14`。

### 验证（Verified）

- 交付包内 `web/index.html` 已无 `v2.4.3` 字面量（仅保留 `?v=fix29` 资源指纹）；
  `src/__init__.py`、`README.md`、`CHANGELOG.md` 三处版本号一致。
- 交付包 `储能调度系统_v2.4.3-fix29_20260914.zip`：68 个文件 / 1.07 MB；
  zip 内路径全部为正斜杠（跨平台可解压）；`config/`（Fernet / JWT 密钥、口令哈希）
  已按 `.gitignore` 的 P0-01 约定排除，不带任何密钥与运行时状态。

## [2.4.3-fix28] - 2026-09-11（弹窗未居中修复）

### 修复（Fixed）

- **🔴 弹窗贴在视口左上角，未居中**
  第 75 行的全局 reset `* { box-sizing: border-box; margin: 0; padding: 0; }` 虽然特异性为 0，
  但**作者样式优先级高于浏览器 UA 样式**——它覆盖掉了 UA 为 `<dialog>` 预设的 `margin: auto`，
  弹窗因此失去居中，固定贴在视口左上角（上传弹窗、确认弹窗均受影响）。
  修复：在 `dialog` 规则中显式恢复 `margin: auto`；同时补 `max-height: 88vh` +
  `overflow: auto`，避免小窗口 / 窄屏下弹窗高度超出屏幕导致底部按钮不可达。

### 验证（Verified）

- 真机实测（1440×940 视口）：弹窗 580×477，几何中心 `(720, 470)` 与视口中心 `(720, 470)`
  **偏差 0px**；`margin` 计算值恢复为 `231.7px 430px`（由 `auto` 解析所得）。
- 该规则对全部 `<dialog>` 生效，JS 动态创建的 `ui-confirm` 等弹窗同样居中。

## [2.4.3-fix27] - 2026-09-11（上传负荷数据弹窗：信息层级与可用性优化）

### 优化（Changed）

- **弹窗宽度 680px → 580px**：原宽度下三列格式卡片占不满、右侧大片留白，内容头重脚轻。
- **拖拽区图标改用内联 SVG**：原为 `📄` emoji（`font-size:22px`），在部分环境下会被渲染成
  异常放大的字形（真机截图已复现该问题）。现为 44×44 圆角图标块，hover / 拖拽时反色高亮。
- **补齐文件约束提示**：拖拽区新增副标题「支持 .csv · 单文件 ≤ 50 MB · 至少 96 条 · 时间戳升序」，
  与 `backend/server.py` 的 `_UPLOAD_LIMIT_BYTES`（50MB）、最少 96 点、
  `is_monotonic_increasing` 校验逐条对齐；此前只有一句"点击选择或拖拽…"，用户无法预知约束。
- **新增「选择文件」主按钮**：原先整个拖拽区可点但没有任何 CTA 提示。该按钮为纯视觉元素
  （`pointer-events:none`），点击统一由外层 `.dropzone` 处理，避免重复触发文件选择；
  键盘可达性仍由 `.dropzone` 的 `role="button"` + `tabindex` + Enter/Space 承担。
- **新增「下载标准格式模板」**：前端直接生成 CSV（96 点 · 15 分钟粒度，字段
  `timestamp,load_kw,price,temp`），带 UTF-8 BOM 防 Excel 打开中文乱码；零后端依赖。
- **格式说明卡片重做**：加序号徽标（1/2/3）、标题与说明分层、字段名用行内 `code` 等宽化——
  原先三种格式挤在一句裸文本里，差异不易扫读。
- **上传结果区分状态**：`#upload-result` 由 `.caption` 改为 `.upload-msg`，新增
  `.busy / .ok / .err` 三态配色；空内容时 `:empty` 自动收起占位，弹窗不再有隐形空行。
- **危险操作位置调整**：「清除当前数据」从全宽主按钮移到右下角次要位置
  （`btn-sm` + `btn-danger-ghost`），不再与上传主流程争夺视觉焦点。
- 拖拽态新增「松开即可上传」文案反馈（CSS `::after`）。

### 验证（Verified）

- 弹窗实测尺寸 **580×445**；拖拽态 `.dropzone` 正确附加 `drag` 类并显示提示文案。
- 样式实测：序号徽标 15×15、格式卡左内距 30px、字段 `code` 有底色、拖拽图标 44×44、
  主标题 13px、CTA `pointer-events:none`。
- **模板闭环实测**：下载 `load_template.csv`（97 行 = 1 表头 + 96 点，UTF-8 BOM 存在，
  首行 `2024-01-01 00:00:00,1020,0.32,19.1`，末行 `2024-01-01 23:45:00,992,0.32,20.5`），
  再将该文件走真实上传链路 → 服务端返回 `已加载 96 条数据 · 标准格式 · 1天 · 请点击运行调度`，
  UI 结果区呈 `.ok` 成功态。

## [2.4.3-fix26] - 2026-09-11（侧栏收起压扁主区修复 + 解释卡片 Markdown 渲染）

### 修复（Fixed）

- **🔴 P0 · 收起侧栏会把主内容区压成 0 宽**
  `.sidebar.collapsed` 使用 `display: none` 隐藏，会把侧栏**从 grid 流中摘除**；
  `.app` 原先依赖 grid 自动放置，于是 `<main>` 整体前移一格、落入第一列——而收起态的
  第一列宽恰为 `0px`，主内容区因此被压成 0 宽。
  真机复现（1080px 视口）：`main 844px → 0px`、`#content 844px → 44px`、
  KPI 卡 `393px → 38px`、topbar `844px → 40px`；对话面板开启时同样触发。
  修复：显式锁定三栏所在轨道，不再依赖自动放置——

  ```css
  .app > .sidebar   { grid-column: 1; }
  .app > .main      { grid-column: 2; }
  .app > .chatpanel { grid-column: 3; }
  ```

  任意一栏显示/隐藏都不再影响其他栏的列位置。

- **🟠 P1 · 「AI 决策解释」卡片的 Markdown 源码原样露出**
  与对话气泡属同类问题但漏改：`pages.js` 的 `aiExpanderHTML()` 用 `esc(exp.text)` 纯文本渲染，
  `## 关键决策`、`**00:00–03:15 谷段大额充电**` 等直接显示为源码。
  修复：改用 `renderMarkdown()`；同时把原本限定在气泡内的 Markdown 样式
  （`.bubble .md …`）提升为**通用 `.md` 容器样式**，使对话气泡与解释卡片共用同一套排版规范。

### 验证（Verified）

- **侧栏交互**（Chrome + Playwright，1080 / 1440 两档视口 × 展开/收起/再展开 × 对话面板开/关
  共 12 组测量）：收起态 `main` 与 `#content` 均等于视口宽度（1080/1440），
  `.main` 的 `grid-column-start` 恒为 `2`，展开宽度可逆（236px）。
- **解释卡片 DOM**：`tags = ul,li,strong,h2,ol,p,blockquote`、`rawMarkdownLeak = false`、
  标题 13.8px + 3px 左边条、`.md` 的 `white-space: normal` 正确覆盖 `.ai-text` 的 `pre-wrap`。

## [2.4.3-fix25] - 2026-09-11（对话回答 Markdown 渲染 + 输出排版规范）

### 修复（Fixed）

- **对话回答的 Markdown 源码原样露出**：气泡此前以 `textContent` / `esc()` 纯文本渲染，
  LLM 输出的 `## 标题`、`| 表格 |`、`**加粗**` 全部以源码形式显示（真机截图反馈）。
  根因：前端从未做 Markdown 解析，且 `.bubble` 带 `white-space: pre-wrap` 保留原始换行。

### 新增（Added）

- **`web/js/markdown.js`**——受控子集的轻量渲染器，不引第三方库（CSP 的 script-src 仅放行
  本地脚本，与 echarts 本地分发策略一致）。
  - 安全：**先对整段文本做 HTML 转义，再按白名单标签生成结构**，内容无法注入标签或属性；
    链接仅放行 `http/https` 且加 `rel="noopener noreferrer"`。
  - 容错：流式下语法可能不完整（未闭合代码块、半截表格），一律降级为文本，不抛错、不吞内容。
  - 支持：标题(#~####)、有序/无序列表(含一层嵌套)、表格、代码块、行内代码、加粗、斜体、
    引用、分隔线、链接。
- **气泡内排版规范（CSS）**：`.bubble .md` 统一字号、间距与层级——
  - 标题字号 H1–H4 = 14.5 / 13.8 / 13.2 / 12.8px（逐级递减，不超过面板标题），
    H1–H3 加 3px 强调色左边条，H4 不加；
  - 标题外边距 12px / 6px；列表一级 `disc`、二级 `circle`，缩进 18px / 15px；
  - 表格 12.2px、单元格内距 5px×9px、超宽横向滚动、末列允许换行、表头强调色浅底 + 字重 600；
  - 代码块用输入框底色 + 等宽字体（未闭合时虚线边框提示仍在生成）；行内代码小圆角底色；
  - 引用 3px 细边线 + 次级文字色；段落间距 8px、行高 1.72；容器首末元素去外边距。
- **输出排版规范（system prompt）**：明确要求结构顺序为「结论→关键数据→依据说明→风险/建议」；
  标题从 `##` 起步、不跳级、单次不超过 4 个；列表项以「**关键词**：说明」开头、嵌套最多一层；
  加粗每节 ≤2 处、禁止整段加粗；表格仅在对比 ≥3 个对象时使用且列数 ≤4；公式用行内代码；
  `>` 引用只用于标注系统结论或风险；并显式禁止输出 HTML 标签、禁止 emoji 堆砌标题、
  禁止用「一、二、三」+ 粗体模拟标题。
- 前端静态资源版本串统一升至 `?v=fix25`（含新增的 `js/markdown.js`），避免浏览器取到旧脚本。

### 验证（Verified）

- **渲染器单测（Node）**：真实回答片段、XSS 注入、未闭合代码块、引用/分隔线、
  有序列表 + 行内代码 + 链接——全部通过（无危险标签、无残留 Markdown 标记）。
- **真机 DOM 实测**（Chrome + Playwright，提问「电池参数设置依据」后读取气泡）：
  `tags = p,br,strong,ul,li,code,h2,blockquote,ol`、`rawMarkdownLeak = false`、
  `h2` 字号 13.8px / 左边条 3px / 外边距 12px·6px、列表 `disc`、段落间距 8px、行高 22.0px。
- **表格实测**：4 行 × 3 列、表头 `rgba(22,93,255,.06)` + `font-weight:600`、
  单元格 `padding:5px 9px`、容器 `overflow-x:auto`、单元格 `border-collapse:collapse`。

## [2.4.3-fix24] - 2026-09-11（模型设置 UI 修复 + 流式输出实装）

### 修复（Fixed）

- **API Key 已配置信息被截断**：此前整串塞进输入框 `placeholder`
  （`已配置 sk-****7af9，留空保持不变`），与右侧「显示/隐藏」眼睛按钮互相挤压后被裁切。
  现拆为**独立第二行** `#mp-key-hint`（`.field-hint` 样式），`placeholder` 精简为「留空保持不变」。

- **「设为当前使用」按钮前的竖线**：按钮文案误写为字面 `I 设为当前使用`，
  该字母被渲染成竖线。已改为 `设为当前使用`。

### 新增（Added）

- **流式输出实装**——此前该开关只把 `llm_params.stream` 持久化，后端 `/api/chat` 仍是
  `agent.respond()` 一次性返回，用户拨开开关也不会逐字：
  - `chat_agent.LLMAgent.astream()`：基于 LangGraph `astream(stream_mode="messages")` 逐 token 产出；
    新增 `chunk_text()` 兼容 `str` 与 content-blocks 两种 chunk 形态，工具调用阶段自动跳过。
  - `POST /api/chat/stream`（SSE）：`data: {"delta": ...}` 增量流 + 收尾
    `data: {"done": true, "history": [...]}`；会话对象在进入生成器前捕获为闭包变量
    （`_CURRENT_SESSION` 是 contextvar，在流式生成器执行上下文中不保证可见）。
  - 前端 `sendChat()` 改为 `fetch` + `ReadableStream` 逐块渲染
    （`EventSource` 仅支持 GET，无法携带 JWT 头），助手气泡原地更新。
  - 流式开关**即时生效**：`#lp-stream` 增加 `change` 监听直接落盘，
    此前必须另点「保存推理参数」，用户拨了开关误以为已开启。

### 验证（Verified）

- 真机 SSE 实测：开启流式 → **22 个增量块**，首字 2.14s，总 2.32s；
  关闭 → **1 块**整段返回，开关双向均符合预期。
- 真实浏览器（Chrome + Playwright）对助手气泡长度逐帧采样：
  `5 → 12 → 72 → 151 → 253 → 308 → 390 → 458 → 487`，确认**逐字渲染**。
- 运行时文案核对：`#mp-key-hint = '已配置 sk-****7af9（留空即保持不变）'`、
  按钮文本 `'设为当前使用'`。

## [2.4.3-fix23] - 2026-09-11（真机连通性验证 + 对话/解释双链路修复）

本副本基线为 fix21。本轮应用 fix22 的对话 Agent 代码修复，并新修一处解释层凭据缺陷。
未包含 fix22 的 README 口径校准与前端图表重排（纯文档/展示层变更，另行同步）。

### 修复（Fixed）

- **🔴 P0 · DeepSeek 配好后对话仍走规则模式（模型"无法连接"假象）**
  `chat_agent.LLMAgent` 使用 langchain 旧 API `create_tool_calling_agent` / `AgentExecutor`，
  而实装 `langchain 1.3.14` 已移除该 API → `ImportError`；工厂的 `except Exception`
  又**静默回退** `RuleBasedAgent`，无任何日志。表现为：Key 有效、网络通畅、依赖齐全，
  但对话永远返回固定兜底文案。
  修复：迁移到 langchain 1.x 新 API `create_agent`（LangGraph 内核），`respond` 读
  `messages[-1].content`；异常区分为 `ImportError` / 其他并打 WARNING，**不再无痕降级**；
  `ChatOpenAI` 显式 `timeout=60 / max_retries=1`。
  `requirements.txt` 补 `langchain-openai~=1.0`，`requirements.lock` 补
  `langchain-openai==1.4.1`（此前未声明，换机重装会再次触发同样的静默降级）。

- **🟠 P1 · Web 界面配置的 Key 对「LLM 决策解释层」不生效**
  `langgraph_coordinator.explanation_node` 以 `LLMExplainer()` **无参构造**，而
  `resolve_llm_credentials` 只支持「显式传参 > 环境变量」——服务进程内并无
  `DEEPSEEK_API_KEY` 环境变量。结果：对话 Agent 已走 LLM，调度内嵌的决策解释却长期
  降级规则模板（日志持续 `source=rule`）。
  修复：`llm_explainer` 新增进程级默认凭据 `set_default_credentials()`，优先级置于
  **显式传参与环境变量之间**（不污染 `os.environ`，可清空）；`backend/server.py` 在
  加载 / 保存模型配置后同步注入。

### 验证（Verified）

- 真机端到端（HTTP 层实测，非推测）：
  - `/api/providers/test` → 连接成功（0.8s · deepseek-chat）
  - `/api/chat`「你好」→ 模型生成回复 2.70s（修复前为规则模板兜底文案）
  - `/api/chat`「解释一下今天的调度策略」→ Markdown 表格分析 8.78s
  - 求解日志：`使用规则模板解释（source=rule)` → `LLM 解释生成完毕：31/32 个数字通过事实回查`
- 离线链路：`create_agent()` 返回 `LLMAgent`（修复前 `RuleBasedAgent`）。
- 单测：`tests/test_llm_explainer.py` + `tests/test_chat_agent.py` 共 23 passed。

## [2.4.3-fix21] - 2026-09-11（代码审查报告 P0×6 + P1×12 闭环）

依据《全量代码审查报告（合并版）》逐条核实后修复。18 项 P0+P1 中：
属实修复 15 项、误报排除 2 项（P1-B6 业务测试已存在、P1-F5 前端 chatHistory 由服务端最近 16 条整体替换无增长）、1 项纳入技术债（P1-F1 全局变量模块化，报告建议渐进式迁移）。

### 修复（Fixed）

**后端安全（P0）**

- **P0-B1 · 登录限流字典无界增长（内存 DoS）**：`_LOGIN_FAILS` / `_LOGIN_LOCKED_UNTIL`
  此前无任何清理机制，攻击者用 1 个 IP + 海量不同 username 可把内存灌到 GB 级。
  现在条目数上限 10000（按插入序淘汰最旧项）+ 后台 sweeper 线程每 5 分钟清理过期锁定记录。
- **P0-B2 · StaticFiles 全目录挂载**：新增 `_GuardedStaticFiles` 扩展名白名单
  （.html/.css/.js/.svg/.png/.ico/.woff2 等），非白名单 403；lifespan 启动时扫描 web/
  目录，发现 .json/.pkl/.py/.env 等敏感类型文件即告警——默认安全，部署误操作不再静默暴露。
- **P0-B3 · 补 HSTS**：CSP 已在先前批次落地（本次顺带移除 script-src 中已无用的
  jsdelivr CDN 白名单）；补 `Strict-Transport-Security: max-age=31536000; includeSubDomains`。

**后端健壮性（P1）**

- **P1-B1 · 上传内存峰值 100MB → 1MB**：分块写入临时文件 + `pd.read_csv(path)` 流式解析，
  替代 `b"".join(chunks)` 全量拼接；临时文件 finally 无条件清理。
- **P1-B2 · DR 触发业务范围校验**：补 target ≤ 10000 kW、subsidy ∈ [0, 20] 元/kWh、
  时段长度 ≤ 8h（此前仅 target>0，curl 绕过前端可传异常值）。
- **P1-B3 · 数据指纹 MD5→SHA256**：截 128 bit（32 hex），消除审计质疑与碰撞隐患。
- **P1-B5 · clear_upload 显式 gc.collect()**：pandas 大 DataFrame 清除后立即归还内存，
  防长期运行"上传-清除"循环内存缓慢增长。

**前端工程（P0/P1）**

- **P0-F1 · 版本号单一事实来源**：`/api/bootstrap` 下发 `version` 字段（源自
  `src/__init__.py`），侧栏副标题动态渲染，消除 v2.4.2 硬编码漂移。
- **P0-F2 · JWT 指纹绑定**：签发 token 时嵌入 User-Agent 指纹（sha256 前 16 hex），
  中间件校验——token 被 XSS 窃取后换环境即失效；无状态实现，旧 token 自然过期淘汰。
- **P0-F3 · 清除上传走统一 API 层**：新增 `API.delete()`，401 时自动弹统一登录层，
  消除裸 fetch 绕过 `_handleResp` 统一错误处理的问题。
- **P1-B4 · ECharts vendor 加 SRI**：`integrity="sha384-…"` 完整性校验，文件被篡改/
  损坏时浏览器拒绝执行。
- **P1-F2 · AI 解释展开器键盘可达**：head 由 div 改为 `<button type="button">`
  （原生 Enter/Space 触发 + aria-expanded），WCAG 2.1 SC 2.1.1 达标。
- **P1-F3 · 页内 tabs 逻辑收敛**：热管理页/需求响应页两处复制的 subtab 切换逻辑
  收敛为 `bindSubTabs(root)` 单一实现。
- **P1-F4 · 删除 priceBands 死代码**：硬编码电价时段且无任何调用，与
  `engineCfg().price_periods` 单一事实来源冲突。

### 已知未处理（评审 P2/P3，纳入技术债迭代）

- P2：JWT jti 黑名单、多 worker 状态外置 Redis、图表实例缓存、轮询动态 setTimeout、
  状态管理分层、CSS 模块拆分、注释清理等 16 项。
- P3：前端单测、ESLint/Prettier、ECharts 按需加载等 4 项。

## [2.4.3-web] - 2026-09-10（Web-only 分发变体）

### 变更（Changed）
- 本包为 **Web-only 变体**：移除 Streamlit 入口 `app.py` 与其依赖（streamlit / plotly / matplotlib），仅保留 FastAPI + 原生 JS 前端（`backend/server.py` + `web/`）。
- 业务层 `src/` 与完整版逐字节一致；`tests/` 全部保留（无一依赖 Streamlit）。
- 启动：`python backend/server.py`（或 `start_web.bat`）→ http://127.0.0.1:8800
- 同步更新 requirements（去掉 3 个不再使用的包）与 README 结构树/技术栈表。

## [2.4.3] - 2026-09-10（上传链路与白屏根因修复）

本轮以「真机复现 → 定位根因 → 收敛实现 → 回归验证」推进，修复 6 项缺陷，其中 3 项为阻断级。
全部结论均由实际运行产生（Streamlit AppTest 无头复现 + Chrome 端到端上传 + 服务端日志对照）。

### 修复（Fixed）

- **P0 · 标准格式上传必定失败**：`adapt_uploaded_data` 的"已是标准格式"分支直接
  `return raw_df` 原样透传，而下游校验要求的是内部字段名
  `price_yuan_per_kwh` / `ambient_temp_c`，UI 与 README 却告诉用户用 `price` / `temp`
  —— 按文档上传 100% 报「缺少必要列」，该入口实际是坏的。
  现在统一做列名归一化（含中英文常见别名），并对缺失的 price/temp 按与另两种格式
  相同的口径补全，同时在弹窗内显式披露"哪一列是自动补全的"。
  *实测：上传文档口径的 2880 行标准文件 → 「已加载 2880 条数据 · 标准格式 · 30天」。*

- **P0 · 上传后页面长时间无响应（表现为卡死/白屏）**：上传数据的电价走的是前端自实现的
  `_default_price_by_hour`，其时段划分与 `PRICE_PERIODS` 不一致，其中含 6 小时连续同价的
  平段，使 MILP 最优解大量退化 —— 实测同一模型，内置电价 7.2s、上传电价 120.1s（撞满
  时限），叠加首屏骨架屏即表现为"卡死"。现将时段划分收敛到单一事实来源（前端只保留价格值
  覆盖能力）。*实测：同一 5 天数据集重跑，MILP 由 120s 降至 33s，页面在 45s 内正常出结果。*

- **P0 · 调度日期控件与真实数据脱钩（换数据即白屏）**：`_resolve_selected_date()` 与
  `render_op_bar()` 对内置数据写死了 `pd.date_range("2024-07-08","2024-07-28")`，
  `server.py` 侧 `default_date()` 写死 `"2024-07-15"`、`/api/bootstrap` 写死同一区间。
  与 `data/load/load_data.csv` 的真实范围（2024-07-01 ~ 07-30）不符：下拉框静默隐藏
  07-01~07-07 / 07-29~07-30；一旦内置 CSV 换成别的日期区间（部署真实数据的常规动作），
  默认日不存在于数据中 → 切出空 `day_data` → 整页内容不再渲染。
  现全部改为从当前生效数据派生（新增 `_available_dates()` / `_default_date_of()`），
  并在控件实例化前清理越界的会话态。

- **P1 · 短数据产出荒谬预测并把求解拖满时限**：滞后特征含 `lag_672`（7 天），历史不足
  8 天时 `dropna` 后训练集为空，XGBoost 仍被强行 `fit`，随后"数据驱动物理修正"因拟合失败
  落入物理公式分支，输出量级失真的修正量。*实测日志：`训练集: 0 条` +
  `物理修正幅度: 27275.8 kW`（正常量级应为数百 kW）。*
  现在：训练样本 < 96 条时显式判定"数据不足"，不训练，降级为朴素基线且不做物理修正，
  降级原因写入 `ForecastResult.fallback_reason`。
  *实测：同一 5 天数据集，修正量归零、预测落在 771~2218 kW 的合理区间。*
  另修 `_physical_correction`：`mode="data_driven"` 未拟合时不再静默换用 `predict_simple`
  的物理公式口径（两者修正强度差一个量级），改为明确不修正。

- **P1 · 告警只生成不消费**：`DailyReport.alerts` 在两个前端均无任何消费点，负荷预测降级、
  DR 事件时间重叠等告警全部静默丢弃，报表上看不出本轮口径已变。
  现在：Streamlit 总览页以 `st.warning` 呈现，`/api/*` 的 `report_dict()` 透传 `alerts`
  并由 Web 总览页渲染警示条；预测异常降级分支也补上了告警（原先只有正常分支写 alerts）。

- **P2 · 两处对外文案与事实不符**
  - 总览页底部残留一条介绍 LangGraph 架构图的说明，但该图已从本列移除 → 悬空引用，
    改为说明本列对比表的口径。
  - 侧栏硬编码「内置演示数据 · 730天」，而随包内置数据实际只有 30 天 → 改为动态统计
    并显示真实区间。

### 变更（Changed）

- **消除双前端重复实现**：新增 `src/data/upload_adapter.py`，把上传格式识别、列名归一化、
  默认分时电价三处逻辑收敛为唯一实现，`app.py` 与 `backend/server.py` 均改为委托调用
  （此前两份实现已实际分叉：标准格式分支一方透传、分时电价两方各写一套时段）。
- **求解缓存键加入电价时段划分规则版本**（`PRICE_RULE_VERSION`）：键里原先只有价格数值、
  不含时段划分，口径调整后旧缓存会被错误复用。版本号做任何一次时段口径调整时必须 +1。

### 验证（Verified）

- 全量 pytest（含 slow）：通过，无回归。
- Chrome 端到端上传（NREL ComStock 5 天 / 标准格式 30 天）：上传 → 确认 → 重算 → 出结果
  全链路无异常、无长时间无响应。
- 修复前后日志对照：`训练集 0 条 + 修正 27275.8kW + 求解 120s` → `显式降级 + 修正 0.0kW + 求解 33s`。

## [2.4.2] - 2026-09-10（方案C：演示数据兜底 + 显式标注 + 欢迎页可选上传）

### 新增（Added）
- **上传弹窗分阶段进度条**：`upload_dialog()` 内以 `st.progress` 替换单行 spinner，
  按「📥 读取文件字节流 → 📖 解析 CSV（显示 MB）→ 🔍 格式识别与字段映射（显示 行×列）
  → ✅ 校验必要字段」四阶段推进，完成后撤条显示 success；缺列/解析失败时清条再报错。
- **欢迎页可选上传入口**：「进入系统」下新增「📂 上传我的数据（可选）」次级按钮 +
  caption「不上传则使用内置演示数据」；点击后经 `_open_upload_after_enter` 标记进入系统，
  主脚本侧自动打开现有 `upload_dialog()`（沿用 `_upload_dialog_closed` 主脚本重跑机制）。
- **演示数据显式标注（3 处）**：新增模块级 `is_demo_data` 标记——侧栏 caption 改为
  「📊 内置演示数据 · 730天 · 上传自有数据后自动切换」；总览页标题下新增
  「当前结果基于内置演示数据（合成负荷）」caption；README 新增「数据说明」小节
  （合成数据来源声明 + 三种上传格式说明）。缓存切换 / 格式识别 / DR 流程零改动。

## [2.4.1] - 2026-09-09（P1 收尾批次，与前端修复批次并行）

后端遗留 P1 三项收尾（工程保障团队核查后修复；仅动后端文件，web/ 由前端修复批次独立处理）。

### 修复（Fixed）
- **#17 print→logging 收尾**：src/agents 与 backend 共 **89 处 print 迁移**至统一 logger
  （AST 语义等价转换：单参数直传、多参数 `print(A,B)` → `" ".join(...)` 保持空格分隔语义；
  含 ⚠/失败/异常 的消息自动升为 WARNING；首启口令提示保留控制台可见性）。
  `data_generator.py` 的 6 处 CLI 输出有意保留（终端工具体验）。
- **#19 app.py 侧 chat_history 环形上限**：新增 `_trim_chat_history()`（上限 200，与 server.py
  侧对齐），两处 append 后裁剪——消除长会话内存缓慢增长。
- **#20 thermal pe 结果磁盘缓存**：`_compute_pure_econ()` 结果落盘（v2 dict 格式 +
  `cache_security` HMAC 签名通道，受磁盘 LRU 50 个/1GB 统一管理）——服务重启后同参数
  免重算 120s MILP；缓存键补数据指纹（fp8），换数据不碰撞。磁盘读写失败均降级重算并告警。
  （完整异步化=后台任务+前端轮询需改 web/pages.js，待前端修复批次合并后在 v2.4.2 处理。）

### 验证（Verified）
- 全部改动 `py_compile` 通过；pytest 快测层 **55/55 passed**（无回归）。
- 迁移后日志真实落盘 `logs/app.log`（UTF-8，RotatingFileHandler 生效）。

### 品牌与前端（Added/Fixed）—— 方案 A「汐储 TideShift」落地 + 前端 UI 评审 P0 修复
- **品牌重塑**：中文名「汐储」、英文名「TideShift」，tagline「观峰如潮，向谷而储」。
  新 logo = 渐变圆角底 + 峰谷波形 + 金色闪电（内联 SVG，零图片依赖）。
  替换点：欢迎页 logo/标题、web 侧栏品牌区、favicon（SVG data-URI）、顶栏标题、
  Streamlit 侧栏标题（顺带修复其版本号仍写 v1.2 的漂移）、README 标题。
- **欢迎页改版**（Streamlit 版）：
  - 修复垂直假居中（margin:auto 原加在每个子块致空隙均分 → 改为首块/末块 auto）
  - 双光斑背景（主题色 radial，浅/深主题自动适配）
  - 6 张卡片一体化（按钮上圆角 + 说明 caption 下圆角贴合，hover 上浮）
  - 技术徽章语义分色（绿/蓝/琥珀/青/粉）
  - 进入按钮胶囊化；新增 footer（运行状态 · 版本 · 技术栈 · tagline）
- **前端 UI 评审 P0 全修**：
  - P0-1 移动端首屏死锁：窄屏初始化强制收起 sidebar + 点遮罩关闭 + topbar 提升至遮罩之上
  - P0-2 移动端聊天面板 0 宽溢出：改右侧 fixed 抽屉（340px/88vw，transition 滑入）
  - P0-3 热管理页电价图例硬编码：改从 `engineCfg().price_periods` 动态渲染，未配置时显示占位不编造
  - P0-4 充放电柱同色：放电改 `p.discharge`
- **评审 P1/P2 快速项**：错误态不再渲染 `e.stack`（改 message + 重试按钮，堆栈进 console）；
  `.btn:disabled`/`:focus-visible` 补样式；登录浮层脱离令牌的 `--bg-root/--radius-md` 改回
  `--bg-page/--radius`；轮询空闲退避（900ms→约4.5s 一次）+ 自动补跑指数退避上限 3 次（防重试风暴）；
  ECharts 1.03MB vendor 本地化（`web/vendor/`，内网/离线可用，去除 jsdelivr CDN 依赖）；
  web 侧栏版本号 v2.3.1 → v2.4.1。
- 验证：4 个 JS `node --check` 通过、app.py 编译通过、快测层 55/55 全绿。

## [2.4.2-b] - 2026-09-10（运行时修复批次：执行流图 / 上传弹窗 / 缓存自愈 / 演示开关）

> 编号说明：与上一节 `2.4.2` 同为本日两批独立修复，原文档两节编号重复，此处按批次拆分为 `-b`。

以下条目均为 v2.4.1 zip 打包后、实际运行验证阶段发现并修复的问题。

- **修复：概览页 TypeError 假死（坏磁盘缓存 + margin 参数冲突）**：
  1. 进入总览页命中 `.solve_cache` 旧坏条目（viz=None/旧结构，缺 time_index），
     恢复成 `_CachedCoordinator(None)` 后在 `viz["time_index"]` 处 TypeError。
     修复：`_load_disk()` 增加 viz 合法性校验（必须为 dict 且 time_index 非空），
     坏条目按未命中处理触发真实重算；渲染前增加兜底自愈（清 session + 内存缓存后重跑一次，
     `_viz_rescue_rerun` 防循环）。
  2. LangGraph 执行流图 `update_layout(..., margin=..., **PLOT_COMMON)` 与 PLOT_COMMON
     内置 margin 键冲突 → `got multiple values for keyword argument 'margin'`。
     修复：margin 移出首次调用，按项目既有模式（fig_sched 同款）二次 `update_layout` 覆盖。
     已离屏 exec 图代码块验证通过。
- **新增：登录门演示模式开关**：`ENERGY_DEMO_NO_LOGIN=1` 环境变量可跳过 Streamlit 登录门
  （`_require_login()` 入口短路，返回 `{"sub":"admin"}`），用于本地演示/内网试用。
  安全整改 🔴#2 逻辑不变：默认（不设变量）仍强制登录，正式部署禁止开启。
- **修复：上传弹窗出现两个「浏览文件」按钮（CSS 选择器过宽）**：
  file_uploader 中文化规则误用 `[data-testid="stFileUploader"] button` 无差别命中 uploader 内
  全部按钮。Streamlit ≥1.48 选中文件后文件行还渲染 ×删除（stBaseButton-minimal）与
  +添加（stBaseButton-borderlessIcon），被 `font-size:0 + ::after"浏览文件"` 伪装成第二个
  「浏览文件」胶囊，且真实删除入口被藏掉。收窄为
  `[data-testid="stFileUploaderDropzone"] button:not(...minimal):not(...borderlessIcon)`
  （浅色主题覆盖同步收窄）；× / + 恢复原图标，主上传按钮中文化不受影响。
  已用无头浏览器对 Streamlit 1.60 真实 DOM 双态（未选/已选）验证：选中态两个 chip 按钮
  `::after: none`，未选态主按钮唯一「浏览文件」。
- **概览页架构图重画（去虚构拓扑）**：原「调度协调Agent 星型分发」Plotly 散点图与真实实现不符
  （真实系统无独立协调 Agent，各节点由 langgraph_coordinator 的 StateGraph 串排）。
  重画为与 `src/agents/langgraph_coordinator.py: build_scheduling_graph()` 完全一致的
  LangGraph 执行流：START → init → load_forecast → storage_optimization → dr_handler
  ⇄（条件边自循环：还有DR事件）→ finalize → explanation → END；边上标注传递数据
  （参数·电价 / 预测负荷曲线 / MILP调度表 / DR执行结果 / 汇总报告），节点 hover 显示真实节点 ID，
  图下 caption 注明与源码一致性。

## [2.4.0] - 2026-09-09

全面代码审核整改（对应《储能调度系统 v2.3.1 全面代码审核报告》50 项发现）。

### 修复（Fixed）——🔴 严重 9 项
- **密钥分发**：补 `.gitignore`（config/、.solve_cache/、*.pkl、.env 等）；删除随包分发的 `.solve_cache/.cache_secret` 与缓存文件（密钥轮换：重启自动生成新密钥，旧缓存全部失效）
- **Streamlit 裸奔分叉**：app.py 接入登录门（共用 backend/auth.py 的 AuthStore + JWT）；模型配置读写统一走 `src/services/model_config_service.py`（api_key Fernet 加密落盘、读盘解密、输入框不回填、留空保留原 Key）；`_test_llm_connection` 接入 SSRF 防护
- **默认口令**：首启生成随机强口令打印控制台（可 `ADMIN_INITIAL_PASSWORD` 覆盖），`admin/admin123` 消失；`must_change=true` 时中间件强制拦截（仅放行改密接口）
- **全局单例会话串扰**：AppState 按 JWT sub 拆分（contextvar 注入 + TTL 12h + 100 会话上限 + LRU 淘汰），chat 回写纳入会话锁；未认证上下文回退默认实例
- **MILP 状态不校验**：`optimize()` 求解后立即校验——Infeasible/无可行解显式抛错；超时拿到可行解降级为次优解并置 `time_limit_hit`；`soc_values` 提取补 `or 0.0`（原全函数唯一缺失处，None 会导致 object 数组）；`solver_status/time_limit_hit/mip_gap_pct` 透传 `report_dict`，前端显著标注"次优解"
- **负荷预测数据泄漏**：`predict()` 先剔除预测日再训练 + "预测日不在训练集"断言——MAPE 回归泛化误差
- **安全模块零测试**：新增 test_auth_security / test_cache_security / test_server_api（JWT 篡改/alg 混淆/过期、篡改缓存拒绝、must_change 拦截、登录限流、SSRF 黑名单、会话 401）
- **相对路径 import 崩溃**：data_loader 默认数据目录改 `Path(__file__).parents[2]/"data"`，任意 CWD 可启动
- **上传 DoS**：Content-Length 预判 + 1MB 分块流式读，累计超限即断

### 修复（Fixed）——🟠 高 17 项（节选）
- 缓存密钥移出缓存目录（config/.cache_secret，可 `ENERGY_CACHE_SECRET_FILE` 覆盖）；pickle 换受限 Unpickler（模块白名单）；磁盘缓存 mtime LRU（50 个/1GB）；密钥生成加 O_EXCL 锁（P0-47）
- 缓存指纹改 pandas 内容哈希（删除 id() 分支）；伪造数据治理：删除硬编码"15:45 驳回"日志、误差直方图无实际数据时返回空 + `error_hist_synthetic` 标注
- DR/负荷预测 Agent 统一 `active_config()`（修复配置分叉）；衰减模型/协调器 clip 边界改 soc_min/soc_max 并统计越界步数；finalize 补传 `energy_balance_error_kwh`
- `highspy` 补入依赖，HiGHS 回退 CBC 必打 WARNING；依赖 `~=` 兼容 pin + `requirements.lock` + `.python-version`
- 接入 logging + RotatingFileHandler（logs/app.log），求解异常 `exc_info=True` 落盘
- 登录限流（IP+账号，5 次失败指数退避锁定）；`compare_digest` 前 encode 修复中文用户名 500
- 双前端供应商配置抽 `src/services/` 共享服务层（11 处重复中最安全关键的一组）；安全响应头中间件（CSP/XFO/nosniff）
- thermal 页 single-flight 锁；`_SOLVE_MEMO`/`_SOLVED_KEYS`/chat_history 加上限；删除 `_SOLVE_REGISTRY` 死代码

### 修复（Fixed）——🟡/🟢（节选）
- 热模型 off-by-one：末步温度纳入最高温统计、产热与本步功率对齐；`estimate_temperature_rise` 充电符号与 `compute_heat_generation` 自洽
- big-M 按 mid/thr 值域收紧（M=2000 → ~0.7/500）；DR 硬约束超额定功率钳制告警；全平电价零除保护；衰减模型 NaN SOC/零 DoD 显式报错
- 魔法数字注释/配置化（SOC 能量折算取配置容量、58=14:30、DR 年化系数）；`dark-dashboard` 补 .png 扩展名；散落文件归位 tests/fixtures/；补齐 6 个 `__init__.py`；README 结构树重写

### 新增（Added）
- 测试基础设施：pytest.ini（slow 标记，PR 快测/nightly 全量）、conftest.py、requirements-dev.txt、GitHub Actions CI
- 新测试 5 个文件 22 项：auth/cache/server 安全 + ML 生产默认路径（含泄漏防护自检）+ 数值边界
- `.env.example`（ENERGY_HOST/PORT/LOG_LEVEL、密钥与 SSRF 白名单变量）；host/port 环境变量化

## [2.3.1] - 2026-09-09

欢迎页居中与顶栏图标贴边。

### 修复（Fixed）
- 欢迎页内容改为视口正中央：welcome-mode 下主容器 flex 化，子块 margin-block:auto 垂直居中（720p 实测中点 360=360）；内容超高（如 640x480）时 auto 归零自然回退顶部并保留 24px 呼吸留白，可正常滚动，任何窗口尺寸不错位
- 对话栏展开时顶栏三个图标（调度助手/主题/收起）紧贴面板左缘（间距 4px）：删除与主容器避让叠加的二次 margin-right:404px（此前图标组被推到页签旁，与面板之间空出 424px）；删除后页签反而全部可见

## [2.3.0] - 2026-09-09

欢迎页与默认主题。

### 新增（Added）
- 欢迎页：每个会话首次访问展示，含项目名称、简要介绍（技术栈徽章）与 6 个功能模块直达入口（点击卡片切换到对应页面）+ 进入系统按钮；进入后本会话不再显示
- 欢迎页独立注入主题属性（位于侧栏 JS 之前 stop，避免主题变量落到深色 fallback）

### 变更（Changed）
- **默认主题改为浅色模式**（_theme_css / data-theme / 设置页恢复默认 / web 版 index.html 与 api.js 共 6 处默认值统一），顶栏按钮与设置页的主题切换功能保持不变

## [2.2.2] - 2026-09-09

顶栏布局重构。

### 变更（Changed）
- 左右边栏收起按钮全部移入中间区 top 栏：侧栏按钮在 logo 之前（最左），对话栏按钮在最右（主题按钮之后），四角悬浮按钮消失
- 右侧对话栏与左边栏等高：top 从 107px（导航栏底边）改为 0，与左侧栏同为全视口高
- 对话栏展开时 top 栏自适应：右侧按钮组避让 416px，logo/标题/运行中暂时隐藏，页签用 safe center + 横向滚动保证 1080 视口可用；收起后恢复完整顶栏

## [2.2.1] - 2026-09-09

UI 精简版。

### 移除（Removed）
- 求解成功后的"✅ 调度完成"状态条：st.status 包进 st.empty 宿主，求解成功即整体移除（失败时保留以便查看错误上下文）
- 缓存命中的"✅ 命中结果缓存…"说明文字与"⚡ 命中结果缓存，秒开"toast（缓存机制本身不变）
- 设置页"系统信息"区块（含陈旧 v1.0.0 版本行）；web 版同步移除对应区块与 /api/system-info 拉取

## [2.2.0] - 2026-09-09

安全与一致性加固版（对应《代码审计问题清单》第二批、第三批）。

### 安全（Security）
- **P0-02** 全部 `/api/*` 接口启用 JWT 认证（HS256，标准库实现，12h 过期）：新增 `backend/auth.py`，HTTP 中间件统一拦截，静态资源与 `/api/auth/login`、`/api/system-info` 豁免；前端登录浮层（localStorage 持久化 token，401 自动重弹）；账户 `config/auth.json`（PBKDF2-SHA256 200k 迭代），首次启动自动创建 admin/admin123 并提示改密，`/api/auth/change-password` 支持修改
- **P0-02** LLM API Key 落盘加密：`config/model_providers.json` 仅存 `api_key_enc`（Fernet，密钥 `config/.api_secret` 0600），内存与运行时不受影响；`GET /api/providers` 脱敏回传（`has_key` + `api_key_masked`），保存时空 Key 按供应商 id 保留原密钥，测试连接支持脱敏回退
- **P0-04** CONFIG 不可变化：4 个配置 dataclass 改 `frozen=True`，求解时经 `replace()` 构建快照并注入 `use_config()`（线程隔离 thread-local），5 处全局赋值点全部移除，并发求解参数互不污染
- **P1-05** 上传校验：50MB 上限、时间戳可解析且升序、最少 96 点、负荷/电价/温度数值范围检查，违规返回 400 与明确提示
- **P1-06** `/api/params` Pydantic 字段校验：SOC/额定功率/电价/XGBoost 超参范围与 `soc_min < soc_max` 组合校验，越界返回 422（前端 detail 已格式化为可读消息）
- **P1-07** DR 重叠防护：手动触发时校验 HH:MM 格式/时间顺序/目标为正，与已有事件重叠返回 409 与重叠明细，前端确认后 `force=true` 强制叠加
- **P1-10** 前端 XSS 审计补漏：`pr.id`、DR 事件时段/历史、对比表策略名等 5 处动态插值补 `esc()`；对话/错误栈/模型名此前已转义

### 修复（Fixed）
- **P1-13** DR 热安全校验全天化：`_check_thermal_safety` 由仅校验 DR 窗口改为取全天温度包络最大值，捕捉 DR 结束后热惯性超调（τ≈4.2h），新增 `window_max_temp`/`overshoot_note` 字段与 `tests/test_dr_thermal_overshoot.py`（2 例）
- **P1-14/P1-15** 展示同源化：前端（web）热参数与电价时段改为读取 `/api/bootstrap` 下发的 `engine_config`（来自 CONFIG/PRICE_PERIODS 单一来源）；app.py 电池页/设置页硬编码的陈旧热参数（65 kJ/K/0.035 K/W/0.8 mΩ，与真实值 15000/0.001/18 不符）与过时电价时段全部改为 CONFIG/PRICE_PERIODS 渲染

### 验证
- pytest 47/47 通过（8m16s，含 2 个新增热安全测试）
- 真机实测：未登录 401 / 登录 200 / Key 落盘密文无明文 / GET 脱敏 / 上传 50 行拒 96 行过 / 参数越界 422 / DR 重叠 409→force 200 / 设置页热参数与电价时段与引擎一致

## [2.1.0] - 2026-09-09

安全加固版（对应《代码审计问题清单》"立即修复"批次）。

### 安全（Security）
- **P0-01** 磁盘求解缓存改为 HMAC-SHA256 签名读写（新增 `src/utils/cache_security.py`，server.py 与 app.py 共用），篡改/投毒的缓存文件验签失败按未命中处理，消除 pickle 反序列化任意代码执行风险
- **P0-03** `/api/providers/test` 增加 SSRF 防护：仅允许 http/https 与 80/443 端口，拒绝内网/环回/链路本地/元数据地址；放行名单可用环境变量 `LLM_TEST_ALLOW_HOSTS` 扩展

### 修复（Fixed）
- **P1-11** `requirements.txt` 补齐 FastAPI 运行依赖（fastapi / uvicorn / python-multipart / pydantic），全新环境一条命令可启动
- **P1-12** `start_web.bat` 去除开发者个人路径，改用 PATH 中的 python；新增 `start_web.sh`

### 变更（Changed）
- **P1-01** 版本标识统一：`src/__init__.py` 的 `__version__ = "2.1.0"` 为唯一来源，`/api/system-info`、前端品牌栏、README 同步读取/更新
- 新增本 `CHANGELOG.md`

### UI（v1.2.4，同日早前）
- 全站 UI 巡检 11 项修复：对比度（H2/H3）、电池页 tab 图表零尺寸（H1）、冷启动缓存重放崩溃（H4）、间距/控件/字号令牌化（M1/M2/M3）、空态（M4）、图标溢出（L1）、禁用态（L2）、图表小字（L3）

## [1.2.0] - 2026-09-08

- LLM 决策解释层（`src/agents/llm_explainer.py`）：事实摘要 + 数字回查 + 降级链
- LangGraph 图新增 `explanation` 节点
- 顶部真实 tab 导航 + 求解进度条

## [1.0.0]

- 首个公开版本：MILP 峰谷套利 + 需求响应 + RC 热模型 + SOC 加权寿命衰减 + Streamlit 前端
