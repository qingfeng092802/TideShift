"""
电池寿命衰减模型

基于：
1. SOC区间衰减系数：深充深放衰减是浅充浅放的2-3倍
2. 循环寿命：6000次（80%DoD下）
3. 衰减成本折算：每次充放电的寿命损耗 × 电池总成本

核心思路：
- 将每次充放电的能量按SOC区间加权，得到等效循环次数
- 等效循环次数 / 总循环寿命 = 寿命损耗比例
- 寿命损耗比例 × 电池总成本 = 衰减成本

⚠️ 关于分母 `cycle_life` 的口径（P2.4 专项说明，别照着"常识"改）
------------------------------------------------------------------
分子是**按 SOC 区间加权后**的等效循环 `Σ(区间系数 × |ΔSOC|) / 2`，
分母是 **80%DoD 标称的 6000 次**。这两个口径严格来说不同源，代码注释
历史上只写了"偏保守"三个字，没说保守多少，也没说清"按 100%DoD 改成
4000 才是对的"这句话为什么是错的。这里把实测数写清楚：

寿命-深度关系按 80%DoD=6000 与 100%DoD=4000 两个锚点反解幂律
`L(d) = 4000 · d^(-k)`，`k = ln(6000/4000) / ln(1/0.8) = 1.8171`。

在本项目的实际运行窗口 `soc_min=0.20 / soc_max=0.90`（DoD=0.70）下：
- 本模型：一个完整充放循环计入 `equivalent_cycles = 0.9520`，
  成本 `0.9520 / 6000 × 1600000 = 253.87 元/循环`；
- 物理口径：`L(0.70) = 7648 次`，成本 `1600000 / 7648 = 209.22 元/循环`；
- 两者之比 **1.21 —— 本模型偏保守（高估衰减成本）**。

把分母换成 4000 会让保守度从 1.21 升到 **1.82 倍**，每循环成本从
253.87 涨到 380.80 元，方向与"改小分母＝更准"的直觉相反：分母变小＝
寿命更短＝每次循环更贵＝更容易把本来赚钱的需求响应判成不划算。
`Σ区间系数` 这一项（实际窗口下的加权倍数 1.425）本身就超过了
6000-vs-4000 的差异，所以现行口径在所有 DoD 上都是保守的
（DoD 0.2~1.0 实测保守度 1.17~3.10 倍）。

保守性由 `tests/test_physics_constants.py::test_degradation_is_conservative_vs_physical`
钉住：若哪天有人把分子改成不加权的 `|ΔSOC|/2`，或把分母改成 4000，
那条用例会失败并指出这里该重算。函数 `physical_lifetime_cycles()` 只用于
这条审计，**不在成本计算路径上**。
"""
import math
from dataclasses import dataclass
from typing import List, Optional, Tuple

import numpy as np

from src.utils.config import BatteryConfig, WarrantyConfig, active_config

# SOC 分段衰减的默认边界（与 BatteryConfig.degradation_coeff 键一一对应）
_SOC_BAND_KEYS: Tuple[Tuple[float, float, str], ...] = (
    (0.0, 0.2, "0.0-0.2"),
    (0.2, 0.5, "0.2-0.5"),
    (0.5, 0.8, "0.5-0.8"),
    (0.8, 1.0, "0.8-1.0"),
)


def soc_degradation_segments(
    cfg: BatteryConfig,
    clip_to_window: bool = False,
) -> List[Tuple[float, float, float]]:
    """返回 SOC 衰减区间列表 ``[(lo, hi, coeff), ...]``（MILP 与后验唯一事实来源）。

    ``clip_to_window=True`` 时按 ``[cfg.soc_min, cfg.soc_max]`` 裁剪并丢弃空段。
    衰减系数必须非负，否则会破坏分段积分线性化与吞吐分解的物理/数学正确性。
    """
    coeffs = cfg.degradation_coeff
    segments: List[Tuple[float, float, float]] = []
    lo_lim = float(cfg.soc_min) if clip_to_window else 0.0
    hi_lim = float(cfg.soc_max) if clip_to_window else 1.0
    for lo, hi, key in _SOC_BAND_KEYS:
        coeff = float(coeffs[key])
        if not math.isfinite(coeff) or coeff < 0.0:
            raise ValueError(f"SOC 区间 {key} 的衰减系数须为非负有限数，收到 {coeff!r}")
        seg_lo = max(lo, lo_lim)
        seg_hi = min(hi, hi_lim)
        if seg_hi - seg_lo > 1e-9:
            segments.append((seg_lo, seg_hi, coeff))
    if not segments:
        raise ValueError(f"SOC 运行区间 [{lo_lim}, {hi_lim}] 无法匹配任何有效衰减区间")
    return segments


