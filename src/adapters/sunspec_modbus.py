# -*- coding: utf-8 -*-
"""SunSpec Model 124 / 123 动态寻址驱动与非阻塞写后回读状态机。

设计纪律：
- 严禁硬编码厂商固定绝对地址：从 'SunS' 魔数沿 [model_id, length] 链表动态扫描 model_base_addr；
- 内置符合官方 model_124.json / model_123.json 结构的相对字段定义，并支持 load_sunspec_model_json() 覆盖；
- SF 比例因子严校验 0x8000（-32768）未实现哨兵值，int16 编码执行饱和裁剪；
- 写入顺序固定：先写功率/斜坡/超时时间，最后写控制使能位（StorCtl_Mod / WMaxLim_Ena）；释放写 0；
- 回读校验采用非阻塞“本拍写、下拍回读”状态机，连续 3 拍失败自动告警并降级 manual。
"""
from __future__ import annotations

import json
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from src.utils.logger import get_logger

_log = get_logger("sunspec_modbus")

SUNS_MAGIC = (0x5375, 0x6E53)  # "SunS" big-endian
SUNS_END_MODEL_ID = 0xFFFF
SF_UNIMPLEMENTED = 0x8000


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


# 参照官方 model_124.json 字段顺序（相对偏移由 _build_model_def 自动生成）
SUNSPEC_MODEL_124_DEF: SunSpecModelDef = _build_model_def(
    124,
    [
        ("WChaMax", "uint16", "WChaMax_SF"),
        ("WChaGra", "uint16", "WChaGra_SF"),
        ("WDisChaGra", "uint16", "WDisChaGra_SF"),
        ("StorCtl_Mod", "bitfield16", None),
        ("VAChaMax", "uint16", "VAChaMax_SF"),
        ("MinRsvPct", "uint16", "MinRsvPct_SF"),
        ("ChaState", "uint16", "ChaState_SF"),
        ("StorAval", "uint16", "StorAval_SF"),
        ("InBatV", "uint16", "InBatV_SF"),
        ("ChaSt", "enum16", None),
        ("OutWRte", "int16", "InOutWRte_SF"),
        ("InWRte", "int16", "InOutWRte_SF"),
        ("InOutWRte_WinTms", "uint16", None),
        ("InOutWRte_RvrtTms", "uint16", None),
        ("InOutWRte_RmpTms", "uint16", None),
        ("ChaGriSet", "enum16", None),
        ("WChaMax_SF", "sunssf", None),
        ("WChaGra_SF", "sunssf", None),
        ("WDisChaGra_SF", "sunssf", None),
        ("VAChaMax_SF", "sunssf", None),
        ("MinRsvPct_SF", "sunssf", None),
        ("ChaState_SF", "sunssf", None),
        ("StorAval_SF", "sunssf", None),
        ("InBatV_SF", "sunssf", None),
        ("InOutWRte_SF", "sunssf", None),
    ],
)

