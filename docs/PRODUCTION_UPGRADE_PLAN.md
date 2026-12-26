# TideShift 生产级转变详细工程升级文档（Production Upgrade Specification）

- 文档版本：v2.1（可行性核验修订版）
- 仓库基线：`origin/main @ 2c7d717` + 本地生产化加固改动（含 `middleware.py` `import os` 止血与 Phase 0-A 落地）
- 当前状态（2026-12-26 补充）：软件层 P0–P3、v3.0 Batch 1–4 整改与 Docker 双容器 `pymodbus 3.17.0` 真 TCP HIL 闭环已合入 `main @ b7a1cf8` 并通过 CI `hil-smoke` 门禁；现场 30 天影子模式待真实场站执行。
- 编写日期：2026-12-26
- 适用范围：TideShift 核心架构演进、代码重构、协议联调、结算对账、长稳验证与现场试运行交付

---

## 目录

1. 定位收敛、合规红线与诚实标注体系
2. 现状代码基线核查（已完成纠偏 vs 9 项真实断层）
3. 目标生产级轻量架构与安全分区设计
4. 边缘控制子系统详细设计（1s IPO + SunSpec 123/124 + HIL）
5. 存储层与双时间轴（Beliefs）数据模型设计
6. 市场规则包（广东 2026）与双账本结算规范
7. 去完美预知的 Walk-Forward 回测与求解器稳健性设计
8. 安全、鉴权、容器与 AI 副驾驶护栏设计
9. 分阶段实施 Backlog（P0–P3，10–12 周研发 + 30 天影子模式硬日历期，共 13–16 周）
10. 长稳压测（72h Soak）、CI 门禁与 FAT/SAT 投运验收清单
11. 明确“不做什么”范围红线与投产 8 问终审

---

## 1. 定位收敛、合规红线与诚实标注体系

### 1.1 现阶段综合评估与目标定位

基于对仓库代码的逐项核查（实际测试文件 **48 个 `test_*.py`**，顶层共 **52 个**文件，递归共 **59 个**文件），TideShift 在离线建模严谨度上已显著高于常规原型项目，但综合工程成熟度仍为 **1.875 / 5.0**（8 维度等权总分 15.0 / 40.0）。造成“Demo 感”的本质不是前端界面或 Agent 数量，而是四大结构性断点：**算控断裂（只算不下发）、协议未闭环、跨安全区单进程混跑、财务与回测口径失真**。

面向单人或小团队维护的 Python 开源项目，本升级方案不引入重型分布式组件，而是将目标明确收敛为：

> **预生产闭环验证平台（Simulation- & Protocol-Verified EMS）**：在本地零外部重中间件的前提下，打通“1s 边缘协议控制（SunSpec Modbus HIL）+ 15min 跨午夜滚动 MPC + 双时间轴真落库 + 现金/经济双账本对账 + 72h 长稳压测”，使代码库具备直接进入工商业储能现场 **FAT -> SAT -> 30 天影子模式（Shadow Mode）** 试运行的工程条件。

### 1.2 安全与法规红线（强制写入 README 与部署手册）

1. **软实时调度与硬件保护的责任切分**
   - TideShift 仅承担 **L1（1s 级软实时功率跟踪、防逆流、15min 滑窗需量压线）** 与 **L2（15min 级经济滚动优化）**。
   - 依据强制性国家标准 **GB 44240-2024**（2025-08-01 施行）与 **GB/T 46261-2025**（2026-09-01 施行），毫秒级电池过压/欠压/过流/过温脱扣、热失控探测与消防联动、并网防孤岛保护、硬件急停回路**必须完全由硬件 BMS、PCS 固件、继电保护装置及消防主机独立执行**，严禁宣称由 Python/Web 进程替代。
2. **电力监控系统安全防护分区（发改委 2024 年第 27 号令）**
   - 《电力监控系统安全防护规定》（2024-11-25 审议通过，2025-01-01 施行）明确将储能电站监控系统、虚拟电厂监控系统纳入监管，要求生产控制大区（安全 I/II 区）与管理信息大区（安全 III/IV 区）实施横向隔离与纵向认证。
   - 工程落地要求：**联网调用外部 LLM API、承载 Web UI 与用户会话的 `tideshift-api` 进程，绝对禁止直接 import 或连接现场 Modbus 控制网**；必须通过独立边缘控制进程（无公网出向）解耦。

### 1.3 四级模块成熟度与数据源诚实标注

借鉴 `vinerya/virtual-power-plant` 实践，所有核心模块在代码 docstring、`/api/health` 响应与前端状态徽章中强制携带成熟度标签与数据源标识（`LIVE` / `SIMULATED`）：

| 成熟度等级 | 工程准入标准 | 当前归属模块 | 升级后目标归属 |
| :--- | :--- | :--- | :--- |
| `production-grade` | 经实机或高保真 HIL 协议闭环、72h Soak 压测、安全审计与双账本核对通过 | 暂无 | P2–P3 完成后：Edge IPO、SunSpec 驱动、双账本结算、MILP/MPC 核 |
| `beta` | 核心数学/业务规则完整且具备完善单测，但未完成全链路持久化或长稳验证 | MILP 优化引擎、L1 `EdgeControlLoop`、RBAC/哈希链审计 | 广东 2026 规则包（待 233 号原件复核 `R1/R2` 后升级） |
| `simulated` | 依赖本地仿真器或公开历史数据集验证，未接入真实逆变器/电网主站 | 无（待建） | `hil_bess_modbus.py`、广东 DR/VPP 仿真主站 |
| `research / stub` | 仅协议字典拼装或概念验证，严禁用于生产控制 | `iec104_adapter.py`、`ocpp_adapter.py` | 保持 `stub` 标注，不作为生产卖点 |

---

## 2. 现状代码基线核查（已完成纠偏 vs 9 项真实断层）

### 2.1 本轮已完成并验证通过的前置纠偏（含 v2.1 止血与 Phase 0-A）

以下基础加固改动连同 v2.1 核验修复（`backend/middleware.py` 补回缺失的 `import os` 并补单测、`src/adapters/modbus_tcp.py` 看门狗修复、`backend/state.py` `ENERGY_CONFIG_DIR` 与 `sub` 隔离原子写）均须以自动化回归验证：