@dataclass
class DegradationResult:
    """衰减计算结果"""
    equivalent_cycles: float          # 等效循环次数
    degradation_ratio: float          # 寿命衰减比例
    degradation_cost_yuan: float      # 衰减成本 元
    soc_trajectory: np.ndarray        # SOC轨迹
    throughput_kwh: float             # 总充放电吞吐量 kWh


class BatteryDegradationModel:
    """电池寿命衰减模型"""

    def __init__(self, config=None):
        self.cfg = config or active_config().battery

    def get_soc_degradation_coeff(self, soc: float) -> float:
        """
        获取当前SOC区间的衰减系数

        SOC区间划分：
        - 0.0-0.2: 极低区，衰减系数3.0（锂析出风险高）
        - 0.2-0.5: 中低区，衰减系数1.5
        - 0.5-0.8: 最佳区，衰减系数1.0
        - 0.8-1.0: 高区，衰减系数2.0（固体电解质界面膜增长快）
        """
        coeffs = self.cfg.degradation_coeff
        if soc < 0.2:
            return coeffs["0.0-0.2"]
        elif soc < 0.5:
            return coeffs["0.2-0.5"]
        elif soc < 0.8:
            return coeffs["0.5-0.8"]
        else:
            return coeffs["0.8-1.0"]

    def compute_degradation_from_soc_trajectory(
        self, soc_trajectory: np.ndarray, time_step_hours: float = 0.25
    ) -> DegradationResult:
        """
        基于 SOC 轨迹做**精确分段积分**计算寿命衰减。

        对每一步 SOC 变化区间 ``[min(s_t, s_{t+1}), max(s_t, s_{t+1})]``，按各 SOC
        区间的重叠长度乘以对应衰减系数积分求和：
            weighted_delta[t] = Σ_k max(0, min(b_t, hi_k) - max(a_t, lo_k)) * coeff_k
        相比中点阶跃近似，此口径消除了区间边界跳变，并与 MILP 目标函数严格同源。
        """
        soc_arr = np.asarray(soc_trajectory, dtype=float)
        if soc_arr.ndim != 1 or len(soc_arr) < 2:
            return DegradationResult(0.0, 0.0, 0.0, soc_arr, 0.0)

        # SOC 轨迹含 NaN/Inf 时行为未定义，显式校验早暴露
        if not np.isfinite(soc_arr).all():
            raise ValueError("SOC 轨迹含 NaN/Inf，无法计算寿命衰减——请检查上游充放电功率曲线")
        if time_step_hours <= 0 or not math.isfinite(time_step_hours):
            raise ValueError(f"time_step_hours 须为正有限数，收到 {time_step_hours!r}")

        segments = soc_degradation_segments(self.cfg, clip_to_window=False)
        a = np.minimum(soc_arr[:-1], soc_arr[1:])
        b = np.maximum(soc_arr[:-1], soc_arr[1:])
        abs_delta_soc = b - a

        weighted_delta = np.zeros_like(abs_delta_soc, dtype=float)
        for lo, hi, coeff in segments:
            overlap = np.maximum(0.0, np.minimum(b, hi) - np.maximum(a, lo))
            weighted_delta += overlap * coeff

        # 若存在超出 [0, 1] 的非法 SOC 变化（防御性兜底），按最近边界区间系数补计
        low_ov = np.maximum(0.0, np.minimum(b, 0.0) - a)
        high_ov = np.maximum(0.0, b - np.maximum(a, 1.0))
        if np.any(low_ov > 0) or np.any(high_ov > 0):
            weighted_delta += low_ov * segments[0][2] + high_ov * segments[-1][2]

        # 等效循环次数 = 加权总 |ΔSOC| / 2（一次完整循环 = 充 + 放）
        total_weighted_soc = float(np.sum(weighted_delta))
        equivalent_cycles = total_weighted_soc / 2.0

        # 实际吞吐量（kWh）
        throughput_kwh = float(np.sum(abs_delta_soc) * self.cfg.rated_capacity_kwh)

        # 衰减比例 = 等效循环次数 / 标称循环寿命（80%DoD 标称寿命，实测全 DoD 保守）
        degradation_ratio = equivalent_cycles / self.cfg.cycle_life
        degradation_cost = degradation_ratio * self.cfg.total_battery_cost

        return DegradationResult(
            equivalent_cycles=equivalent_cycles,
            degradation_ratio=degradation_ratio,
            degradation_cost_yuan=degradation_cost,
            soc_trajectory=soc_arr,
            throughput_kwh=throughput_kwh,
        )

    def compute_degradation_from_power(
        self, power_profile_kw: np.ndarray,
        initial_soc: float = 0.5,
        time_step_hours: float = 0.25,
        *,
        clip_soc: bool = True,
    ) -> DegradationResult:
        """
        基于充放电功率曲线计算衰减。

        参数：
            power_profile_kw: 充放电功率 kW（正放电，负充电）
            initial_soc: 初始 SOC
            time_step_hours: 时间步长（小时）
            clip_soc: True 时按配置的 [soc_min, soc_max] 裁剪（兼容既有边界测试）
        """
        p_arr = np.asarray(power_profile_kw, dtype=float)
        if not np.isfinite(p_arr).all():
            raise ValueError("power_profile_kw 含 NaN/Inf，无法计算寿命衰减")
        if time_step_hours <= 0 or not math.isfinite(time_step_hours):
            raise ValueError(f"time_step_hours 须为正有限数，收到 {time_step_hours!r}")
        if self.cfg.rated_capacity_kwh <= 0:
            raise ValueError(f"rated_capacity_kwh 须为正数，收到 {self.cfg.rated_capacity_kwh!r}")
        if not (0.0 < self.cfg.charge_efficiency <= 1.0 and 0.0 < self.cfg.discharge_efficiency <= 1.0):
            raise ValueError("充放电效率须位于 (0, 1] 区间")

        n = len(p_arr)
        soc = np.zeros(n + 1, dtype=float)
        soc[0] = float(initial_soc)
        cap = self.cfg.rated_capacity_kwh
        eta_c = self.cfg.charge_efficiency
        eta_d = self.cfg.discharge_efficiency
        s_lo, s_hi = self.cfg.soc_min, self.cfg.soc_max

        for i in range(n):
            power = float(p_arr[i])
            if power < 0.0:  # 充电
                nxt = soc[i] + (-power) * time_step_hours * eta_c / cap
            else:  # 放电
                nxt = soc[i] - power * time_step_hours / (eta_d * cap)
            if clip_soc:
                if nxt < s_lo:
                    nxt = s_lo
                elif nxt > s_hi:
                    nxt = s_hi
            soc[i + 1] = nxt

        return self.compute_degradation_from_soc_trajectory(soc, time_step_hours)

    def estimate_degradation_cost(
        self, charge_energy_kwh: float, discharge_energy_kwh: float,
        avg_soc: float = 0.5, soc_range: Tuple[float, float] = (0.2, 0.9)
    ) -> float:
        """
        快速估算衰减成本（用于优化目标函数）

        参数：
            charge_energy_kwh: 充电能量 kWh
            discharge_energy_kwh: 放电能量 kWh
            avg_soc: 平均SOC
            soc_range: SOC运行区间 (min, max)

        返回：
            衰减成本 元
        """
        # 等效循环次数（取充放电的较大值）
        throughput = max(charge_energy_kwh, discharge_energy_kwh)
        dod = soc_range[1] - soc_range[0]  # 放电深度
        # soc_range 上下限相等时除零 → ZeroDivisionError/inf。显式拒绝非法区间。
        if dod <= 1e-9:
            raise ValueError(f"soc_range 上下限相等（{soc_range}），DoD 为零无法折算等效循环")
        equivalent_cycles = throughput / (self.cfg.rated_capacity_kwh * dod)

        # SOC区间衰减系数（取平均）
        coeff = self.get_soc_degradation_coeff(avg_soc)

        # 加权等效循环
        weighted_cycles = equivalent_cycles * coeff

        # 衰减成本
        # 分母口径同 compute_degradation_from_soc_trajectory：80%DoD 标称寿命
        # 配区间加权分子，实测偏保守。见模块 docstring 的推导，别单独改这里。
        degradation_ratio = weighted_cycles / self.cfg.cycle_life
        return degradation_ratio * self.cfg.total_battery_cost


