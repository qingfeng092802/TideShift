# -*- coding: utf-8 -*-
"""SunSpec Model 124 / 123 动态寻址驱动与非阻塞写后回读状态机。

设计纪律：
- 默认直接从 config/sunspec/model_124.json 与 model_123.json 加载官方字段偏移，
  严禁硬编码厂商固定绝对地址或与官方不符的手工偏移常量；
- 扫描 'SunS' 魔数沿 [model_id, length] 链表动态定位 model_base_addr；
- discover_sunspec_models() 仅捕获通信/协议异常，严禁吞掉 TypeError / AttributeError；
- SF 比例因子严校验 0x8000（-32768）未实现哨兵值，int16 编码执行饱和裁剪；
- 写入顺序固定：先写功率/斜坡/超时时间，最后写控制使能位（StorCtl_Mod / WMaxLim_Ena）；释放写 0；
- 回读校验采用非阻塞“本拍写、下拍回读”状态机，连续 3 拍失败自动告警并降级 manual。
"""
from __future__ import annotations

import inspect
import json
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from src.adapters.ems_protocol import EMSCommandResult
from src.utils.logger import get_logger

_log = get_logger("sunspec_modbus")

SUNS_MAGIC = (0x5375, 0x6E53)  # "SunS" big-endian
SUNS_END_MODEL_ID = 0xFFFF
SF_UNIMPLEMENTED = 0x8000

_SUNSPEC_CONFIG_DIR = Path(__file__).resolve().parents[2] / "config" / "sunspec"
DEFAULT_MODEL_124_PATH = _SUNSPEC_CONFIG_DIR / "model_124.json"
DEFAULT_MODEL_123_PATH = _SUNSPEC_CONFIG_DIR / "model_123.json"


def _protocol_comm_exceptions() -> Tuple[type[BaseException], ...]:
    """仅返回真实通信/协议异常集合，绝不吞掉 TypeError / AttributeError。"""
    base: List[type[BaseException]] = [OSError, TimeoutError, ConnectionError]
    try:
        from pymodbus.exceptions import ModbusException  # type: ignore[import-not-found]

        base.append(ModbusException)
    except ImportError:
        pass
    return tuple(base)


def call_modbus(fn: Callable[..., Any], *args: Any, unit_id: int = 1, **kwargs: Any) -> Any:
    """兼容 pymodbus 3.10+/3.17 (device_id=) 与旧 3.7-3.9 / mock (slave=) 的统一调用层。"""
    try:
        sig = inspect.signature(fn)
        params = sig.parameters
        if "device_id" in params:
            return fn(*args, device_id=int(unit_id), **kwargs)
        if "slave" in params:
            return fn(*args, slave=int(unit_id), **kwargs)
        if any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()):
            return fn(*args, device_id=int(unit_id), **kwargs)
    except (TypeError, ValueError):
        pass
    return fn(*args, slave=int(unit_id), **kwargs)


@dataclass(frozen=True)
class SunSpecPointDef:
    name: str
    offset: int  # 相对 model_base_addr（含 +2 头部 ID/L）
    ptype: str   # "uint16" | "int16" | "bitfield16" | "enum16" | "sunssf"
    sf_name: Optional[str] = None


@dataclass(frozen=True)
class SunSpecModelDef:
    model_id: int
    length: int
    points: Dict[str, SunSpecPointDef]


def _build_model_def(model_id: int, spec_rows: Sequence[Tuple[str, str, Optional[str]]]) -> SunSpecModelDef:
    """按官方 JSON/XML 顺序从 offset=2（跳过 ID 与 L 头部）自动累加相对偏移。"""
    pts: Dict[str, SunSpecPointDef] = {}
    off = 2
    for name, ptype, sf_name in spec_rows:
        pts[name] = SunSpecPointDef(name=name, offset=off, ptype=ptype, sf_name=sf_name)
        off += 1
    return SunSpecModelDef(model_id=model_id, length=off - 2, points=pts)