1. **DR 结算窗口抵消与超额封顶（`src/models/dr_cbl.py`）**：去除逐时段 `np.maximum(0.0, cbl_w - net_load_w)` 截正逻辑，改为窗口内带符号净偏移汇总（防止正负波动被截正后系统性高估补贴），新增 `max_settlement_ratio=1.20` 补贴封顶。
2. **526 号文高负荷率 9 折与 HVAC 关口口径（`src/utils/config.py`, `src/utils/demand_charge.py`）**：落地发改价格〔2023〕526 号“月每千伏安用电量 >= 260 kWh 时需量电价按 90% 执行”（输出 `BasicCharge.discount_applied`），并新增 `grid_import_kw(..., hvac_kw=...)` 统一关口负荷计算。
3. **Compose 端口与口令收敛（`docker-compose.yml`）**：可选 `redis` / `timescaledb` 端口收敛至 `127.0.0.1` 监听，移除默认弱口令 `change-me-in-prod`，强制 `${POSTGRES_PASSWORD:?...}` 环境变量校验。
4. **登录限流状态外置（`backend/middleware.py`）**：在配置 `REDIS_URL` 时自动切换 `build_state_store()`（`RedisStateStore`），未配置时保留加固内存回退；**v2.1 已修复此前缺失 `import os` 导致的 `NameError` 并补充双分支单测**。
5. **L1 边缘控制循环基础框架（`src/engine/edge_control_loop.py`, `tests/test_production_hardening.py`）**：落地 `manual`/`shadow`/`auto` 三态控制、BMS 允许功率包络钳位、`idempotency_key` 幂等、TTL 过期回落与回读偏差告警，并真实调用 `adapter.write_power_setpoint()`。

> 核实澄清：仓库中 1583 号文 40% 合同需量下限已在 `src/utils/demand_charge.py:53-56` 实现；`docker-compose.yml` 中的 Redis/TimescaleDB 原本位于可选 `profiles` 下且 `RedisStateStore` 已存在于 `src/services/state_store.py`。

### 2.2 代码核实仍待修复的 9 项核心断层（精确到文件与行号）

| 编号 | 严重度 | 核实文件与位置 | 根因分析 | 生产环境后果 |
| :--- | :--- | :--- | :--- | :--- |
| GAP-01 | **P0（v2.1 已修）** | `src/adapters/modbus_tcp.py:107, 127-135` | 原 `read_telemetry()` 在读寄存器前刷新 `self._last_hb`；`write_power_setpoint()` 中 `del ttl_s, actor` 且先读遥测再传心跳。 | v2.1 已将心跳刷新后置至全量解码成功，前置采样 `pre_hb_age` 参与看门狗判定并校验 `ttl_s > 0`（兼容 `watchdog_timeout_s=60.0`）。 |
| GAP-02 | **P0（v2.1 已修）** | `backend/state.py:85-86` | 原 `_user_config_path()` 硬编码 `os.path.join(ROOT, "config", "user_config.json")`，忽略 `ENERGY_CONFIG_DIR` 与用户维度。 | v2.1 已支持 `ENERGY_CONFIG_DIR` 与按 `sub` 隔离（`admin`/空沿用 `user_config.json`），并使用临时文件 + `os.replace()` 原子写。 |
| GAP-03 | **P0** | 前端认证模块 & `Dockerfile` | JWT 有效期 12h 且存 `localStorage`；`Dockerfile` 以 `root` 运行、使用 `requirements.txt`（未用仓库已有 `requirements.lock`）及 editable 安装；未跟踪快照 `evidence/20261225-AUDIT-01/sandbox/backend/auth.py` 命中 2 处测试口令（`docs/**/*.md` 与 `evidence/**/*.{md,json}` 未命中）；`README.md` 版本徽章（4.0.0）与 `src/__init__.py`（4.3.2）不一致。 | XSS 可直接窃取长效令牌；容器逃逸面过大；镜像构建不可复现。 |
| GAP-04 | **P1** | `config/tideshift_ts.sqlite` & `backend/routers/engine_core.py` | 实测数据库仅 `audit_log=13` 行，`meter_series`/`dispatch_runs`/`mpc_shadow_log`/`sensors`/`sites`/`beliefs` 全部为 **0 行**；`engine_core.py:121` 审计 `actor` 硬编码 `"session"`（L293/L436 已改 `getattr(request.state, "user", "session")`）。 | 重启后运行记录全丢，无法审计“决策时刻系统究竟看到了什么数据”。 |
| GAP-05 | **P1** | `backend/routers/engine_core.py:89, 108-121` & `src/engine/mpc_runner.py:370` | `/api/mpc/backtest` 切单日、硬编码 `mode="shadow"`、未传 `forecast_loads`/`dr_events`，导致 `mpc_runner.py` 走 `l_fc = l_act.copy()` 完美预知，且跨日截断丢失终端 SOC 价值。 | 回测收益虚高，完全不能代表真实样本外表现。 |
| GAP-06 | **P1** | `src/engine/billing_reconciler.py` & `src/models/battery_degradation_model.py` | 现金账单混入内部电池折旧 `deg_total`；不完整日被静默丢弃且每日重置 SOC；日历老化默认关闭（`enable_calendar_aging=False`）；主 MILP 电网取电平衡式未强制纳入 `P_hvac_kw`。 | 优化目标电费与财务实收账单口径不一致，无法和供电局月账单对平。 |
| GAP-07 | **P1** | `src/adapters/` & `src/engine/edge_control_loop.py` | 缺少 SunSpec Model 123/124 标准寄存器驱动（含 `InOutWRte_RvrtTms` 硬件超时释放与非阻塞回读校验）以及可重复故障注入的 HIL 物理仿真器。 | 无法捕获 `pymodbus` 3.6–3.9 静默丢写，也无法做真实 TCP 闭环与 FAT/SAT 预演。 |
| GAP-08 | **P2** | `backend/routers/dr_chat.py` & AI 解说模块 | `/api/chat` 与 `/api/chat/stream` 直接拼接 `{type(e).__name__}: {e}` 存在异常信息透传风险；历史体检证据出现“降低 -216.8%”类符号反转；缺少将人工排班/检修口头信息转为结构化约束的安全通道。 | 运维人员无法信任 AI 报表，且节假日/停产日纯曲线预测必然大幅失真。 |
| GAP-09 | **P2** | `src/utils/demand_charge.py:185` & `evals/benchmarks/comstock_benchmark.py` | 注释记录本机 HiGHS 连续求解第 13 个模型曾抛 `MemoryError: bad allocation`（待用当前版本复跑 200 次基准验证）；ComStock 基准默认走 `builtin-demo` 且含 `day_peak_kw` 全天前瞻泄漏。 | 长期无人值守运行可能存在内存累积崩溃风险；基准对比缺乏说服力。 |