def physical_lifetime_cycles(dod: float, life_at_80: float = 6000.0,
                             life_at_100: float = 4000.0) -> float:
    """按幂律寿命-深度关系反解给定 DoD 下的循环寿命（审计用，不在成本路径上）。

    两个锚点（80%DoD=6000 次、100%DoD=4000 次）定出 `L(d) = life_at_100 · d^(-k)`，
    `k = ln(life_at_80 / life_at_100) / ln(1 / 0.8)`。本项目取值下 k ≈ 1.8171。

    存在的唯一目的是让"本模型的衰减成本是否偏保守"这条性质可以被测试断言，
    而不是只写在注释里。生产代码不应调用它。
    """
    if not 0 < dod <= 1.0:
        raise ValueError(f"放电深度必须在 (0, 1] 内，收到 {dod}")
    k = math.log(life_at_80 / life_at_100) / math.log(1.0 / 0.8)
    return life_at_100 * dod ** (-k)


def calculate_lifetime_extension(
    optimized_cycles_per_year: float,
    baseline_cycles_per_year: float,
    cycle_life: int = 6000,
) -> dict:
    """
    计算寿命延长比例

    参数：
        optimized_cycles_per_year: 优化策略年等效循环次数
        baseline_cycles_per_year: 基准策略年等效循环次数
        cycle_life: 标称循环寿命

    返回：
        包含寿命年限、延长比例的字典
    """
    baseline_years = cycle_life / baseline_cycles_per_year if baseline_cycles_per_year > 0 else 0
    optimized_years = cycle_life / optimized_cycles_per_year if optimized_cycles_per_year > 0 else 0

    if baseline_years > 0:
        extension_ratio = (optimized_years - baseline_years) / baseline_years
    else:
        extension_ratio = 0

    return {
        "baseline_lifetime_years": round(baseline_years, 2),
        "optimized_lifetime_years": round(optimized_years, 2),
        "extension_ratio": round(extension_ratio, 4),
        "extension_percent": round(extension_ratio * 100, 1),
    }


