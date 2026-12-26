"""
全局配置参数
工商业储能系统：1MW/2MWh 磷酸铁锂
电价口径：粤发改价格〔2021〕331 号（时段划分见 src/data/data_generator.py::PRICE_PERIODS，
逐条对应与限制见 data/README.md）
"""
import threading
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Dict, Optional, Tuple

import numpy as np


@dataclass(frozen=True)
class BatteryConfig:
    """电池系统参数（1MW/2MWh 磷酸铁锂）"""
    # 额定参数
    rated_power_kw: float = 1000.0        # 额定功率 kW
    rated_capacity_kwh: float = 2000.0    # 额定容量 kWh

    # SOC约束
    soc_min: float = 0.20                 # 最低SOC 20%
    soc_max: float = 0.90                 # 最高SOC 90%
    soc_initial: float = 0.50             # 初始SOC

    # 效率
    charge_efficiency: float = 0.95       # 充电效率
    discharge_efficiency: float = 0.95    # 放电效率
    # 自放电率（每15分钟）。当前 SOC 能量方程未纳入自放电（量级 0.05%/步，
    # 对日调度结果影响 <0.1%），保留字段供模型扩展时启用，启用前勿删除。
    self_discharge_rate: float = 0.0005

    # 标称电压（用于 I = P / U 折算电流）
    nominal_voltage_v: float = 600.0      # V

    # 热模型参数（一阶RC集总参数法）
    # 三个参数的量级均按 2MWh 集装箱标定：
    #   内阻：由充放电效率反推，使额定点 I²R 损耗 = P(1-η)，避免与 SOC 能量方程重复计损
    #   热容：约 13~20 吨电芯 × ~1 kJ/(kg·K)，含机架箱体取 15000 kJ/K
    #   热阻：2MWh 集装箱自然对流+风机约 1 kW/K（不含空调，代表空调失效的最坏校核工况）
    thermal_capacity_kj_k: float = 15000.0   # 电池系统热容 kJ/K
    thermal_resistance_k_w: float = 0.001    # 热阻 K/W（到环境，等效散热能力 1.0 kW/K）
    internal_resistance_ohm: float = 0.018   # 内阻 ohm（由 (1-η)·U²/P_rated 反推）
    reaction_heat_coeff: float = 0.05     # 电化学反应热系数（占焦耳热比例）

    # 温度阈值
    temp_normal_max: float = 45.0         # 正常工作上限 ℃
    temp_safe_max: float = 55.0           # 安全停止上限 ℃
    # 危险温度（≥ 此值触发硬停机告警）。当前两级降额只用到上面两档，
    # 第三档保留供告警/停机链路扩展时启用，启用前勿删除。
    temp_critical: float = 60.0           # 危险温度 ℃

    # 寿命衰减模型
    # 不同SOC区间的等效衰减系数（深充深放是浅充浅放的2-3倍）
    degradation_coeff: Dict[str, float] = field(default_factory=lambda: {
        "0.0-0.2": 3.0,   # 极低SOC区，衰减大
        "0.2-0.5": 1.5,
        "0.5-0.8": 1.0,   # 最佳区间
        "0.8-1.0": 2.0,   # 高SOC区，衰减较大
    })
    cycle_life: int = 6000                # 标称循环寿命（80%DoD下）
    battery_cost_per_kwh: float = 800.0   # 电池成本 元/kWh
    total_battery_cost: float = 1600000.0  # 系统总成本 元

    # 时间粒度
    time_step_hours: float = 0.25         # 15分钟 = 0.25小时
    num_steps: int = 96                   # 一天96个点