---

## 3. 目标生产级轻量架构与安全分区设计

### 3.1 架构设计原则

1. **默认零重中间件**：单站/开发/评估模式默认使用 `SQLite (WAL 模式) + 本地进程`，保持 `pip install` / 单机一键可跑的开源优势。
2. **生产可平滑切换**：通过环境变量 `DATABASE_URL`（PostgreSQL/TimescaleDB）与 `REDIS_URL` 切换为多站生产部署，业务代码面向统一 Repository 接口编程。
3. **进程级安全分区**：即使部署在同一台工控机上，也强制拆分为 `tideshift-edge`、`tideshift-planner`、`tideshift-api` 三个职责单一的进程，物理/网络权限最小化。

### 3.2 系统拓扑与数据流

```text
+-----------------------------------------------------------------------+
|  生产控制区（安全 I/II 区 / 现场边缘工控机，禁止公网出向）                  |
|                                                                       |
|  [tideshift-edge] (1s IPO 实时循环进程)                                |
|    |-- SunSpecModbusAdapter (Model 123/124, TCP 502)                  |
|    |-- ReadOnlyMeterAdapter (关口表/预留 DL/T 645 网关映射)             |
|    |-- PriorityStack (P0急停 -> P1 BMS包络 -> P2防逆流/需量 -> P3 DR -> P4 L2) |
|    |-- Local SQLite WAL (遥测缓存 / 离线安全计划 / 命令状态机)            |
+---------------------------+-------------------------------------------+
                            | 单向只读遥测上报 + 签名/带TTL计划拉取
                            | （严禁管理区直连 Modbus 端口）
+---------------------------v-------------------------------------------+
|  管理信息区（安全 III/IV 区 / 云端或站控管理服务器）                       |
|                                                                       |
|  [tideshift-planner] (15min 滚动 MPC Worker)                           |
|    |-- 跨午夜 36-48h 滚动视界 + 终端 SOC 影子价格                        |
|    |-- 子进程隔离 HiGHS 求解 + 不可行/超时确定性规则降级                  |
|    |-- 写入 beliefs / dispatch_runs / mpc_shadow_log                  |
|                                                                       |
|  [tideshift-api] (FastAPI Web / Auth / Billing / AI Copilot)          |
|    |-- HttpOnly Cookie 鉴权 + RBAC + 哈希链审计                         |
|    |-- CashBillStatement & ProjectEconomicsReport 双账本 API          |
|    |-- 只读 AI 副驾驶 + 确定性数字校验器 + 人工排班确认卡片               |
+-----------------------------------------------------------------------+
```

---

## 4. 边缘控制子系统详细设计（1s IPO + SunSpec 123/124 + HIL）

### 4.1 1s IPO 控制循环（借鉴 OpenEMS）

每一秒严格执行四个不可重入阶段，单周期内 Process Image 冻结只读，避免异步读写竞态：

1. **Phase 1 — INPUT（遥测采集与心跳判定）**
   - 读取关口电表 `P_pcc_kw`、HVAC 辅电 `P_hvac_kw`、PCS 实时功率 `P_pcs_kw`、BMS `soc` / `soh` / `max_cell_temp_c` / `allowed_charge_kw` / `allowed_discharge_kw` / `fault_bitmap`。
   - **修复 GAP-01 的铁律**：仅当本次 Modbus 读包无异常、CRC/范围合法且非全零假数据时，才更新 `self._last_good_hb = time.monotonic()`。通信超时或异常时绝对不更新心跳。
2. **Phase 2 — PROCESS_IMAGE（不可变快照）**
   - 冻结 `EdgeSnapshot(ts_utc, telemetry_age_s, p_pcc_kw, p_hvac_kw, p_pcs_kw, soc, allowed_charge_kw, allowed_discharge_kw, fault_bitmap, active_schedule_kw, active_dr_kw, demand_15m_avg_kw)`。
3. **Phase 3 — CONTROLLER（固定优先级仲裁栈）**
   高优先级输出对低优先级形成硬约束或直接覆写：
   - **P0 急停与失联保护**：若 `fault_bitmap != 0`、`estop_active == True` 或 `telemetry_age_s > watchdog_timeout_s` -> 目标功率强制 `0.0 kW`，并触发释放控制权动作（`StorCtl_Mod = 0` / `WMaxLim_Ena = 0`）。
   - **看门狗默认值兼容策略**：`src/adapters/ems_protocol.py` 中 `InterlockConfig.watchdog_timeout_s` 保留默认 `60.0`（保障协议层与既有单测向后兼容）；`tideshift-edge` 1s IPO 生产配置显式下收至 `5.0s` 并通过环境变量/配置文件注入，配合 PCS 侧 `RvrtTms=60s` 构成两级失联保护。
   - **P1 BMS 物理包络与 SOC 硬限**：将目标功率裁剪至 `[-allowed_charge_kw, +allowed_discharge_kw]`；当 `soc <= soc_hard_min` 禁止放电，`soc >= soc_hard_max` 禁止充电；电池温度超阈值按 BMS 降额曲线硬限流。
   - **P2 关口安全与需量压线**：若配置防逆流（`export_limit_kw = 0`），当 `P_pcc_kw < export_limit_kw` 时立即削减放电；实时计算当前 15 分钟窗口已累计需量，若预测将突破合同需量/当月最大需量 `P_demand_cap_kw`，优先抑制充电或增大放电（彻底消除 DR 后集中补电导致的需量反弹）。
   - **P3 需求响应（DR）覆写**：在有效 DR 响应窗口内优先跟踪承诺响应功率。
   - **P4 L2 经济调度跟踪**：常规时段跟踪 `tideshift-planner` 下发的 15min 经济计划。
4. **Phase 4 — OUTPUT（双开关确认 + 硬件看门狗 + 回读校验）**
   - **双重启用门控**：必须同时满足环境变量 `EDGE_CONTROL_ENABLED=true` 且站点/设备状态 `control_mode == "auto"` 才执行真实写寄存器；否则（`shadow` / `manual`）仅记录本周期本应下发的功率至 `mpc_shadow_log`。
   - **死区与斜坡过滤**：若 `|P_target - P_last_written| < deadband_kw`（如 0.5 kW）且距上次续期小于 `ttl_s / 2`，跳过冗余写操作以保护设备 EEPROM/通信总线。
   - **非阻塞回读校验（本拍写、下拍回读状态机）**：为避免同步 `sleep(100–200ms)` 在多逆变器或串行网关场景下突破 `P99 < 250ms` 周期红线，1s IPO 采用非阻塞状态机——第 `t` 拍完成写寄存器并置状态 `SENT_WAIT_READBACK`（记录 `sent_ts`、`expected_val`），第 `t+1` 拍在 INPUT 阶段直接回读目标寄存器并完成核验；若误差超过 `max(2%, 1.0 kW)` 或超时未达标，标记 `FAILED`；连续 3 次失败自动触发告警并降级为 `manual`。

