# -*- coding: utf-8 -*-
"""Docker / 本地单测通用的物理 HIL 储能仿真器（暴露标准 SunSpec Model 1/123/124）。

特性：
- 零强依赖 pymodbus：直接提供兼容 pymodbus 的 read_holding_registers / write_register 接口，
  便于在无网络 CI 与本地单测中零端口开销闭环验证；
- 安装 pymodbus 后可通过 run_tcp_server() 暴露真实 Modbus TCP 端口（默认 5020）；
- 1s 步长积分 SOC、电池温度、BMS 动态降额以及真实 InOutWRte_RvrtTms 倒计时归零逻辑；
- 内置 5 类故障注入：disconnect、silent_drop_write、bms_derate、estop、sensor_stuck。
"""
from __future__ import annotations

import threading
from dataclasses import dataclass
from typing import Dict, List, Optional, Sequence

from src.adapters.sunspec_modbus import (
    SUNS_END_MODEL_ID,
    SUNS_MAGIC,
    SUNSPEC_MODEL_123_DEF,
    SUNSPEC_MODEL_124_DEF,
    decode_point,
    encode_int16_clamped,
    encode_uint16_clamped,
)


@dataclass
class _SimResp:
    registers: List[int]
    _err: bool = False

    def isError(self) -> bool:
        return self._err