@dataclass(frozen=True)
class PriceConfig:
    """电价配置（广东省工商业峰谷分时电价，元/kWh）。

    **这四个数不是手填的**：按粤发改价格〔2021〕331 号规定的
    `峰 : 平 : 谷 = 1.7 : 1 : 0.38` 与"尖峰在高峰基础上上浮 25%"，
    由平段基准价 0.65 元/kWh 推导——换城市或换电压等级时只改平段基准，
    其余三个数按同一比例重算，比例关系就不会被手改破坏。
    尖峰 1.38125 刻意不取整：取整后 尖峰/高峰 就不再严格等于 1.25。

    时段划分（含"尖峰仅 7/8/9 月的 11-12、15-17 时"）不在此处，
    唯一实现是 `src/data/data_generator.py::PRICE_PERIODS`；出处与换算见 `data/README.md`。
    """
    spike_price: float = 1.38125    # = 高峰 × 1.25 = 0.65 × 1.7 × 1.25
    peak_price: float = 1.105       # = 平段 × 1.7
    flat_price: float = 0.65        # 平段基准（示例值，非某户实际到户价）
    valley_price: float = 0.247     # = 平段 × 0.38

    # 需求响应补贴
    dr_subsidy_per_kwh: float = 0.8       # 削峰补贴 元/kWh
    # 最小有效响应功率（DR Agent 直接读取此配置，低于此值视为无商业价值）
    dr_min_response_kw: float = 50.0      # 最小响应功率
    # CBL 基线结算参数（仅 DRSignal.settlement_mode="cbl" 时生效，默认保留 delta_power 兼容）
    cbl_top_k: int = 5
    cbl_window_days: int = 10
    cbl_adj_clip: float = 0.20
    dr_min_delivery_ratio: float = 0.80


@dataclass(frozen=True)
class LoadConfig:
    """负荷配置"""
    # 典型工商业日负荷基准（kW），96点
    # 模拟一个中型工厂+办公混合负荷
    base_load_kw: float = 1500.0
    # 温度-负荷修正系数（夏季）
    temp_load_coeff_commercial: float = 0.05  # 商业建筑：每℃ 5%
    temp_load_coeff_industrial: float = 0.025 # 工业制冷：每℃ 2.5%
    # 工艺最低负荷（不可低于此值）
    min_process_load_kw: float = 800.0


@dataclass(frozen=True)
class DemandTariffConfig:
    """基本电费（容（需）量电价）配置——两部制用户账单里与电量无关的那一半。

    规则出处是发改办价格〔2016〕1583号，单价出处是广东省电网企业代理购电工商业
    用户电价表（惠州市，执行时间 2026 年 2 月）两部制 1–10（20）千伏栏；
    逐条对应关系见 `data/README.md`「基本电价」一节。**本文件是这些数字的唯一位置**
    （`src/utils/demand_charge.py` 只从这里读，不再抄第二份）。

    `mode` 三档由用户选择（1583号原文"由用户选择"，可提前 15 个工作日按季变更）：
      "capacity" 按变压器容量、"contract" 按合同最大需量（1583号后的默认口径）、
      "actual" 按实际最大需量（线性，2016 年以前的老口径，不少储能宣传材料仍按它算收益）。
    三档的**削峰价值完全不同**：contract 制下只要月峰没顶到核定值的 105%，
    削峰一分基本电费都省不下来；actual 制下每一 kW 月峰都值钱。
    """
    mode: str = "contract"
    demand_price_yuan_per_kw_month: float = 36.1     # 最大需量 元/千瓦·月
    capacity_price_yuan_per_kva_month: float = 22.6  # 变压器容量 元/千伏安·月
    # 受电变压器容量：内置数据集 7 月月峰 2399 kW，按功率因数 0.9 折算约 2666 kVA，
    # 取工程上常见的 2×1600 kVA 留裕量。换用户时这是第一个要改的数。
    transformer_kva: float = 3200.0
    # 合同核定最大需量：真实业务里由用户自己申报（可按月变更），这里默认取
    # "贴着历史月峰报"= 2400 kW，即一个已经把需量管理做好了的户。
    # 低于容量总和 40% 时按 40% 核定（1583号下限），所以申报 400 kW 也白报。
    contract_demand_kw: float = 2400.0
    min_contract_capacity_ratio: float = 0.40
    over_contract_band: float = 1.05        # 超过核定值 105% 起加价
    over_band_price_multiplier: float = 2.0  # 超出部分"加一倍收取"
    # 发改价格〔2023〕526号：每月每千伏安用电量达到 260 kWh 及以上时，当月需量电价按 9 折执行
    high_load_factor_kwh_per_kva: float = 260.0
    high_load_factor_discount: float = 0.90
    enable_526_discount: bool = True
    # Phase 2.0：是否默认把月度最大需量增量成本写进 MILP 目标（默认关闭，兼容 v1.3.0 基线）
    optimize_demand_charge: bool = False
    demand_penalty_weight: float = 1.0