### 4.2 命令状态机与幂等协议

每条下发指令必须绑定全局唯一 `idempotency_key`（如 `f"{site_id}:{slot_ts}:{revision}"`）、`ttl_s` 与 `actor`，严格按状态机流转并全量持久化：

```text
PENDING -> SENT -> ACKED -> VERIFIED (回读一致且功率跟踪达标)
                 \-> FAILED (通信异常 / 回读不一致)
                 \-> REJECTED (P0/P1 安全联锁拦截)
                 \-> EXPIRED (超过 ttl_s 自动释放控制权)
```

### 4.3 SunSpec Model 124 / 123 标准寄存器解析规范

**禁止在驱动代码中硬编码寄存器偏移数值**（不同厂商存在 `float` vs `int+SF` 模型变体，且手工偏移表极易出现 `+11/+12`、`+21/+25` 错位）。驱动启动时必须：
1. 随仓库内置或加载经校验的 SunSpec 官方 `model_124.json` / `smdx_00124.xml` 与 `model_123.json` 定义文件；
2. 连接设备后从基准地址（如 `40000` / `0`-based 扫描）读取 `'SunS'` 魔数，沿 `[ModelID, Length]` 链表动态定位各模型的 `model_base_addr`；
3. 按官方模型定义解析字段偏移、数据类型与比例因子（`SF`）。

关键控制字段语义（地址一律由官方 JSON/XML 动态计算，以下不含固定偏移）：

| 模型 | 点位名称 | 类型 | 作用与工程用法 |
| :--- | :--- | :--- | :--- |
| Model 124 | `WChaMax` | `uint16` | 额定最大充放电功率基准（结合 `WChaMax_SF` 换算实际瓦数） |
| Model 124 | `StorCtl_Mod` | `bitfield16` | 控制使能位图：`bit0=1` 启用充电限制，`bit1=1` 启用放电限制；**写 `0` 即释放控制权** |
| Model 124 | `MinRsvPct` | `uint16` | 最低保留 SOC 百分比（设备侧保护下限） |
| Model 124 | `OutWRte` | `int16` | 放电功率限值（占 `WChaMax` 百分比，结合 `InOutWRte_SF` 缩放） |
| Model 124 | `InWRte` | `int16` | 充电功率限值（占 `WChaMax` 百分比，结合 `InOutWRte_SF` 缩放） |
| Model 124 | `InOutWRte_RvrtTms` | `uint16` | **硬件看门狗超时时间（秒）**：设为 60s，若边缘进程崩溃超 60s 无续写，PCS 自动释放控制权 |
| Model 124 | `InOutWRte_RmpTms` | `uint16` | 功率变化斜坡时间（秒），平滑冲击 |
| Model 124 | `InOutWRte_SF` | `sunssf (int16)` | `OutWRte` / `InWRte` 比例因子（如 `-2` 表示乘以 `10^-2`） |
| Model 123 | `WMaxLimPct` | `uint16` | 逆变器有功功率上限百分比 |
| Model 123 | `WMaxLim_Ena` | `enum16` | `1` 启用限发，`0` 释放控制权 |
| Model 123 | `WMaxLimPct_RvrtTms` | `uint16` | 123 模型超时复位时间（秒） |

> 换算纪律：读取时先校验 `SF` 非未实现哨兵值（`0x8000`），写入 `OutWRte`/`InWRte` 时先按 `10^(-SF)` 量化并做 `int16` 边界饱和裁剪；写寄存器顺序必须为**先写功率/斜坡/超时时间，最后写 `StorCtl_Mod` 使能位**，释放时直接写 `StorCtl_Mod = 0`。

### 4.4 Docker 化物理 HIL 仿真器（`simulators/hil_bess_modbus.py`）

基于 `pymodbus` 异步 TCP 服务端构建独立容器，用于无真机条件下的全协议闭环与 CI 故障注入：
- 暴露标准 SunSpec Model 1（Common）、Model 103（Inverter）、Model 123（Immediate Controls）、Model 124（Basic Storage）寄存器块。
- 内部以 1s 步长积分物理状态：SOC 演化（含 `eta_c`/`eta_d` 与自放电）、RC 热模型温升、低温/高 SOC 时的 BMS 动态降额（自动下调 `ALLOWED_CHARGE/DISCHARGE_POWER`）、以及真实的 `InOutWRte_RvrtTms` 倒计时归零逻辑。
- 提供 HTTP 管理端点（仅测试网可见）用于故障注入：断网/延迟、静默丢写（模拟 `pymodbus` 写失效）、BMS 突发限流 50%、硬件 E-Stop 触发、传感器卡死不变值。

---

## 5. 存储层复用、Schema 增量迁移与跨区通信契约

### 5.1 复用现有 `src/data/ts_store.py`（禁止另起同名冲突 DDL）

仓库 `src/data/ts_store.py` 已内置 WAL 模式及 **7 张核心表**（`meter_series`、`dispatch_runs`、`mpc_shadow_log`、`audit_log`、`sites`、`sensors`、`beliefs`）与 `write_belief()` / `query_beliefs_as_of()` / `register_site()` / `list_sites()` / `verify_audit_chain()` 接口。**严禁直接另写同名 `CREATE TABLE IF NOT EXISTS` 新草案**（SQLite 会静默跳过建表，导致字段不匹配而报错）。

改造原则为**复用既有表结构 + 显式 `schema_version` 增量迁移**：

