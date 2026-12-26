# -*- coding: utf-8 -*-
"""Docker / 本地单测通用的物理 HIL 储能仿真器（独立读取 config/sunspec/*.json）。

设计纪律：
- 禁止导入 src.adapters.sunspec_modbus 的偏移定义，避免驱动与仿真器共用错表互相掩盖；
- 提供自定义桥接 DataBlock，在 self._lock 下实时映射 getValues/setValues 到 sim 状态；
- run_tcp_server() 兼容 pymodbus 3.10+/3.17 与旧 3.7-3.9，内置 1s 后台物理线程与
  127.0.0.1 HTTP 故障注入端点（POST /fault）；
- 内置 5 类故障注入：disconnect、silent_drop_write、bms_derate、estop、sensor_stuck。
"""
from __future__ import annotations

import json
import threading
import time
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

_SUNS_MAGIC = (0x5375, 0x6E53)
_SUNS_END_MODEL_ID = 0xFFFF
_SUNSPEC_DIR = Path(__file__).resolve().parents[1] / "config" / "sunspec"


def _load_model_layout(json_path: Path) -> Tuple[int, int, Dict[str, int]]:
    """独立解析 SunSpec JSON 模型，返回 (model_id, length, {point_name: offset})。"""
    raw = json.loads(json_path.read_text(encoding="utf-8"))
    model_id = int(raw["id"])
    pts = raw.get("group", {}).get("points", [])
    offsets: Dict[str, int] = {}
    off = 2
    for pt in pts:
        name = str(pt.get("name", ""))
        if name in ("ID", "L"):
            continue
        offsets[name] = off
        off += 1
    return model_id, off - 2, offsets


def _decode_int16(raw: int) -> int:
    val = int(raw) & 0xFFFF
    return val - 0x10000 if val >= 0x8000 else val


def _encode_int16(value: float, sf: int) -> int:
    scaled = int(round(float(value) * (10.0 ** (-int(sf)))))
    return max(-32768, min(32767, scaled)) & 0xFFFF