# 参照官方 model_123.json 字段顺序（16 位寄存器核心子集）
SUNSPEC_MODEL_123_DEF: SunSpecModelDef = _build_model_def(
    123,
    [
        ("Conn_WinTms", "uint16", None),
        ("Conn_RvrtTms", "uint16", None),
        ("Conn", "enum16", None),
        ("WMaxLimPct", "uint16", "WMaxLimPct_SF"),
        ("WMaxLimPct_WinTms", "uint16", None),
        ("WMaxLimPct_RvrtTms", "uint16", None),
        ("WMaxLimPct_RmpTms", "uint16", None),
        ("WMaxLim_Ena", "enum16", None),
        ("OutPFSet", "int16", "OutPFSet_SF"),
        ("OutPFSet_WinTms", "uint16", None),
        ("OutPFSet_RvrtTms", "uint16", None),
        ("OutPFSet_RmpTms", "uint16", None),
        ("OutPFSet_Ena", "enum16", None),
        ("VArWMaxPct", "int16", "VArPct_SF"),
        ("WMaxLimPct_SF", "sunssf", None),
        ("OutPFSet_SF", "sunssf", None),
        ("VArPct_SF", "sunssf", None),
    ],
)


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
    for start in base_addrs:
        try:
            resp = client.read_holding_registers(int(start), count=2, slave=unit_id)
        except Exception:
            continue
        if resp.isError() or len(resp.registers) < 2:
            continue
        if (int(resp.registers[0]) & 0xFFFF, int(resp.registers[1]) & 0xFFFF) != SUNS_MAGIC:
            continue
        models: Dict[int, int] = {}
        addr = int(start) + 2
        for _ in range(max_models):
            hdr = client.read_holding_registers(addr, count=2, slave=unit_id)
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
    """SunSpec 124/123 适配器（动态基址 + 非阻塞本拍写下拍回读状态机）。"""

    def __init__(
        self,
        client: Any,
        *,
        unit_id: int = 1,
        write_enabled: bool = False,
        base_addrs: Sequence[int] = (40000, 0, 50000),
        model_124_def: SunSpecModelDef = SUNSPEC_MODEL_124_DEF,
        model_123_def: SunSpecModelDef = SUNSPEC_MODEL_123_DEF,
        max_consecutive_failures: int = 3,
        verify_abs_tol_kw: float = 1.0,
        verify_rel_tol: float = 0.02,
        revert_timeout_s: int = 60,
    ) -> None:
        self._client = client
        self.unit_id = int(unit_id)
        self.write_enabled = bool(write_enabled)
        self.base_addrs = tuple(base_addrs)
        self.m124 = model_124_def
        self.m123 = model_123_def
        self.max_consecutive_failures = max(1, int(max_consecutive_failures))
        self.verify_abs_tol_kw = float(verify_abs_tol_kw)
        self.verify_rel_tol = float(verify_rel_tol)
        self.revert_timeout_s = int(revert_timeout_s)

        self._models: Dict[int, int] = {}
        self.last_good_hb: float = time.monotonic()
        self.pending_verify_kw: Optional[float] = None
        self.pending_verify_mode: Optional[int] = None
        self.consecutive_verify_failures: int = 0
        self.degraded_to_manual: bool = False
        self.last_verify_error_kw: float = 0.0
        self.last_verify_status: str = "idle"
        self.alarms: List[str] = []

    def ensure_discovered(self) -> Dict[int, int]:
        if not self._models:
            self._models = discover_sunspec_models(
                self._client, base_addrs=self.base_addrs, unit_id=self.unit_id
            )
            if 124 not in self._models:
                raise RuntimeError("设备 SunSpec 链中未发现 Model 124（Basic Storage）")
        return self._models

    def _rd1(self, addr: int) -> int:
        resp = self._client.read_holding_registers(int(addr), count=1, slave=self.unit_id)
        if resp.isError():
            raise RuntimeError(f"SunSpec 读寄存器失败 @ {addr}")
        return int(resp.registers[0]) & 0xFFFF

    def _wr1(self, addr: int, raw: int) -> None:
        resp = self._client.write_register(int(addr), int(raw) & 0xFFFF, slave=self.unit_id)
        if resp.isError():
            raise RuntimeError(f"SunSpec 写寄存器失败 @ {addr}")

    def _m124_addr(self, point_name: str) -> int:
        base = self.ensure_discovered()[124]
        return base + self.m124.points[point_name].offset

    def _m123_addr(self, point_name: str) -> int:
        base = self.ensure_discovered()[123]
        return base + self.m123.points[point_name].offset

    def read_storage_state(self) -> Dict[str, float]:
        """读取 Model 124 核心状态并在全部读取解码成功后刷新心跳。"""
        w_max_sf = decode_sunssf(self._rd1(self._m124_addr("WChaMax_SF")))
        soc_sf = decode_sunssf(self._rd1(self._m124_addr("ChaState_SF")))
        rte_sf = decode_sunssf(self._rd1(self._m124_addr("InOutWRte_SF")))

        w_max_w = decode_point(self._rd1(self._m124_addr("WChaMax")), "uint16") * (10.0 ** w_max_sf)
        soc_pct = decode_point(self._rd1(self._m124_addr("ChaState")), "uint16") * (10.0 ** soc_sf)
        ctl_mod = decode_point(self._rd1(self._m124_addr("StorCtl_Mod")), "bitfield16")
        out_pct = decode_point(self._rd1(self._m124_addr("OutWRte")), "int16") * (10.0 ** rte_sf)
        in_pct = decode_point(self._rd1(self._m124_addr("InWRte")), "int16") * (10.0 ** rte_sf)
        rvrt_s = decode_point(self._rd1(self._m124_addr("InOutWRte_RvrtTms")), "uint16")

        self.last_good_hb = time.monotonic()
        return {
            "w_cha_max_kw": w_max_w / 1000.0,
            "soc": soc_pct / 100.0,
            "stor_ctl_mod": float(ctl_mod),
            "out_wrte_pct": out_pct,
            "in_wrte_pct": in_pct,
            "rvrt_tms_s": float(rvrt_s),
        }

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
            self.last_verify_status = "alarm_manual"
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

        state = self.read_storage_state()
        w_max_kw = max(state["w_cha_max_kw"], 1e-6)
        rte_sf = decode_sunssf(self._rd1(self._m124_addr("InOutWRte_SF")))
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
            # 放电：bit1 = 2 使能 OutWRte，InWRte 置 0
            out_pct = min(100.0, (float(target_kw) / w_max_kw) * 100.0)
            in_pct = 0.0
            ctl_mod = 2
            eff_kw = (out_pct / 100.0) * w_max_kw
        else:
            # 充电：bit0 = 1 使能 InWRte，OutWRte 置 0
            in_pct = min(100.0, (abs(float(target_kw)) / w_max_kw) * 100.0)
            out_pct = 0.0
            ctl_mod = 1
            eff_kw = -(in_pct / 100.0) * w_max_kw

        # 强制写序：先写功率/超时/斜坡，最后写 StorCtl_Mod 使能位
        self._wr1(self._m124_addr("OutWRte"), encode_int16_clamped(out_pct, rte_sf))
        self._wr1(self._m124_addr("InWRte"), encode_int16_clamped(in_pct, rte_sf))
        self._wr1(self._m124_addr("InOutWRte_RvrtTms"), encode_uint16_clamped(rvrt))
        self._wr1(self._m124_addr("InOutWRte_RmpTms"), encode_uint16_clamped(ramp_s))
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

    def reset_manual_degradation(self) -> None:
        self.degraded_to_manual = False
        self.consecutive_verify_failures = 0
        self.pending_verify_kw = None
        self.pending_verify_mode = None
        self.last_verify_status = "idle"