@dataclass(frozen=True)
class PVConfig:
    """屋顶光伏配置（Phase 3.1，默认装机 0 kWp 关闭，兼容 v2.2 基线）。"""
    capacity_kwp: float = 0.0
    allow_export: bool = False
    export_limit_kw: float = 0.0
    feed_in_tariff_yuan_per_kwh: float = 0.38
    curtail_penalty_yuan_per_kwh: float = 0.0
    system_efficiency: float = 0.82
    peak_sun_hour: float = 12.5
    daylight_half_width_h: float = 6.0


@dataclass(frozen=True)
class DeferrableLoadConfig:
    """可平移负荷 / EV 超充任务配置（Phase 3.1，零新增二进制连续凸松弛）。"""
    name: str
    start_idx: int
    end_idx: int
    max_power_kw: float
    energy_kwh: float
    flexible: bool = True
    unserved_penalty_yuan_per_kwh: float = 5.0


@dataclass(frozen=True)
class TransformerConfig:
    """受电变压器容量与动态扩容配置（Phase 3.1，默认不启用硬容量约束）。"""
    power_factor: float = 0.90
    enable_dynamic_capacity: bool = False


@dataclass(frozen=True)
class WarrantyConfig:
    """电芯保修与寿命边界配置（Phase 3.2 容量选型与全周期财务耦合）。"""
    warranty_years: float = 10.0
    warranty_cycles: float = 6000.0
    max_annual_cycles: Optional[float] = 700.0
    calendar_life_years: float = 15.0
    eol_soh_ratio: float = 0.80


@dataclass(frozen=True)
class AncillaryMarketConfig:
    """辅助服务与现货偏差考核配置（Phase 3.3 收益叠加，默认关闭）。"""
    enable_ancillary: bool = False
    reg_price_yuan_per_kw_h: float = 0.0
    up_reserve_price_yuan_per_kw_h: float = 0.0
    down_reserve_price_yuan_per_kw_h: float = 0.0
    reserve_duration_h: float = 0.5
    reg_throughput_alpha: float = 0.5
    reg_expected_deg_factor: float = 0.15
    deviation_deadband_ratio: float = 0.05
    deviation_penalty_yuan_per_kwh: float = 0.0


@dataclass(frozen=True)
class CarbonConfig:
    """碳感知双目标优化配置（Phase 3.3，默认内部碳价 0 关闭）。"""
    carbon_price_yuan_per_kg: float = 0.0
    default_intensity_kg_per_kwh: float = 0.53


@dataclass(frozen=True)
class SystemConfig:
    """系统总配置"""
    battery: BatteryConfig = field(default_factory=BatteryConfig)
    price: PriceConfig = field(default_factory=PriceConfig)
    load: LoadConfig = field(default_factory=LoadConfig)
    demand: DemandTariffConfig = field(default_factory=DemandTariffConfig)
    pv: PVConfig = field(default_factory=PVConfig)
    transformer: TransformerConfig = field(default_factory=TransformerConfig)
    warranty: WarrantyConfig = field(default_factory=WarrantyConfig)
    ancillary: AncillaryMarketConfig = field(default_factory=AncillaryMarketConfig)
    carbon: CarbonConfig = field(default_factory=CarbonConfig)
    deferrable_loads: Tuple[DeferrableLoadConfig, ...] = ()

    # 环境温度（夏季典型日，96点）
    ambient_temp_c: float = 30.0           # 基准环境温度

    # 优化目标权重
    weight_arbitrage: float = 1.0          # 套利收益权重
    weight_degradation: float = 1.0        # 衰减成本权重
    weight_dr: float = 1.0                 # 需求响应收益权重