def load_sunspec_model_json(path: str | Path) -> SunSpecModelDef:
    """从官方 SunSpec model_*.json 文件解析字段相对偏移（跳过 ID/L 头部）。"""
    raw = json.loads(Path(path).read_text(encoding="utf-8"))
    model_id = int(raw["id"])
    group_pts = raw.get("group", {}).get("points", [])
    rows: List[Tuple[str, str, Optional[str]]] = []
    for pt in group_pts:
        name = str(pt.get("name", ""))
        if name in ("ID", "L"):
            continue
        rows.append((name, str(pt.get("type", "uint16")), pt.get("sf")))
    if not rows:
        raise ValueError(f"无效 SunSpec 模型定义文件：{path}")
    return _build_model_def(model_id, rows)


def decode_sunssf(raw: int) -> int:
    """解码 SunSpec sunssf（int16 幂指数），遇 0x8000 未实现哨兵立即报错。"""
    val = int(raw) & 0xFFFF
    if val == SF_UNIMPLEMENTED:
        raise ValueError("SunSpec 比例因子 SF=0x8000（未实现），拒绝使用错误缩放系数")
    return val - 0x10000 if val >= 0x8000 else val


def decode_point(raw: int, ptype: str) -> int:
    val = int(raw) & 0xFFFF
    if ptype in ("int16", "sunssf") and val >= 0x8000:
        return val - 0x10000
    return val


def encode_int16_clamped(value: float, sf: int) -> int:
    """按 10^(-sf) 缩放并执行 int16 [-32768, 32767] 饱和裁剪，返回 16 位无符号寄存器值。"""
    scaled = int(round(float(value) * (10.0 ** (-int(sf)))))
    clamped = max(-32768, min(32767, scaled))
    return clamped & 0xFFFF


def encode_uint16_clamped(value: float, sf: int = 0) -> int:
    scaled = int(round(float(value) * (10.0 ** (-int(sf)))))
    return max(0, min(65535, scaled))


def discover_sunspec_models(
    client: Any,
    *,
    base_addrs: Sequence[int] = (40000, 0, 50000),
    unit_id: int = 1,
    max_models: int = 32,
) -> Dict[int, int]:
    """扫描 'SunS' 魔数并沿链表返回 {model_id: model_base_addr}。"""
    comm_errs = _protocol_comm_exceptions()
    for start in base_addrs:
        try:
            resp = call_modbus(client.read_holding_registers, int(start), count=2, unit_id=unit_id)
        except comm_errs:
            continue
        if resp.isError() or len(resp.registers) < 2:
            continue
        if (int(resp.registers[0]) & 0xFFFF, int(resp.registers[1]) & 0xFFFF) != SUNS_MAGIC:
            continue
        models: Dict[int, int] = {}
        addr = int(start) + 2
        for _ in range(max_models):
            hdr = call_modbus(client.read_holding_registers, addr, count=2, unit_id=unit_id)
            if hdr.isError() or len(hdr.registers) < 2:
                break
            mid = int(hdr.registers[0]) & 0xFFFF
            mlen = int(hdr.registers[1]) & 0xFFFF
            if mid == SUNS_END_MODEL_ID:
                return models
            models[mid] = addr
            addr += 2 + mlen
        return models
    raise RuntimeError("未在候选基址检测到 SunSpec 'SunS' 魔数")


@dataclass(frozen=True)
class SunSpecTickResult:
    requested_kw: float
    written: bool
    verify_status: str  # "idle" | "ok" | "mismatch" | "alarm_manual" | "released"
    verify_error_kw: float
    consecutive_failures: int
    degraded_to_manual: bool
    pending_verify_kw: Optional[float]
    alarms: List[str]