def _encode_uint16(value: float, sf: int = 0) -> int:
    scaled = int(round(float(value) * (10.0 ** (-int(sf)))))
    return max(0, min(65535, scaled))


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
        model_123_path: Optional[Path] = None,
        model_124_path: Optional[Path] = None,
    ) -> None:
        self._lock = threading.Lock()
        _, self.m123_len, self.m123_offsets = _load_model_layout(model_123_path or (_SUNSPEC_DIR / "model_123.json"))
        _, self.m124_len, self.m124_offsets = _load_model_layout(model_124_path or (_SUNSPEC_DIR / "model_124.json"))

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
        self.m124_addr = self.m123_addr + 2 + self.m123_len
        self.end_addr = self.m124_addr + 2 + self.m124_len
        self._init_registers()

    def _init_registers(self) -> None:
        self._regs.clear()
        self._regs[self.BASE_ADDR] = _SUNS_MAGIC[0]
        self._regs[self.BASE_ADDR + 1] = _SUNS_MAGIC[1]

        # Model 1: Common
        self._regs[self.m1_addr] = 1
        self._regs[self.m1_addr + 1] = self.M1_LEN
        for i in range(self.M1_LEN):
            self._regs[self.m1_addr + 2 + i] = 0

        # Model 123: Immediate Controls (length=24)
        self._regs[self.m123_addr] = 123
        self._regs[self.m123_addr + 1] = self.m123_len
        for off in self.m123_offsets.values():
            self._regs[self.m123_addr + off] = 0
        self._regs[self.m123_addr + self.m123_offsets["WMaxLimPct_SF"]] = (-2) & 0xFFFF
        self._regs[self.m123_addr + self.m123_offsets["OutPFSet_SF"]] = (-3) & 0xFFFF
        self._regs[self.m123_addr + self.m123_offsets["VArPct_SF"]] = (-2) & 0xFFFF

        # Model 124: Basic Storage (length=24)
        self._regs[self.m124_addr] = 124
        self._regs[self.m124_addr + 1] = self.m124_len
        for off in self.m124_offsets.values():
            self._regs[self.m124_addr + off] = 0
        # WChaMax_SF = 2 -> 单位 100W，1000kW = 1,000,000W -> 10000
        self._set124("WChaMax_SF", 2 & 0xFFFF)
        self._set124("WChaMax", _encode_uint16(self.rated_power_kw * 1000.0, 2))
        self._set124("ChaState_SF", (-2) & 0xFFFF)
        self._set124("ChaState", _encode_uint16(self.soc * 100.0, -2))
        self._set124("InOutWRte_SF", (-2) & 0xFFFF)
        self._set124("InOutWRte_RvrtTms", 60)

        # End Model
        self._regs[self.end_addr] = _SUNS_END_MODEL_ID
        self._regs[self.end_addr + 1] = 0

    def _p124(self, name: str) -> int:
        return self.m124_addr + self.m124_offsets[name]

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

    def _read_raw_locked(self, address: int, count: int) -> List[int]:
        if self.fault_disconnect:
            raise TimeoutError("HIL 模拟通信断开/超时")
        src = self._stuck_snapshot if (self.fault_sensor_stuck and self._stuck_snapshot is not None) else self._regs
        return [src.get(int(address) + i, 0) for i in range(int(count))]

    def _write_raw_locked(self, address: int, value: int) -> None:
        if self.fault_disconnect:
            raise TimeoutError("HIL 模拟通信断开/超时")
        addr = int(address)
        val = int(value) & 0xFFFF
        self.write_log.append((addr, val))
        if self.fault_silent_drop_write:
            return
        self._regs[addr] = val
        if addr in (
            self._p124("OutWRte"),
            self._p124("InWRte"),
            self._p124("StorCtl_Mod"),
            self._p124("InOutWRte_RvrtTms"),
        ):
            rvrt = self._get124("InOutWRte_RvrtTms")
            self.revert_countdown_s = float(rvrt) if rvrt > 0 else 0.0

    def read_holding_registers(
        self, address: int, count: int = 1, slave: int = 1, device_id: Optional[int] = None
    ) -> _SimResp:
        del slave, device_id
        with self._lock:
            return _SimResp(registers=self._read_raw_locked(address, count), _err=False)

    def write_register(
        self, address: int, value: int, slave: int = 1, device_id: Optional[int] = None
    ) -> _SimResp:
        del slave, device_id
        with self._lock:
            self._write_raw_locked(address, value)
            return _SimResp(registers=[int(value) & 0xFFFF], _err=False)

    def write_registers(
        self, address: int, values: Sequence[int], slave: int = 1, device_id: Optional[int] = None
    ) -> _SimResp:
        del slave, device_id
        with self._lock:
            for i, v in enumerate(values):
                self._write_raw_locked(int(address) + i, int(v))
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
                    ctl_mod = 0
                    self._set124("StorCtl_Mod", 0)
                    self._set124("OutWRte", 0)
                    self._set124("InWRte", 0)

            out_pct = _decode_int16(self._get124("OutWRte")) * 0.01
            in_pct = _decode_int16(self._get124("InWRte")) * 0.01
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

            heat_c_per_s = 0.0005 * (abs(p_kw) / max(self.rated_power_kw, 1.0)) ** 2
            cool_c_per_s = 0.0002 * (self.temp_c - self.ambient_temp_c)
            self.temp_c += (heat_c_per_s - cool_c_per_s) * float(dt_s)
            self.actual_power_kw = p_kw

            self._set124("ChaState", _encode_uint16(self.soc * 100.0, -2))
            self._set124("WChaMax", _encode_uint16(self.rated_power_kw * 1000.0, 2))
            if ctl_mod == 0:
                self._set124("OutWRte", _encode_int16(0.0, -2))
                self._set124("InWRte", _encode_int16(0.0, -2))

            return {
                "soc": self.soc,
                "temp_c": self.temp_c,
                "actual_power_kw": self.actual_power_kw,
                "allowed_power_kw": p_lim,
                "stor_ctl_mod": float(ctl_mod),
                "revert_countdown_s": self.revert_countdown_s,
                "fault_bitmap": float(self.fault_bitmap),
            }