def arrhenius_factor(
    temp_c: float | np.ndarray,
    *,
    ref_temp_c: float = 25.0,
    ea_over_r: float = 3000.0,
) -> np.ndarray:
    """Arrhenius 温度加速因子（25℃ 为 1.0，温度每升高显著加速老化）。"""
    t_k = np.asarray(temp_c, dtype=float) + 273.15
    ref_k = float(ref_temp_c) + 273.15
    return np.exp(float(ea_over_r) * (1.0 / ref_k - 1.0 / np.maximum(t_k, 200.0)))


def calendar_aging_cost_yuan(
    soc_trajectory: np.ndarray,
    temp_trajectory_c: np.ndarray,
    *,
    dt_hours: float,
    cfg: BatteryConfig,
    calendar_life_years: float = 15.0,
) -> float:
    """日历老化成本估算（高温、高 SOC 静置加速折寿）。"""
    soc_arr = np.asarray(soc_trajectory, dtype=float)
    t_arr = np.asarray(temp_trajectory_c, dtype=float)
    n = min(len(soc_arr), len(t_arr))
    if n == 0 or dt_hours <= 0:
        return 0.0
    s = soc_arr[:n]
    soc_stress = 0.6 + 0.8 * np.clip(s, 0.0, 1.0) ** 1.5
    temp_stress = arrhenius_factor(t_arr[:n])
    base_yuan_per_hour = cfg.total_battery_cost / (calendar_life_years * 8760.0)
    return float(np.sum(base_yuan_per_hour * dt_hours * soc_stress * temp_stress))