class HILBessModbusSimulator:
    """暴露 SunSpec Model 1 / 123 / 124 的物理 HIL 储能仿真器。"""

    BASE_ADDR = 40000
    M1_LEN = 66

    def __init__(
        self,
        *,
        rated_power_kw: float = 1000.0,
        capacity_kwh: float = 2000.0,
        initial_soc: float = 0.55,
        initial_temp_c: float = 28.0,
        ambient_temp_c: float = 26.0,
        charge_eff: float = 0.95,
        discharge_eff: float = 0.95,
    ) -> None:
        self._lock = threading.Lock()
        self.rated_power_kw = float(rated_power_kw)
        self.capacity_kwh = float(capacity_kwh)
        self.soc = float(initial_soc)
        self.temp_c = float(initial_temp_c)
        self.ambient_temp_c = float(ambient_temp_c)
        self.charge_eff = float(charge_eff)
        self.discharge_eff = float(discharge_eff)
        self.actual_power_kw = 0.0
        self.revert_countdown_s: float = 0.0
        self.fault_bitmap: int = 0
        self.bms_derate_ratio: float = 1.0
        self.load_kw: float = 1200.0

        # 故障注入开关（5 类）
        self.fault_disconnect: bool = False
        self.fault_silent_drop_write: bool = False
        self.fault_estop: bool = False
        self.fault_sensor_stuck: bool = False
        self._stuck_snapshot: Optional[Dict[int, int]] = None

        self.write_log: List[tuple[int, int]] = []
        self._regs: Dict[int, int] = {}
        self.m1_addr = self.BASE_ADDR + 2
        self.m123_addr = self.m1_addr + 2 + self.M1_LEN
        self.m124_addr = self.m123_addr + 2 + SUNSPEC_MODEL_123_DEF.length
        self.end_addr = self.m124_addr + 2 + SUNSPEC_MODEL_124_DEF.length
        self._init_registers()

    def _init_registers(self) -> None:
        self._regs.clear()
        self._regs[self.BASE_ADDR] = SUNS_MAGIC[0]
        self._regs[self.BASE_ADDR + 1] = SUNS_MAGIC[1]

        # Model 1: Common
        self._regs[self.m1_addr] = 1
        self._regs[self.m1_addr + 1] = self.M1_LEN
        for i in range(self.M1_LEN):
            self._regs[self.m1_addr + 2 + i] = 0

        # Model 123: Immediate Controls
        self._regs[self.m123_addr] = 123
        self._regs[self.m123_addr + 1] = SUNSPEC_MODEL_123_DEF.length
        for pt in SUNSPEC_MODEL_123_DEF.points.values():
            self._regs[self.m123_addr + pt.offset] = 0
        self._regs[self.m123_addr + SUNSPEC_MODEL_123_DEF.points["WMaxLimPct_SF"].offset] = (-2) & 0xFFFF
        self._regs[self.m123_addr + SUNSPEC_MODEL_123_DEF.points["OutPFSet_SF"].offset] = (-3) & 0xFFFF
        self._regs[self.m123_addr + SUNSPEC_MODEL_123_DEF.points["VArPct_SF"].offset] = (-2) & 0xFFFF

        # Model 124: Basic Storage
        self._regs[self.m124_addr] = 124
        self._regs[self.m124_addr + 1] = SUNSPEC_MODEL_124_DEF.length
        for pt in SUNSPEC_MODEL_124_DEF.points.values():
            self._regs[self.m124_addr + pt.offset] = 0
        # WChaMax_SF = 2 -> 单位 100W，1000kW = 1,000,000W -> 10000
        self._set124("WChaMax_SF", 2 & 0xFFFF)
        self._set124("WChaMax", encode_uint16_clamped(self.rated_power_kw * 1000.0, 2))
        self._set124("ChaState_SF", (-2) & 0xFFFF)
        self._set124("ChaState", encode_uint16_clamped(self.soc * 100.0, -2))
        self._set124("InOutWRte_SF", (-2) & 0xFFFF)
        self._set124("InOutWRte_RvrtTms", 60)

        # End Model
        self._regs[self.end_addr] = SUNS_END_MODEL_ID
        self._regs[self.end_addr + 1] = 0

    def _p124(self, name: str) -> int:
        return self.m124_addr + SUNSPEC_MODEL_124_DEF.points[name].offset

    def _set124(self, name: str, raw: int) -> None:
        self._regs[self._p124(name)] = int(raw) & 0xFFFF

    def _get124(self, name: str) -> int:
        return self._regs.get(self._p124(name), 0)

    def inject_fault(self, kind: str, value: float | bool = True) -> None:
        """注入 5 类故障：disconnect / silent_drop_write / bms_derate / estop / sensor_stuck。"""
        with self._lock:
            if kind == "disconnect":
                self.fault_disconnect = bool(value)
            elif kind == "silent_drop_write":
                self.fault_silent_drop_write = bool(value)
            elif kind == "bms_derate":
                ratio = 0.5 if isinstance(value, bool) else max(0.0, min(1.0, float(value)))
                self.bms_derate_ratio = ratio
            elif kind == "estop":
                self.fault_estop = bool(value)
                self.fault_bitmap = 1 if self.fault_estop else 0
                if self.fault_estop:
                    self.actual_power_kw = 0.0
                    self._set124("StorCtl_Mod", 0)
            elif kind == "sensor_stuck":
                self.fault_sensor_stuck = bool(value)
                self._stuck_snapshot = dict(self._regs) if self.fault_sensor_stuck else None
            else:
                raise ValueError(f"未知故障类型：{kind!r}")

    def clear_fault(self, kind: str) -> None:
        if kind == "bms_derate":
            self.inject_fault(kind, 1.0)
        else:
            self.inject_fault(kind, False)

    @property
    def allowed_power_kw(self) -> float:
        temp_ratio = 1.0
        if self.temp_c >= 55.0:
            temp_ratio = 0.0
        elif self.temp_c > 45.0:
            temp_ratio = max(0.0, (55.0 - self.temp_c) / 10.0)
        return self.rated_power_kw * min(self.bms_derate_ratio, temp_ratio)

    def read_holding_registers(self, address: int, count: int = 1, slave: int = 1) -> _SimResp:
        del slave
        with self._lock:
            if self.fault_disconnect:
                raise TimeoutError("HIL 模拟通信断开/超时")
            src = self._stuck_snapshot if (self.fault_sensor_stuck and self._stuck_snapshot is not None) else self._regs
            regs = [src.get(int(address) + i, 0) for i in range(int(count))]
            return _SimResp(registers=regs, _err=False)

    def write_register(self, address: int, value: int, slave: int = 1) -> _SimResp:
        del slave
        with self._lock:
            if self.fault_disconnect:
                raise TimeoutError("HIL 模拟通信断开/超时")
            addr = int(address)
            val = int(value) & 0xFFFF
            self.write_log.append((addr, val))
            # 模拟 pymodbus 静默丢写：返回成功但不更新内部寄存器
            if self.fault_silent_drop_write:
                return _SimResp(registers=[val], _err=False)
            self._regs[addr] = val
            if addr in (
                self._p124("OutWRte"),
                self._p124("InWRte"),
                self._p124("StorCtl_Mod"),
                self._p124("InOutWRte_RvrtTms"),
            ):
                rvrt = self._get124("InOutWRte_RvrtTms")
                self.revert_countdown_s = float(rvrt) if rvrt > 0 else 0.0
            return _SimResp(registers=[val], _err=False)

    def write_registers(self, address: int, values: Sequence[int], slave: int = 1) -> _SimResp:
        for i, v in enumerate(values):
            self.write_register(int(address) + i, int(v), slave=slave)
        return _SimResp(registers=[int(v) & 0xFFFF for v in values], _err=False)

    def step(self, dt_s: float = 1.0) -> Dict[str, float]:
        """推进物理仿真 dt_s 秒：看门狗倒计时、SOC 演化、简化 RC 温升与 BMS 限流。"""
        with self._lock:
            dt_h = float(dt_s) / 3600.0
            ctl_mod = self._get124("StorCtl_Mod")
            rvrt_cfg = self._get124("InOutWRte_RvrtTms")

            if ctl_mod != 0 and rvrt_cfg > 0:
                self.revert_countdown_s = max(0.0, self.revert_countdown_s - float(dt_s))
                if self.revert_countdown_s <= 0.0:
                    # 硬件看门狗到期：自动释放控制权并归零
                    ctl_mod = 0
                    self._set124("StorCtl_Mod", 0)
                    self._set124("OutWRte", 0)
                    self._set124("InWRte", 0)

            out_pct = decode_point(self._get124("OutWRte"), "int16") * 0.01
            in_pct = decode_point(self._get124("InWRte"), "int16") * 0.01
            if self.fault_estop or ctl_mod == 0:
                target_kw = 0.0
            elif ctl_mod & 2:
                target_kw = (out_pct / 100.0) * self.rated_power_kw
            elif ctl_mod & 1:
                target_kw = -(in_pct / 100.0) * self.rated_power_kw
            else:
                target_kw = 0.0

            p_lim = self.allowed_power_kw
            p_kw = max(-p_lim, min(p_lim, target_kw))
            if p_kw > 0.0:
                self.soc -= p_kw * dt_h / (self.discharge_eff * self.capacity_kwh)
            elif p_kw < 0.0:
                self.soc += (-p_kw) * dt_h * self.charge_eff / self.capacity_kwh
            self.soc = max(0.0, min(1.0, self.soc))

            # 简化一阶热模型
            heat_c_per_s = 0.0005 * (abs(p_kw) / max(self.rated_power_kw, 1.0)) ** 2
            cool_c_per_s = 0.0002 * (self.temp_c - self.ambient_temp_c)
            self.temp_c += (heat_c_per_s - cool_c_per_s) * float(dt_s)
            self.actual_power_kw = p_kw

            self._set124("ChaState", encode_uint16_clamped(self.soc * 100.0, -2))
            self._set124("WChaMax", encode_uint16_clamped(self.rated_power_kw * 1000.0, 2))
            # 维持 InOutWRte 编码一致
            if ctl_mod == 0:
                self._set124("OutWRte", encode_int16_clamped(0.0, -2))
                self._set124("InWRte", encode_int16_clamped(0.0, -2))

            return {
                "soc": self.soc,
                "temp_c": self.temp_c,
                "actual_power_kw": self.actual_power_kw,
                "allowed_power_kw": p_lim,
                "stor_ctl_mod": float(ctl_mod),
                "revert_countdown_s": self.revert_countdown_s,
                "fault_bitmap": float(self.fault_bitmap),
            }


def run_tcp_server(host: str = "0.0.0.0", port: int = 5020) -> None:  # pragma: no cover
    """可选：安装 pymodbus 后启动真实 Modbus TCP 服务端。"""
    try:
        from pymodbus.datastore import (  # type: ignore[import-not-found]
            ModbusSequentialDataBlock,
            ModbusServerContext,
            ModbusSlaveContext,
        )
        from pymodbus.server import StartTcpServer  # type: ignore[import-not-found]
    except ImportError as exc:
        raise RuntimeError("启动 Modbus TCP HIL 服务需要安装可选依赖 edge：pip install -e '.[edge]'") from exc

    sim = HILBessModbusSimulator()
    vals = [sim._regs.get(sim.BASE_ADDR + i, 0) for i in range(sim.end_addr - sim.BASE_ADDR + 4)]
    store = ModbusSlaveContext(hr=ModbusSequentialDataBlock(sim.BASE_ADDR, vals))
    context = ModbusServerContext(slaves=store, single=True)
    StartTcpServer(context=context, address=(host, int(port)))


if __name__ == "__main__":  # pragma: no cover
    run_tcp_server()