class SimBridgeDataBlock:
    """动态桥接 DataBlock（实时将读写转发至 HILBessModbusSimulator，不静态拷贝）。"""

    def __init__(self, sim: HILBessModbusSimulator) -> None:
        self.sim = sim
        self.address = sim.BASE_ADDR
        self.count = sim.end_addr - sim.BASE_ADDR + 4

    def validate(self, address: int, count: int = 1) -> bool:
        with self.sim._lock:
            if self.sim.fault_disconnect:
                return False
            return address >= self.address and (address + count) <= (self.address + self.count)

    def getValues(self, address: int, count: int = 1) -> List[int]:  # noqa: N802
        with self.sim._lock:
            return self.sim._read_raw_locked(address, count)

    def setValues(self, address: int, values: Sequence[int]) -> None:  # noqa: N802
        with self.sim._lock:
            for i, v in enumerate(values):
                self.sim._write_raw_locked(int(address) + i, int(v))

    def reset(self) -> None:
        with self.sim._lock:
            self.sim._init_registers()


def start_fault_http_server(
    sim: HILBessModbusSimulator,
    *,
    host: str = "127.0.0.1",
    port: int = 0,
) -> ThreadingHTTPServer:
    """启动轻量故障注入 HTTP 服务（仅监听 127.0.0.1：POST /fault）。"""

    class _Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:  # noqa: N802
            if self.path != "/fault":
                self.send_response(404)
                self.end_headers()
                return
            length = int(self.headers.get("Content-Length", "0") or 0)
            body = json.loads(self.rfile.read(length).decode("utf-8") or "{}")
            try:
                sim.inject_fault(str(body["kind"]), body.get("value", True))
                resp = json.dumps({"ok": True, "kind": body["kind"]}).encode("utf-8")
                self.send_response(200)
            except (KeyError, ValueError) as exc:
                resp = json.dumps({"ok": False, "detail": str(exc)}).encode("utf-8")
                self.send_response(400)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(resp)))
            self.end_headers()
            self.wfile.write(resp)

        def log_message(self, format: str, *args) -> None:  # noqa: A002
            del format, args

    return ThreadingHTTPServer((host, int(port)), _Handler)