def compute_degradation_extended(
    model: BatteryDegradationModel,
    power_profile_kw: np.ndarray,
    temp_profile_c: np.ndarray,
    *,
    initial_soc: float = 0.5,
    time_step_hours: float = 0.25,
    enable_temp_aging: bool = False,
    enable_calendar_aging: bool = False,
    enable_self_discharge: bool = False,
) -> dict:
    """扩展寿命核算（默认全部开关关闭，开启后叠加 Arrhenius / 日历老化 / 自放电）。"""
    cfg = model.cfg
    p = np.asarray(power_profile_kw, dtype=float)
    t_arr = np.asarray(temp_profile_c, dtype=float)
    n = len(p)
    if len(t_arr) != n:
        raise ValueError("power_profile_kw 与 temp_profile_c 长度须一致")

    soc = np.zeros(n + 1, dtype=float)
    soc[0] = float(initial_soc)
    sd = cfg.self_discharge_rate if enable_self_discharge else 0.0
    cap = cfg.rated_capacity_kwh
    for i in range(n):
        s_prev = soc[i] * (1.0 - sd)
        if p[i] < 0.0:
            soc[i + 1] = s_prev + (-p[i]) * time_step_hours * cfg.charge_efficiency / cap
        else:
            soc[i + 1] = s_prev - p[i] * time_step_hours / (cfg.discharge_efficiency * cap)
        soc[i + 1] = float(np.clip(soc[i + 1], 0.0, 1.0))

    base = model.compute_degradation_from_soc_trajectory(soc, time_step_hours=time_step_hours)
    cyc_cost = float(base.degradation_cost_yuan)
    if enable_temp_aging and n > 0:
        segments = soc_degradation_segments(cfg, clip_to_window=False)
        a = np.minimum(soc[:-1], soc[1:])
        b = np.maximum(soc[:-1], soc[1:])
        t_fac = arrhenius_factor(t_arr)
        weighted = np.zeros(n, dtype=float)
        for lo, hi, coeff in segments:
            weighted += np.maximum(0.0, np.minimum(b, hi) - np.maximum(a, lo)) * coeff
        cyc_cost = float(np.sum(weighted * t_fac) / 2.0 / cfg.cycle_life * cfg.total_battery_cost)

    cal_cost = (
        calendar_aging_cost_yuan(soc[:-1], t_arr, dt_hours=time_step_hours, cfg=cfg)
        if enable_calendar_aging
        else 0.0
    )
    return {
        "cycle_degradation_yuan": round(cyc_cost, 2),
        "calendar_degradation_yuan": round(cal_cost, 2),
        "total_degradation_yuan": round(cyc_cost + cal_cost, 2),
        "soc_trajectory": soc,
        "equivalent_cycles": base.equivalent_cycles,
    }


def effective_life_years(
    annual_eq_cycles: float,
    *,
    warranty: Optional[WarrantyConfig] = None,
) -> Tuple[float, bool]:
    """返回 (受保修与日历年限共同约束的实际寿命年数, 是否触发循环寿命封顶)。"""
    w = warranty or active_config().warranty
    cal_life = max(0.1, float(w.calendar_life_years))
    cyc = max(float(annual_eq_cycles), 1e-6)
    cyc_life = max(0.1, float(w.warranty_cycles)) / cyc
    if cyc_life < cal_life:
        return round(cyc_life, 4), True
    return round(cal_life, 4), False


def capacity_fade_curve(
    years: int,
    *,
    eol_soh_ratio: float = 0.80,
    life_years: Optional[float] = None,
) -> np.ndarray:
    """生成第 1..years 年初的可用容量 SOH 比例曲线（线性退化至 EOL）。"""
    n = int(years)
    if n <= 0:
        return np.empty(0, dtype=float)
    eol = min(max(float(eol_soh_ratio), 0.1), 1.0)
    span = float(life_years) if life_years is not None and life_years > 0 else float(n)
    idx = np.arange(n, dtype=float)
    fade = 1.0 - (1.0 - eol) * np.clip(idx / max(span, 1e-6), 0.0, 1.0)
    return fade