| 既有表名（`src/data/ts_store.py`） | 现有关键字段 | 增量迁移/扩展字段（`ALTER TABLE`） |
| :--- | :--- | :--- |
| `sites` | `site_id, name, config_json, timezone, created_at` | 新增 `market_rule_pack`, `control_mode`（默认 `'shadow'`）, `transformer_kva`, `contract_demand_kw`, `updated_at`（通过 `config_json` 向后兼容） |
| `sensors` | `sensor_id, site_id, kind, unit, resolution_min, meta_json` | 复用现有结构，按站点注册 `load_kw`/`pv_kw`/`p_pcs_kw`/`p_hvac_kw`/`soc`/`operator_override` 传感器 |
| `meter_series` | `site_id, ts, load_kw, price_yuan_per_kwh, ambient_temp_c, source` | 增补可空列 `p_pcc_kw`, `p_pcs_kw`, `p_hvac_kw`, `soc`, `max_cell_temp_c`, `quality_flag`（默认 `'GOOD'`）, `source_mode`（默认 `'SIMULATED'`） |
| `beliefs` | `sensor_id, event_time, belief_time, horizon_s, source, quantile, value` | 直接复用复合主键与 `idx_beliefs_asof` 索引；新增可选 `meta_json` 供排班覆盖说明留痕 |
| `dispatch_runs` | `run_id, site_id, date, caliber_version, params_json, report_json, created_at` | 增补 `horizon_hours`, `solver_status`, `solve_ms`, `input_hash`, `actor`（消除默认空值与 `"session"` 硬编码） |
| `mpc_shadow_log` | `id, run_id, ts, planned_kw, executed_kw, soc, temp_c, grid_kw, fallback_used` | 增补 `site_id`, `mode`, `clamped_kw`, `clamp_reason`, `idempotency_key`, `cmd_status`（默认 `'SHADOW_ONLY'`） |
| `audit_log` | `seq, ts, actor, action, payload_hash, prev_hash, entry_hash, detail_json` | 保持链式 SHA-256 结构不变；全量接口强制传入已认证真实 `actor` |

### 5.2 SQLite 单写主原则与 Edge↔API 跨区签名计划契约

1. **SQLite 单写主原则**：严禁 `tideshift-edge` 与 `tideshift-api`/`tideshift-planner` 跨进程并发直写同一个 SQLite 文件。
   - **生产控制区（`tideshift-edge`）** 仅写本地边缘缓冲库 `edge_buffer.sqlite`（WAL 模式，存放高频遥测队列、离线安全计划与命令状态机）。
   - **管理信息区（`tideshift-api` / `tideshift-planner`）** 共享主库（单机默认 `tideshift_ts.sqlite`，多站通过 `DATABASE_URL` 切至 PostgreSQL/TimescaleDB），写入尽量收口至单写主服务或短事务队列。
2. **Edge↔API 跨区单向通信与签名计划契约**：
   - 方向：`tideshift-edge` 仅允许发起**出向单向只读遥测上报 + 拉取待执行计划**（管理区严禁直连现场 TCP 502，满足 27 号令横向隔离要求）。
   - 签名计划载荷：`{plan_id, site_id, issued_at_utc, valid_from_utc, valid_to_utc, revision, targets_kw[], payload_hash, signature}`。
   - 安全校验：边缘端内置管理区公钥（Ed25519 或独立通道 HMAC），验证签名合法、`revision` 单调递增防重放、`now_utc` 处于 `[valid_from_utc, valid_to_utc]` 内且与 `issued_at_utc` 时钟漂移小于阈值（如 `<= 5s`）；验签失败或超期一律拒收并维持本地安全降级策略。

### 5.3 双时间轴防泄漏查询铁律

继续复用 `TSStore.query_beliefs_as_of(sensor_id, as_of=T_decision, ...)`，在所有回测与历史重放中强制满足 `belief_time <= T_decision` 且取每个 `event_time` 下最新已知版本，在数据访问层根绝未来数据泄漏。

---

## 6. 市场规则包（广东 2026）与双账本结算规范

### 6.1 配置化 `MarketRulePack`（`config/market_rules/gd_2026.yaml`）

按 KISS 原则，在未确认广东电网与深圳电网电价/规则存在实质差异前，**暂不预拆完全相同的 `GD_GRID_AREA` / `SZ` 两套重复配置**，先维护单一默认区域配置，待确认差异后再扩展多区域映射：

```yaml
pack_id: gd_2026_v1
effective_date: "2026-07-21"
policy_refs:
  - "发改办价格〔2016〕1583号"
  - "发改价格〔2023〕526号"
  - "发改价格〔2025〕136号"
  - "广东交易〔2026〕233号（待原件PDF全量复核）"
  - "广东虚拟电厂参与电力市场交易实施方案"

default_region:
  region_code: "GD_DEFAULT"
  demand_contract_min_ratio: 0.40        # 1583号: 合同需量不低于变压器容量40%（已核实）
  demand_over_penalty_threshold: 1.05    # 1583号: 超核定需量105%部分加倍计费（已核实）
  demand_change_period: "quarterly"      # 按季提前15个工作日申请变更（已核实）
  high_load_factor_kwh_per_kva: 260.0    # 526号: 月每千伏安用电量>=260 kWh（已核实）
  high_load_factor_discount: 0.90        # 需量电价9折（已核实）

participation_thresholds_mw:
  independent_user_annual_dr_min: 0.02     # 独立用户年度DR门槛 20 kW
  vpp_spot_energy_min: 1.0                 # 负荷类VPP现货市场 >= 1 MW
  vpp_dr_city_min: 5.0                     # 负荷类VPP需求响应 >= 5 MW

dr_rules_233:
  verification_status: "UNVERIFIED_REQUIRES_PDF_CHECK"
  # 下列全部 233 号文参数在取得官方原件 PDF 核对前，均视为待复核占位值，严禁直接用于真实结算：
  baseline_workdays_D1: null               # 参考候选: 5（待复核）
  baseline_non_workdays_D2: null           # 参考候选: 3（待复核）
  holiday_discount_K: null                 # 参考候选: [0.5, 0.6, 0.7]（待复核）
  max_effective_ratio_R3: null             # 参考候选: 1.20（待复核）
  exemption_ratio_N1: null                 # 参考候选: 0.50（待复核）
  coeff_M1: null                           # 参考候选: 0.60（待复核）
  interruptible_capacity_fee_P6_yuan_per_mw: null # 参考候选: 1000.0（待复核）
  peak_shaving_multipliers: null           # 参考候选: [1.0, 1.2, 1.4, 1.6, 1.0]（待复核）
  valley_filling_multipliers: null         # 参考候选: [1.0, 1.2]（待复核）
  user_surcharge_cap_Q1_yuan_per_kwh: null # 参考候选: [0.008, 0.015]（待复核）
  dispute_window_natural_days: null        # 参考候选: 2（待复核）
  effective_lower_bound_R1: null           # UNVERIFIED_REQUIRES_PDF_CHECK
  assessment_param_R2: null                # UNVERIFIED_REQUIRES_PDF_CHECK
```