def build_pymodbus_context(sim: HILBessModbusSimulator):
    """兼容 pymodbus 3.17 (async old_simulator 动态桥接) 与旧 3.7-3.9 (ModbusSlaveContext/slaves=)。"""
    from pymodbus.datastore import ModbusSequentialDataBlock, ModbusServerContext  # type: ignore[import-not-found]

    bridge = SimBridgeDataBlock(sim)

    if hasattr(ModbusServerContext, "async_getValues"):
        from pymodbus.datastore.context import ModbusControlBlock  # type: ignore[import-not-found]
        from pymodbus.pdu.pdu import ExcCodes  # type: ignore[import-not-found]

        class _DynamicBridgeContext(ModbusServerContext):  # type: ignore[misc]
            """直接将 async_getValues / async_setValues 动态转发至 SimBridgeDataBlock。"""

            def __init__(self, inner: SimBridgeDataBlock) -> None:
                self._inner = inner
                self.old_simulator = True
                self.simdevices = []
                self._devices = {0: self, 1: self}
                self._mcb = ModbusControlBlock()

            def getMCB(self, device_id: int):  # noqa: N802
                del device_id
                return self._mcb

            def device_ids(self) -> List[int]:
                return [0, 1]

            async def async_getValues(
                self, device_id: int, func_code: int, address: int, count: int = 1
            ):
                del device_id
                # pymodbus 3.17 处理 FC6 写单寄存器后也会调用 async_getValues(fc=6) 回显确认
                if func_code not in (3, 4, 6):
                    return ExcCodes.ILLEGAL_FUNCTION
                if self._inner.sim.fault_disconnect:
                    return ExcCodes.DEVICE_FAILURE
                if not self._inner.validate(int(address), int(count)):
                    return ExcCodes.ILLEGAL_ADDRESS
                try:
                    return self._inner.getValues(int(address), int(count))
                except (TimeoutError, OSError):
                    return ExcCodes.DEVICE_FAILURE

            async def async_setValues(
                self,
                device_id: int,
                func_code: int,
                address: int,
                values: Sequence[int] | Sequence[bool],
            ):
                del device_id
                if func_code not in (6, 16):
                    return ExcCodes.ILLEGAL_FUNCTION
                if self._inner.sim.fault_disconnect:
                    return ExcCodes.DEVICE_FAILURE
                int_vals = [int(v) & 0xFFFF for v in values]
                if not self._inner.validate(int(address), len(int_vals)):
                    return ExcCodes.ILLEGAL_ADDRESS
                try:
                    self._inner.setValues(int(address), int_vals)
                    return None
                except (TimeoutError, OSError):
                    return ExcCodes.DEVICE_FAILURE

        return _DynamicBridgeContext(bridge)

    class _PyModbusBridge(ModbusSequentialDataBlock):  # type: ignore[misc]
        def __init__(self, inner: SimBridgeDataBlock) -> None:
            super().__init__(inner.address, [0] * inner.count)
            self._inner = inner

        def validate(self, address: int, count: int = 1) -> bool:
            return self._inner.validate(address, count)

        def getValues(self, address: int, count: int = 1) -> List[int]:  # noqa: N802
            return self._inner.getValues(address, count)

        def setValues(self, address: int, values: Sequence[int]) -> None:  # noqa: N802
            self._inner.setValues(address, values)

    block = _PyModbusBridge(bridge)
    from pymodbus.datastore import ModbusSlaveContext  # type: ignore[import-not-found]

    slv = ModbusSlaveContext(hr=block)
    return ModbusServerContext(slaves=slv, single=True)


def run_tcp_server(
    host: str = "127.0.0.1",
    port: int = 5020,
    *,
    sim: Optional[HILBessModbusSimulator] = None,
    step_interval_s: float = 1.0,
    fault_http_port: Optional[int] = None,
    stop_event: Optional[threading.Event] = None,
) -> None:  # pragma: no cover
    """安装 pymodbus 后启动动态桥接 Modbus TCP HIL 服务端与 1s 后台物理线程。"""
    try:
        from pymodbus.server import StartTcpServer  # type: ignore[import-not-found]
    except ImportError as exc:
        raise RuntimeError("启动 Modbus TCP HIL 服务需要安装 requirements-hil.txt（pymodbus）") from exc

    active_sim = sim or HILBessModbusSimulator()
    stopper = stop_event or threading.Event()

    def _phys_loop() -> None:
        while not stopper.is_set():
            t0 = time.monotonic()
            active_sim.step(step_interval_s)
            rem = max(0.0, float(step_interval_s) - (time.monotonic() - t0))
            stopper.wait(rem)

    threading.Thread(target=_phys_loop, daemon=True, name="hil-phys").start()
    fault_srv = None
    if fault_http_port is not None:
        fault_srv = start_fault_http_server(active_sim, host="127.0.0.1", port=fault_http_port)
        threading.Thread(target=fault_srv.serve_forever, daemon=True, name="hil-fault-http").start()

    context = build_pymodbus_context(active_sim)
    try:
        StartTcpServer(context=context, address=(host, int(port)))
    finally:
        stopper.set()
        if fault_srv is not None:
            fault_srv.shutdown()
            fault_srv.server_close()


if __name__ == "__main__":  # pragma: no cover
    import os

    run_tcp_server(
        host=os.getenv("HIL_MODBUS_HOST", "127.0.0.1"),
        port=int(os.getenv("HIL_MODBUS_PORT", "5020")),
        fault_http_port=int(os.getenv("HIL_FAULT_PORT", "9109")),
    )