# 全局单例（修复：frozen 不可变，任何位置不得直接赋值属性）
# 求解时通过 use_config() 注入线程级配置快照，读取方一律用 active_config()，
# 保证并发求解参数互不污染、页面线程看到的永远是干净的默认全局配置。
CONFIG = SystemConfig()

_ACTIVE = threading.local()


def active_config() -> "SystemConfig":
    """当前线程生效的配置：求解线程返回注入的快照，其他线程返回全局默认。"""
    cfg = getattr(_ACTIVE, "cfg", None)
    return cfg if cfg is not None else CONFIG


@contextmanager
def use_config(cfg: "SystemConfig"):
    """在当前线程内临时生效一份配置快照（不可变），退出自动还原。"""
    _ACTIVE.cfg = cfg
    try:
        yield cfg
    finally:
        _ACTIVE.cfg = None


def internal_resistance_from_efficiency(efficiency: float, nominal_voltage_v: float,
                                        rated_power_kw: float) -> float:
    """
    由充放电效率反推等效内阻，使额定功率点的 I²R 损耗恰好等于 P(1-η)。

    推导：I = P/U，令 I²R = P(1-η)
          => (P/U)² · R = P(1-η)
          => R = (1-η) · U² / P      （P 取瓦特）

    这样热模型与 SOC 能量方程在额定点严格自洽：
    SOC 方程按 η 扣减的能量，恰好就是热模型算出来的那部分热，不重复计损。
    """
    return (1.0 - efficiency) * nominal_voltage_v ** 2 / (rated_power_kw * 1000.0)


def heat_pwl_breakpoints(cfg: BatteryConfig, num_segments: int = 6):
    """
    生成产热曲线 P_heat = k·P² 的分段线性（chord）断点，用于 MILP 中的线性化。

    返回 (p_points, q_points)：功率断点 kW 与对应产热 W。

    为什么用 chord（弦）而不是内插：
    P² 是凸函数，弦位于曲线**上方**，即在任意区间内 chord(P) >= k·P²。
    温度约束形如 T <= T_max，T 关于产热单调增，用高估的产热得到的温度也偏高，
    因此约束是**保守安全**的：满足 chord 约束 => 一定满足真实物理约束。
    """
    # 量纲换算：产热 Q(W) = I²R = (P_kW·1000/U)² · R  =>  k_kw = R·(1+reaction_heat)·1e6/U²
    # （原先这里还有一行不带 1e6 的中间量 k，从未被读过——它算的是"P 以 W 为单位"的
    #  系数，而本函数的入参 p_points 是 kW，用错就会把产热少算 100 万倍。删掉以免误用。）
    # 注：BatteryThermalModel 放电系数为 1 + reaction_heat_coeff (1.05)，充电吸热为
    # 1 - 0.5 * reaction_heat_coeff (0.975)。MILP 在不额外引入二进制互斥变量的前提下
    # 统一采用放电侧上界弦线近似，充电侧存在约 7.7%（1.05/0.975 - 1）的安全保守裕度。
    k_kw = cfg.internal_resistance_ohm * (1 + cfg.reaction_heat_coeff) * 1e6 / cfg.nominal_voltage_v ** 2
    p_points = np.linspace(0.0, cfg.rated_power_kw, num_segments + 1)
    q_points = k_kw * p_points ** 2
    return p_points, q_points