> 规则加载器在启动时检查：凡 `dr_rules_233` 中任一必填参数仍为 `null` 时，启用广东 233 结算必须显式报错提示用户依据官方原件 PDF 填实，绝不静默使用未核实默认值。

### 6.2 双账本强制分离（重构 `src/engine/billing_reconciler.py`）

彻底杜绝“把内部电池折旧算进供电局现金账单”的混账问题，输出两份结构完全独立的对象（**注意**：拆分 `deg_total` 后将改变既有响应契约，须同步升级 `tests/test_billing_reconciler.py` 与前端对账页字段映射，避免破坏现有回归）：

1. **`CashBillStatement`（供电局现金账单）**
   - 关口功率统一定义：$P_{\text{pcc}}(t) = P_{\text{load}}(t) + P_{\text{pcs}}(t) + P_{\text{hvac}}(t)$（充电为正、放电为负，HVAC 辅电纳入主 MILP 与账单同一口径）。
   - 账单构成：
     $$\text{CashBill} = \text{EnergyCharge} + \text{BasicDemandCharge} + \text{LineLossAndSystemFee} + \text{PowerFactorAdj} - \text{DRSubsidy} + \text{DRPenalty}$$
   - **禁止包含**：`deg_total`（电池循环退化/日历老化成本）。
   - **缺失数据纪律**：禁止静默丢弃不完整日；若月内存在缺测时段，返回 `incomplete_slots_count` 与 `data_completeness_ratio`，并记录填补策略。
   - **验收标准**：与标准月度基准算例核对残差 `< ¥0.01`。

2. **`ProjectEconomicsReport`（项目全生命周期经济性报表）**
   - 净经济收益：
     $$\text{NetEconomicBenefit} = (\text{CashBill}_{\text{baseline}} - \text{CashBill}_{\text{optimized}}) - \text{CycleDegradationCost} - \text{CalendarAgingCost} - \text{OMCost}$$
   - 将 `battery_degradation_model.py` 的日历老化参数显式暴露到配置（`enable_calendar_aging` 默认开启或强制在报表中声明开关状态），避免高估净收益。

---

## 7. 去完美预知的 Walk-Forward 回测与求解器稳健性设计

### 7.1 消除回测完美预知与跨午夜截断

重构 `backend/routers/engine_core.py` 与 `src/engine/mpc_runner.py`：
1. **强制传入独立预测曲线**：移除 `l_fc = l_act.copy()` 默认回退；若调用方未传外部预测模型，自动使用严格因果基线预测器（例如：同类型日滚动均值 + 温度线性回归，仅使用 `t` 之前数据）。
2. **跨午夜 36–48h 滚动视界**：每 15 分钟求解未来 36–48 小时，仅采纳第 1 个 15 分钟步长并滚动推进，SOC 在跨日边界连续传递（移除每日 SOC 归位重置）；加入终端 SOC 影子价格避免每天尾盘盲目放空。
3. **防反弹（Rebound）耦合约束**：L2 MPC 目标函数与约束中显式包含当月已发生最大需量 `P_month_peak_so_far`，使优化器在 DR 结束后自动平滑补电，避免一次响应赚的补贴被高额基本电费吞噬。
4. **5 策略同台对照与 ComStock 纠偏**：
   - 修复 `evals/benchmarks/comstock_benchmark.py`（移除 `day_peak_kw` 全天前瞻泄漏，区分真实数据与 `builtin-demo`）。
   - 统一输出 5 策略对照表：`No-BESS`、`Rule-TOU`、`Rule-PeakShave`、`MPC-Forecast`（真实样本外）、`MPC-Oracle`（理论完美预知上界），清晰量化“预测误差损耗”与“算法真实增益”。

### 7.2 HiGHS 求解器防崩溃与降级策略

针对 `src/utils/demand_charge.py:185` 记录的本机 HiGHS 连续求解第 13 次触发 `MemoryError: bad allocation` 的历史注释：
1. **先基准验证，再决定是否池化**：在当前依赖版本下先运行连续 200 次求解基准测试（含 RSS 监控）；仅当确认仍复现 `MemoryError` 或明显内存泄漏时，再引入可回收短生命周期 `multiprocessing` 子进程池（设定 `maxtasksperchild=10`）。**子进程池仅限 L2（15min 级）求解调用，严禁进入 L1（1s 级）实时控制循环**（规避 Windows `spawn` 冷启动抖动）。
2. **硬超时与不可行降级**：单次求解超时设为 15s（或配置项）；当返回 `INFEASIBLE`、`TIME_LIMIT` 或异常退出时，100% 自动回退至确定性规则调度（`Rule-PeakShave`）并在 `dispatch_runs.solver_status` 标记 `FALLBACK_RULE` + 触发告警，绝不向边缘下发空计划或异常值。

---

## 8. 安全、鉴权、容器与 AI 副驾驶护栏设计

1. **鉴权加固（修复 GAP-03）**：
   - 将 JWT 从浏览器 `localStorage` 迁移至 `HttpOnly; SameSite=Lax` Cookie；`Secure` 标志通过环境变量（如 `ENERGY_COOKIE_SECURE=true|false`）控制，以兼容非 `localhost` 的内网 HTTP 部署（HTTPS 环境强制开启）。
   - Cookie 鉴权上线时，所有状态变更写接口（POST/PUT/DELETE）同步补充 CSRF 防护（`Origin`/`Referer` 同源校验或双提交 CSRF Token）。
   - 访问令牌缩短至 30 分钟，配合受控刷新机制与服务端登出黑名单（复用 `RedisStateStore` / SQLite）。
   - 审计日志 `actor` 强制取自已校验的认证主体，移除 `backend/routers/engine_core.py:121` 中硬编码的 `"session"`。
2. **站点/用户配置隔离（v2.1 已修 GAP-02）**：
   - `backend/state.py` 中的 `_user_config_path(sub)` 严格遵守 `ENERGY_CONFIG_DIR` 环境变量并按 `sub` 分文件隔离，写盘经 `_save_persisted_user_config()` 使用同目录临时文件 + `os.replace()` 原子写。
3. **容器与供应链安全**：
   - `Dockerfile` 切换为非 `root` 用户（如 `appuser`，UID 10001），改用仓库已有的锁定文件 `requirements.lock` 进行非 editable 安装，移除构建期临时工具与敏感测试文件。
   - 清理未跟踪快照 `evidence/20261225-AUDIT-01/sandbox/backend/auth.py` 中的测试口令命中（已确认 `docs/**/*.md` 与 `evidence/**/*.{md,json}` 无 `admin123` 命中）；统一 `README.md` 与 `src/__init__.py` 版本号。