class SunSpecModbusAdapter:
    """SunSpec 124/123 适配器（官方 JSON 动态加载 + 动态基址 + 非阻塞回读状态机）。"""

    def __init__(
        self,
        client: Any,
        *,
        unit_id: int = 1,
        write_enabled: bool = False,
        base_addrs: Sequence[int] = (40000, 0, 50000),
        model_124_def: Optional[SunSpecModelDef] = None,
        model_123_def: Optional[SunSpecModelDef] = None,
        max_consecutive_failures: int = 3,
        verify_abs_tol_kw: float = 1.0,
        verify_rel_tol: float = 0.02,
        revert_timeout_s: int = 60,
        comm_recorder: Optional[Callable[[bool, float], None]] = None,
    ) -> None:
        self._client = client
        self.unit_id = int(unit_id)
        self.write_enabled = bool(write_enabled)
        self.base_addrs = tuple(base_addrs)
        self.m124 = model_124_def or load_sunspec_model_json(DEFAULT_MODEL_124_PATH)
        self.m123 = model_123_def or load_sunspec_model_json(DEFAULT_MODEL_123_PATH)
        self.max_consecutive_failures = max(1, int(max_consecutive_failures))
        self.verify_abs_tol_kw = float(verify_abs_tol_kw)
        self.verify_rel_tol = float(verify_rel_tol)
        self.revert_timeout_s = int(revert_timeout_s)
        self._comm_recorder = comm_recorder

        self._models: Dict[int, int] = {}
        self.last_good_hb: float = time.monotonic()
        self.pending_verify_kw: Optional[float] = None
        self.pending_verify_mode: Optional[int] = None
        self.consecutive_verify_failures: int = 0
        self.degraded_to_manual: bool = False
        self.last_verify_error_kw: float = 0.0
        self.last_verify_status: str = "idle"
        self.alarms: List[str] = []
        self._last_state: Optional[Dict[str, float]] = None
        self._last_rte_sf: Optional[int] = None

    def heartbeat(self) -> float:
        return max(0.0, time.monotonic() - self.last_good_hb)

    def ensure_discovered(self) -> Dict[int, int]:
        if not self._models:
            self._models = discover_sunspec_models(
                self._client, base_addrs=self.base_addrs, unit_id=self.unit_id
            )
            if 124 not in self._models:
                raise RuntimeError("设备 SunSpec 链中未发现 Model 124（Basic Storage）")
        return self._models

    def _record_comm(self, ok: bool, latency_ms: float) -> None:
        if self._comm_recorder is not None:
            try:
                self._comm_recorder(ok, latency_ms)
            except Exception as exc:
                _log.warning("通信统计写入失败（不阻断控制）: %s", exc)

    def _rd1(self, addr: int) -> int:
        t0 = time.perf_counter()
        try:
            resp = call_modbus(self._client.read_holding_registers, int(addr), count=1, unit_id=self.unit_id)
            ok = not resp.isError()
            self._record_comm(ok, (time.perf_counter() - t0) * 1000.0)
            if not ok:
                raise RuntimeError(f"SunSpec 读寄存器失败 @ {addr}")
            return int(resp.registers[0]) & 0xFFFF
        except _protocol_comm_exceptions():
            self._record_comm(False, (time.perf_counter() - t0) * 1000.0)
            raise

    def _wr1(self, addr: int, raw: int) -> None:
        t0 = time.perf_counter()
        try:
            resp = call_modbus(
                self._client.write_register, int(addr), int(raw) & 0xFFFF, unit_id=self.unit_id
            )
            ok = not resp.isError()
            self._record_comm(ok, (time.perf_counter() - t0) * 1000.0)
            if not ok:
                raise RuntimeError(f"SunSpec 写寄存器失败 @ {addr}")
        except _protocol_comm_exceptions():
            self._record_comm(False, (time.perf_counter() - t0) * 1000.0)
            raise

    def _rd_block(self, start_addr: int, count: int) -> List[int]:
        t0 = time.perf_counter()
        try:
            resp = call_modbus(
                self._client.read_holding_registers, int(start_addr), count=int(count), unit_id=self.unit_id
            )
            ok = not resp.isError() and len(resp.registers) >= int(count)
            self._record_comm(ok, (time.perf_counter() - t0) * 1000.0)
            if not ok:
                raise RuntimeError(f"SunSpec 块读寄存器失败 @ {start_addr} count={count}")
            return [int(v) & 0xFFFF for v in resp.registers[: int(count)]]
        except _protocol_comm_exceptions():
            self._record_comm(False, (time.perf_counter() - t0) * 1000.0)
            raise

    def _wr_block(self, start_addr: int, values: Sequence[int]) -> None:
        raws = [int(v) & 0xFFFF for v in values]
        wr_multi = getattr(self._client, "write_registers", None)
        if not callable(wr_multi):
            for i, val in enumerate(raws):
                self._wr1(int(start_addr) + i, val)
            return
        t0 = time.perf_counter()
        try:
            resp = call_modbus(wr_multi, int(start_addr), raws, unit_id=self.unit_id)
            ok = not resp.isError()
            self._record_comm(ok, (time.perf_counter() - t0) * 1000.0)
            if not ok:
                raise RuntimeError(f"SunSpec FC16 块写寄存器失败 @ {start_addr} count={len(raws)}")
        except _protocol_comm_exceptions():
            self._record_comm(False, (time.perf_counter() - t0) * 1000.0)
            raise

    def _m124_addr(self, point_name: str) -> int:
        base = self.ensure_discovered()[124]
        return base + self.m124.points[point_name].offset

    def _m123_addr(self, point_name: str) -> int:
        base = self.ensure_discovered()[123]
        return base + self.m123.points[point_name].offset

    def read_storage_state(self) -> Dict[str, float]:
        """单次 FC3 连续块读 Model 124 并解码核心状态；全部成功后刷新心跳。"""
        base = self.ensure_discovered()[124]
        block = self._rd_block(base + 2, self.m124.length)

        def _val(name: str) -> int:
            return block[self.m124.points[name].offset - 2]

        w_max_sf = decode_sunssf(_val("WChaMax_SF"))
        soc_sf = decode_sunssf(_val("ChaState_SF"))
        rte_sf = decode_sunssf(_val("InOutWRte_SF"))

        w_max_w = decode_point(_val("WChaMax"), "uint16") * (10.0 ** w_max_sf)
        soc_pct = decode_point(_val("ChaState"), "uint16") * (10.0 ** soc_sf)
        ctl_mod = decode_point(_val("StorCtl_Mod"), "bitfield16")
        out_pct = decode_point(_val("OutWRte"), "int16") * (10.0 ** rte_sf)
        in_pct = decode_point(_val("InWRte"), "int16") * (10.0 ** rte_sf)
        rvrt_s = decode_point(_val("InOutWRte_RvrtTms"), "uint16")

        state = {
            "w_cha_max_kw": w_max_w / 1000.0,
            "soc": soc_pct / 100.0,
            "stor_ctl_mod": float(ctl_mod),
            "out_wrte_pct": out_pct,
            "in_wrte_pct": in_pct,
            "rvrt_tms_s": float(rvrt_s),
        }
        self._last_state = state
        self._last_rte_sf = rte_sf
        self.last_good_hb = time.monotonic()
        return state

    def release_control(self) -> None:
        """立即释放控制权：StorCtl_Mod = 0（若存在 Model 123 则同时写 WMaxLim_Ena = 0）。"""
        self._wr1(self._m124_addr("StorCtl_Mod"), 0)
        if 123 in self.ensure_discovered():
            self._wr1(self._m123_addr("WMaxLim_Ena"), 0)
        self.pending_verify_kw = None
        self.pending_verify_mode = None
        self.last_verify_status = "released"

    def poll_readback_verify(self) -> Tuple[str, float]:
        """非阻塞核验上一拍写入值（不 sleep）；连续 3 拍失败降级为 manual 并释放控制权。"""
        if self.pending_verify_kw is None:
            return self.last_verify_status, self.last_verify_error_kw

        expected_kw = float(self.pending_verify_kw)
        expected_mod = self.pending_verify_mode
        state = self.read_storage_state()
        w_max_kw = max(state["w_cha_max_kw"], 1e-6)
        actual_mod = int(state["stor_ctl_mod"])
        if actual_mod == 0:
            actual_kw = 0.0
        elif expected_kw >= 0.0:
            actual_kw = (state["out_wrte_pct"] / 100.0) * w_max_kw
        else:
            actual_kw = -(state["in_wrte_pct"] / 100.0) * w_max_kw

        err_kw = abs(actual_kw - expected_kw)
        tol = max(self.verify_abs_tol_kw, self.verify_rel_tol * abs(expected_kw))
        mod_mismatch = expected_mod is not None and actual_mod != expected_mod
        self.last_verify_error_kw = round(err_kw, 3)

        if err_kw <= tol and not mod_mismatch:
            self.consecutive_verify_failures = 0
            self.last_verify_status = "ok"
            self.pending_verify_kw = None
            self.pending_verify_mode = None
            return "ok", self.last_verify_error_kw

        self.consecutive_verify_failures += 1
        msg = (
            f"SunSpec 回读偏差超标({self.consecutive_verify_failures}/{self.max_consecutive_failures}): "
            f"expected={expected_kw:.2f}kW actual={actual_kw:.2f}kW err={err_kw:.2f}kW mod={actual_mod}"
        )
        self.alarms.append(msg)
        _log.warning(msg)
        self.pending_verify_kw = None
        self.pending_verify_mode = None

        if self.consecutive_verify_failures >= self.max_consecutive_failures:
            self.degraded_to_manual = True
            self.alarms.append("连续回读校验失败达到阈值，自动释放控制权并降级为 manual")
            try:
                self.release_control()
            except Exception as exc:
                _log.warning("降级释放控制权失败: %s", exc)
            self.last_verify_status = "alarm_manual"
            return "alarm_manual", self.last_verify_error_kw

        self.last_verify_status = "mismatch"
        return "mismatch", self.last_verify_error_kw

    def apply_setpoint_nonblocking(
        self,
        target_kw: float,
        *,
        dry_run: bool = False,
        ramp_s: int = 1,
        revert_timeout_s: Optional[int] = None,
    ) -> SunSpecTickResult:
        """执行非阻塞一拍：先核验上一拍写入，再按安全顺序下发本拍目标（正=放电，负=充电）。"""
        new_alarms_start = len(self.alarms)
        had_pending = self.pending_verify_kw is not None
        verify_status, verify_err = self.poll_readback_verify()
        if self.degraded_to_manual or dry_run or not self.write_enabled:
            return SunSpecTickResult(
                requested_kw=float(target_kw),
                written=False,
                verify_status=verify_status,
                verify_error_kw=verify_err,
                consecutive_failures=self.consecutive_verify_failures,
                degraded_to_manual=self.degraded_to_manual,
                pending_verify_kw=self.pending_verify_kw,
                alarms=self.alarms[new_alarms_start:],
            )

        # 若本拍 poll_readback_verify() 已完成一次 FC3 块读则直接复用状态与 SF，避免重复往返
        if had_pending and self._last_state is not None and self._last_rte_sf is not None:
            state = self._last_state
            rte_sf = self._last_rte_sf
        else:
            state = self.read_storage_state()
            rte_sf = int(self._last_rte_sf) if self._last_rte_sf is not None else 0
        w_max_kw = max(state["w_cha_max_kw"], 1e-6)
        rvrt = self.revert_timeout_s if revert_timeout_s is None else int(revert_timeout_s)

        if abs(float(target_kw)) < 1e-6:
            self.release_control()
            return SunSpecTickResult(
                requested_kw=0.0,
                written=True,
                verify_status="released",
                verify_error_kw=verify_err,
                consecutive_failures=self.consecutive_verify_failures,
                degraded_to_manual=self.degraded_to_manual,
                pending_verify_kw=None,
                alarms=self.alarms[new_alarms_start:],
            )

        if float(target_kw) > 0.0:
            out_pct = min(100.0, (float(target_kw) / w_max_kw) * 100.0)
            in_pct = 0.0
            ctl_mod = 2
            eff_kw = (out_pct / 100.0) * w_max_kw
        else:
            in_pct = min(100.0, (abs(float(target_kw)) / w_max_kw) * 100.0)
            out_pct = 0.0
            ctl_mod = 1
            eff_kw = -(in_pct / 100.0) * w_max_kw

        # 强制写序：FC16 一次写完连续设定点（OutWRte..InOutWRte_RmpTms），最后单独写 StorCtl_Mod 使能位
        out_off = self.m124.points["OutWRte"].offset
        in_off = self.m124.points["InWRte"].offset
        win_off = self.m124.points["InOutWRte_WinTms"].offset
        rvrt_off = self.m124.points["InOutWRte_RvrtTms"].offset
        rmp_off = self.m124.points["InOutWRte_RmpTms"].offset
        vals = [
            encode_int16_clamped(out_pct, rte_sf),
            encode_int16_clamped(in_pct, rte_sf),
            0,
            encode_uint16_clamped(rvrt),
            encode_uint16_clamped(ramp_s),
        ]
        if [out_off, in_off, win_off, rvrt_off, rmp_off] == list(range(out_off, out_off + 5)):
            self._wr_block(self.ensure_discovered()[124] + out_off, vals)
        else:
            self._wr1(self._m124_addr("OutWRte"), vals[0])
            self._wr1(self._m124_addr("InWRte"), vals[1])
            self._wr1(self._m124_addr("InOutWRte_WinTms"), vals[2])
            self._wr1(self._m124_addr("InOutWRte_RvrtTms"), vals[3])
            self._wr1(self._m124_addr("InOutWRte_RmpTms"), vals[4])
        self._wr1(self._m124_addr("StorCtl_Mod"), ctl_mod)

        self.pending_verify_kw = round(eff_kw, 4)
        self.pending_verify_mode = ctl_mod
        return SunSpecTickResult(
            requested_kw=float(target_kw),
            written=True,
            verify_status=verify_status,
            verify_error_kw=verify_err,
            consecutive_failures=self.consecutive_verify_failures,
            degraded_to_manual=self.degraded_to_manual,
            pending_verify_kw=self.pending_verify_kw,
            alarms=self.alarms[new_alarms_start:],
        )

    def write_power_setpoint(
        self,
        site_id: str,
        requested_kw: float,
        *,
        ttl_s: int = 900,
        actor: str = "system",
        dry_run: Optional[bool] = None,
    ) -> EMSCommandResult:
        """兼容 EMSAdapter 接口，使 EdgeControlLoop 可无缝直接驱动 SunSpecModbusAdapter。"""
        is_dry = (not self.write_enabled) if dry_run is None else bool(dry_run or not self.write_enabled)
        if isinstance(ttl_s, bool) or int(ttl_s) <= 0:
            return EMSCommandResult(
                cmd_id=uuid.uuid4().hex[:12],
                site_id=site_id,
                requested_kw=float(requested_kw),
                applied_kw=0.0,
                written=False,
                interlock_reasons=[f"非法指令 TTL（ttl_s={ttl_s} <= 0），拒绝写入 (actor={actor})"],
                dry_run=is_dry,
            )
        rvrt_s = min(int(ttl_s), self.revert_timeout_s)
        tick = self.apply_setpoint_nonblocking(requested_kw, dry_run=is_dry, revert_timeout_s=rvrt_s)
        reasons = list(tick.alarms)
        if self.degraded_to_manual:
            reasons.append("适配器已因连续回读失败降级为 manual，拒绝写入")
        elif is_dry:
            reasons.append("write_enabled=false 或 dry_run=true，拒绝下发 SunSpec 写寄存器")
        _log.info(
            "sunspec site=%s actor=%s ttl_s=%d req=%.2f written=%s status=%s",
            site_id,
            actor,
            int(ttl_s),
            float(requested_kw),
            tick.written,
            tick.verify_status,
        )
        return EMSCommandResult(
            cmd_id=uuid.uuid4().hex[:12],
            site_id=site_id,
            requested_kw=float(requested_kw),
            applied_kw=float(requested_kw) if tick.written else 0.0,
            written=bool(tick.written),
            interlock_reasons=reasons,
            dry_run=is_dry,
        )

    def reset_manual_degradation(self) -> None:
        self.degraded_to_manual = False
        self.consecutive_verify_failures = 0
        self.pending_verify_kw = None
        self.pending_verify_mode = None
        self.last_verify_status = "idle"