4. **AI 副驾驶护栏与结构化排班语义输入（修复 GAP-08）**：
   - **异常隔离**：`/api/chat` 与 `/api/chat/stream` 异常分支严禁将原始异常文本或上游错误页透传给前端，统一返回结构化 JSON 错误码。
   - **确定性数字校验器**：所有由 LLM 生成的报表/解说在输出前经过后端校验器，核对金额、电量、百分比及增减方向（拦截“降低 -216.8%”类逻辑矛盾）。
   - **语义排班转确定性约束**：支持运维人员输入自然语言（如“本周六产线检修停产，基础负荷降至 20%”），由 LLM 解析为带时间窗与置信度的结构化 JSON 草案，经运维人员在前端点击确认后写入 `beliefs(sensor='operator_override')` 并留痕审计，进入下一轮 MPC 优化；**LLM 绝不直接生成或修改 PCS 控制指令**。

---

## 9. 分阶段实施 Backlog（P0–P3，共 13–16 周：10–12 周研发 + 30 天影子模式硬日历期）

### Phase 0（第 1–2 周）：安全止血与看门狗真生效

| 编号 | 任务 | 涉及模块/文件 | 自动化 DoD 验收标准 |
| :--- | :--- | :--- | :--- |
| P0-1 | 修复 Modbus 看门狗短路与 `ttl_s`/`actor` 丢弃（v2.1 已完成） | `src/adapters/modbus_tcp.py` | 断连/超期单测下 `write_power_setpoint()` 100% 触发安全联锁拒绝；仅读包成功才刷新 `_last_hb`；`ttl_s <= 0` 拒绝写入。 |
| P0-2 | 修复跨用户配置污染与原子写（v2.1 已完成） | `backend/state.py`, `backend/routers/data.py`, `backend/server.py` | 遵循 `ENERGY_CONFIG_DIR` 与 `sub` 隔离；10 并发读写单测 0 覆盖、0 损坏。 |
| P0-3 | 鉴权 Cookie 化（含 CSRF 与 `ENERGY_COOKIE_SECURE`）、非 root 容器与敏感清理 | `backend/auth*`, 前端, `Dockerfile`, `README.md` | 非 root UID 运行；改用 `requirements.lock` 非 editable 安装；无 `localStorage` 存长效 JWT；清理快照测试口令；版本号一致。 |
| P0-4 | AI 异常净化与确定性数字/符号校验 | `backend/routers/dr_chat.py`, `src/ai/` | 注入异常与负收益场景测试，0 原始异常透传、0 符号反转。 |

### Phase 1（第 3–5 周）：真持久化、双账本与去泄漏回测

| 编号 | 任务 | 涉及模块/文件 | 自动化 DoD 验收标准 |
| :--- | :--- | :--- | :--- |
| P1-1 | 复用 `TSStore` 增量迁移与核心表全量落库（单写主） | `src/data/ts_store.py`, `backend/routers/engine_core.py` | 端到端运行后 `sites`/`sensors`/`meter_series`/`beliefs`/`dispatch_runs`/`mpc_shadow_log` 均 > 0 行；重启状态不丢；`audit_log` 为真实 `actor`。 |
| P1-2 | 拆分 `CashBillStatement` 与 `ProjectEconomicsReport` | `src/engine/billing_reconciler.py`, `tests/test_billing_reconciler.py`, 前端对账页, `src/models/milp*` | 月度账单对账残差 < ¥0.01；HVAC 纳入 MILP 平衡式；不完整日显式报警不静默丢弃；同步升级既有测试与前端字段。 |
| P1-3 | 跨午夜 Walk-Forward 回测与 5 策略对照 | `backend/routers/engine_core.py`, `src/engine/mpc_runner.py`, `evals/benchmarks/comstock_benchmark.py` | 零泄漏断言通过（扰动未来真实负荷不影响当前 `t` 决策）；连续多日 SOC 无午夜重置。 |
| P1-4 | HiGHS 连续 200 次基准验证与按需子进程池隔离 | `src/utils/demand_charge.py`, `src/engine/` | 连续 200 次求解 `MemoryError = 0`（确认复现才引入池且仅限 L2）；人为注入不可行约束 100% 切至 `Rule-PeakShave`。 |

### Phase 2（第 6–9 周）：SunSpec 123/124 + HIL 仿真器 + 1s IPO 闭环

| 编号 | 任务 | 涉及模块/文件 | 自动化 DoD 验收标准 |
| :--- | :--- | :--- | :--- |
| P2-1 | SunSpec Model 123/124 官方 JSON/XML 解析驱动与非阻塞回读 | `src/adapters/sunspec_modbus.py` | 动态扫描 `model_base_addr`，零硬编码偏移；比例因子与写入顺序契约测试 100% 通过；模拟丢写可被“本拍写、下拍回读”捕获并告警。 |
| P2-2 | Docker 化物理 HIL 仿真器与故障注入 | `simulators/hil_bess_modbus.py`, `docker-compose.hil.yml` | `tideshift-edge` 与 HIL 容器通过真实 Modbus TCP 闭环运行，支持 5 类故障注入。 |
| P2-3 | 独立 `tideshift-edge` 进程、跨区签名计划与 P0–P4 栈 | `edge/main.py`, `src/engine/edge_control_loop.py` | 无公网依赖；本地独立 `edge_buffer.sqlite`；验签/防重放/TTL 生效；断网/BMS 限流/防逆流故障注入均在 2 个周期内正确动作。 |
| P2-4 | 投运检查单与部署拓扑文档 | `docs/COMMISSIONING_CHECKLIST.md` | 具备可直接带入现场逐项勾签的 FAT/SAT 检查表。 |

### Phase 3（第 10–12 周研发收尾 + 第 13–16 周 30 天影子模式硬日历期）

| 编号 | 任务 | 涉及模块/文件 | 自动化 DoD 验收标准 |
| :--- | :--- | :--- | :--- |
| P3-1 | 广东 2026 单区域规则包与防反弹 DR 仿真 | `config/market_rules/gd_2026.yaml`, `src/models/dr_cbl.py` | 233 号文未核实参数全量为 `null` 且启用时显式报错；DR 后补电不顶破当月需量。 |
| P3-2 | 结构化排班语义输入（带人工确认） | `backend/routers/dr_chat.py`, `src/engine/` | 自然语言排班转 JSON 确认后入 `beliefs` 并生效于下一轮 MPC，全程可审计。 |
| P3-3 | 72h Soak 长稳压测与既有 CI 门禁挂接 | `tests/soak/run_72h_soak.py`, `.github/workflows/ci.yml` | 72h 内存增长 < 10%、`latency-creep ratio < 1.2`、0 未捕获崩溃；在现有 `fast-tests`/`repro-tests`/`lint`/`full-tests` 工作流上挂接安全联锁、零泄漏与双账本门禁。 |
| P3-4 | 30 天影子模式运行与证据包导出（第 13–16 周硬日历期） | `scripts/export_shadow_report.py` | 连续 30 天影子模式结束后一键导出预测 MAPE、影子账单净节省、通信可用率与联锁触发汇总，作为切 `auto` 的审批依据。 |

---

## 10. 长稳压测（72h Soak）、CI 门禁与 FAT/SAT 投运验收清单

### 10.1 8 项核心量化验收门禁

| 维度 | 验收指标 | 准生产达标红线 |
| :--- | :--- | :--- |
| 安全联锁 | 断连看门狗拦截率 / 静默丢写回读捕获率 | 100% / 100% |
| 实时控制 | 1s IPO 周期 P99 耗时 / 断网后设备超时释放时间 | P99 < 250ms / 超时 <= 60s 自动归零 |
| 求解稳健 | 连续 200 次 HiGHS 求解 `MemoryError` / 不可行降级成功率 | 0 次 / 100% |
| 数据溯源 | 5 张核心表落库完整性 / 回测零泄漏断言 | 0 空表 / 0 未来数据泄漏 |
| 账单精度 | `CashBillStatement` 基准核对残差 / HVAC 口径一致性 | 残差 < ¥0.01 / 0 重复计费 |
| 系统长稳 | 72h Soak RSS 内存增长 / 延迟漂移率（`latency-creep ratio`） | 内存增长 < 10% / 延迟漂移 < 1.2x |
| 安全合规 | 容器运行权限 / 管理区 API 进程 Modbus 依赖 | 非 root UID / 0 直接 Modbus 依赖 |
| 影子验证 | 连续 30 天影子模式（硬日历验收期，第 13–16 周）通信可用率 / 现金账单净节省 | 可用率 >= 99.5% / 净节省 > 0 |

### 10.2 现场工程投运验收清单（FAT -> SAT -> 30 天影子模式）

1. **FAT（工厂/实验室 HIL 验收）**
   - 寄存器点表与缩放因子（`SF`）逐项核对，确认充放电符号极性全链路统一（充电为正、放电为负或全栈一致）。
   - 断网 10s 演练：确认边缘停止下发且 HIL/PCS 在 `RvrtTms` 倒计时结束后自动将 `StorCtl_Mod` 归零。
   - 静默丢写注入：确认回读校验在连续 3 次失败后自动切回 `manual` 并上报告警。
   - BMS 动态降额演练：将 `ALLOWED_CHARGE_POWER` 突降 50%，确认 1s 循环在 <= 2 个周期内完成钳位。
2. **SAT（现场冷/热态验收）**
   - 物理网络核查：确认边缘工控机无公网默认路由，管理区 Web/AI 节点无法直达控制网 TCP 502 端口。
   - 硬件联锁独立性测试：按下现场物理急停按钮与触发 BMS 保护，确认无需 TideShift 参与即可毫秒级脱扣。
   - 小功率点动测试（10% 额定功率，5 分钟）：核对关口电表、PCS 面板与 TideShift `meter_series` 三方读数误差在允许范围内。
   - 防逆流实测：人为降低厂区负荷并下发试探放电，确认关口功率不越过防逆流红线。
3. **30 天影子模式（Shadow Mode）准入考核**
   - 保持 `control_mode = "shadow"` 连续运行 30 天，真实采集关口与 BMS 遥测并执行 15min 滚动 MPC。
   - 期末用 `export_shadow_report.py` 导出证据包，与供电局实际月度电费账单核平（残差 < ¥0.01），确认预测误差、通信可用率与净收益全部达标后，经现场负责人签字方可切换 `auto` 模式。

---

## 11. 明确“不做什么”范围红线与投产 8 问终审

### 11.1 明确“不做什么”（防小团队过度工程化）

1. **不自研完整 IEC 104 协议栈或 OCPP 2.0.1 认证栈**：保持 `stub` 诚实标注；未来有电网调度或聚合商接入需求时，优先轻接成熟开源组件（如 `OpenLEADR`、`lib60870`）或现场商用规约转换网关。
2. **不把毫秒级硬安全保护写进 Python**：绝不试图用软件替代硬件 BMS、PCS 防孤岛、继电保护与消防联动。
3. **不强绑重型分布式基础设施**：不引入 Kubernetes、Kafka、微服务注册中心等重型运维栈，默认保持单机 SQLite WAL 开箱即用。
4. **不赋予 LLM 直接控机权限**：LLM 仅作只读分析、异常解释与带确认卡片的排班语义起草。
5. **不伪造实机数据或未核实政策参数**：仿真数据永久带 `SIMULATED` 标记；广东 233 号文全部未核实原件参数在对照 PDF 复核前保持 `null` 且启用时显式报错。

### 11.2 切换 `auto` 模式前的 8 问终审清单

1. 拔掉边缘网关网线后，PCS 是否会在设定 `RvrtTms`（如 60s）内自动归零并释放控制权？
2. BMS 突然将 `ALLOWED_CHARGE_POWER` 砍半时，1s 循环能否在 2 个周期内完成功率钳位？
3. 若连着公网的 Web/AI 服务被攻破，攻击者能否直接向现场 Modbus 控制网写入充放电指令？
4. 过去 30 天影子模式下，系统展示的节省额是否已把供电局现金账单、空调辅电与电池内部折旧彻底拆清？
5. 回测报告里的收益，是否经受住了零泄漏断言（修改未来真实负荷不影响当前决策）的检验？
6. 参加完一次 2 小时需求响应后，系统能否平滑补电而不把当月最大需量顶破？
7. 连续跑满 72 小时 Soak 压测后，HiGHS 求解器是否实现了零 `MemoryError` 且延迟漂移 < 1.2x？
8. 运维人员提出“明天产线检修停产”时，是否有无需改代码、经确认后入 `beliefs` 并全程留痕的入口？
