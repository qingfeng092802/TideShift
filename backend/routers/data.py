"""路由模块：data（通过 build_router(srv) 延迟绑定服务上下文，保持零循环依赖）。"""
import gc
import io
import json
import os
import tempfile
import threading
from typing import Any

import numpy as np
import pandas as pd
from fastapi import APIRouter, Depends, File, HTTPException, Request, UploadFile
from fastapi.responses import JSONResponse, Response

from src.utils.logger import get_logger

_log = get_logger("server")


# ---------------- 上传 ----------------
_UPLOAD_LIMIT_BYTES = 50 * 1024 * 1024  # 50MB



def build_router(srv: Any) -> APIRouter:
    router = APIRouter()

    @router.post("/api/upload", dependencies=[Depends(srv.require_permission("upload_data"))])
    async def upload(request: Request, file: UploadFile = File(...)):
        try:
            # 输入校验：50MB 上限 / 最少 96 点 / 时间连续 / 数值范围
            # 此前先 await file.read() 全量读入内存再判 50MB——Starlette 超 1MB
            # 先落盘 temp，任意大 body 可同时打爆内存与磁盘。现在：
            #   1) Content-Length 预判直接拒绝；2) 分块流式读取，累计超限即断。
            _cl = request.headers.get("content-length")
            if _cl and _cl.isdigit() and int(_cl) > _UPLOAD_LIMIT_BYTES:
                return JSONResponse({"ok": False, "msg": "文件超过 50MB 上限"}, status_code=400)
            # 分块写入临时文件 + pd.read_csv(path) 流式解析——
            # 此前 b"".join(chunks) 把 50MB 全量拼进内存（峰值 ~100MB），低配设备并发上传可 OOM。
            # 现在内存峰值只有单块 1MB 缓冲区，与文件大小无关；退出时无条件清理临时文件。
            _tmp_path = None
            _total = 0
            try:
                with tempfile.NamedTemporaryFile(prefix="up_", suffix=".csv", delete=False) as _tf:
                    _tmp_path = _tf.name
                    while True:
                        _chunk = await file.read(1024 * 1024)  # 1MB 分块
                        if not _chunk:
                            break
                        _total = _total + len(_chunk)
                        if _total > _UPLOAD_LIMIT_BYTES:
                            return JSONResponse({"ok": False, "msg": "文件超过 50MB 上限"}, status_code=400)
                        _tf.write(_chunk)
                raw = pd.read_csv(_tmp_path)
            finally:
                if _tmp_path:
                    try:
                        os.unlink(_tmp_path)
                    except OSError:
                        pass
            # TS-09：在 adapt_uploaded_data 静默排序/去重之前，强制校验原始 CSV 时间戳严格单调递增
            _raw_col_lookup = {str(c).strip().lower(): c for c in raw.columns}
            _ts_aliases = ("timestamp", "time", "datetime", "date_time", "时间", "日期", "时刻")
            _raw_ts_col = next((_raw_col_lookup[a] for a in _ts_aliases if a in _raw_col_lookup), None)
            if _raw_ts_col is not None and len(raw) > 0:
                _is_utc_fmt = ("consumption" in raw.columns and "load_kw" not in raw.columns)
                _raw_ts = pd.to_datetime(raw[_raw_ts_col], utc=_is_utc_fmt, errors="coerce")
                _na_pos = np.where(_raw_ts.isna().to_numpy())[0]
                if len(_na_pos) > 0:
                    _line_no = int(_na_pos[0]) + 2
                    _err_msg = f"第 {_line_no} 行时间戳无法解析，请检查时间格式后重新上传"
                    return JSONResponse({"ok": False, "msg": _err_msg, "detail": _err_msg}, status_code=400)
                if len(_raw_ts) > 1:
                    _ts_ns = _raw_ts.astype("int64").to_numpy()
                    _bad_order = np.where(_ts_ns[1:] <= _ts_ns[:-1])[0]
                    if len(_bad_order) > 0:
                        _line_no = int(_bad_order[0]) + 3  # 表头为第 1 行，数据首行为第 2 行，索引 i+1 对应第 i+3 行
                        _err_msg = f"第 {_line_no} 行时间戳早于或等于前一行，请按时间升序排列后重新上传"
                        return JSONResponse({"ok": False, "msg": _err_msg, "detail": _err_msg}, status_code=400)
            udf = srv.adapt_uploaded_data(raw)
            req_cols = ["timestamp", "load_kw", "price_yuan_per_kwh", "ambient_temp_c"]
            if not all(c in udf.columns for c in req_cols):
                return JSONResponse({"ok": False, "msg": "缺少必要列: " + ", ".join(req_cols)}, status_code=400)
            udf["timestamp"] = pd.to_datetime(udf["timestamp"], errors="coerce")
            _bad_ts = int(udf["timestamp"].isna().sum())
            if _bad_ts:
                return JSONResponse({"ok": False, "msg": f"存在 {_bad_ts} 条无法解析的时间戳"}, status_code=400)
            if not udf["timestamp"].is_monotonic_increasing:
                _err_msg = "时间戳未按升序排列，请按时间升序排列后重新上传"
                return JSONResponse({"ok": False, "msg": _err_msg, "detail": _err_msg}, status_code=400)
            if udf["timestamp"].duplicated().any():
                _err_msg = "存在重复时间戳，请先去重并按时间升序排列后重新上传"
                return JSONResponse({"ok": False, "msg": _err_msg, "detail": _err_msg}, status_code=400)
            if len(udf) < 96:
                return JSONResponse(
                    {"ok": False, "msg": f"数据仅 {len(udf)} 条，至少需要 96 条（一天 15min 粒度）"},
                    status_code=400)
            for _col, _lo, _hi, _name in [("load_kw", 0, 5e5, "负荷"),
                                          ("price_yuan_per_kwh", 0, 20, "电价"),
                                          ("ambient_temp_c", -60, 90, "温度")]:
                _s = pd.to_numeric(udf[_col], errors="coerce")
                if _s.isna().any() or not np.isfinite(_s.fillna(0)).all():
                    return JSONResponse({"ok": False, "msg": f"{_name}列存在非数值数据"}, status_code=400)
                if (_s < _lo).any() or (_s > _hi).any():
                    return JSONResponse(
                        {"ok": False, "msg": f"{_name}列超出合理范围 [{_lo:g}, {_hi:g}]"},
                        status_code=400,
                    )
            btype = str(raw.get("in.comstock_building_type", pd.Series(["标准格式"])).iloc[0])
            with srv._sess().lock:
                srv._sess().custom_data = udf
                srv._sess()._custom_fp = srv._data_fingerprint(udf)
                srv._sess()._weekday_profile_cache = None
                srv._sess().clear_solve_state()
                srv._sess().selected_date = srv._sess().default_date()
            dates = srv._sess().available_dates()
            skipped = srv._sess().incomplete_dates()
            skip_note = f"（已跳过非完整日: {', '.join(skipped)}）" if skipped else ""
            msg = f"已加载 {len(udf)} 条数据 · {btype} · {len(dates)}个完整日{skip_note} · 请点击运行调度"
            return {"ok": True, "msg": msg,
                    "rows": int(len(udf)), "days": len(dates), "dates": dates,
                    "incomplete_dates": skipped,
                    "default_date": srv._sess().selected_date}
        except HTTPException:
            raise
        except Exception as e:
            _log.warning("上传数据解析失败: %s", e, exc_info=True)
            return JSONResponse(
                {"ok": False, "msg": srv.errors_mod.public_error_message(e, "数据解析失败，请检查 CSV 格式与字段")},
                status_code=400,
            )


    @router.delete("/api/upload", dependencies=[Depends(srv.require_permission("upload_data"))])
    def clear_upload():
        with srv._sess().lock:
            srv._sess().custom_data = None
            srv._sess()._custom_fp = None
            srv._sess()._weekday_profile_cache = None
            srv._sess().clear_solve_state()
            srv._sess().selected_date = srv._sess().default_date()
        # 显式触发垃圾回收——pandas 大 DataFrame 引用计数归零后可能不立即归还 OS，
        # 长期运行的"上传-清除"循环会内存碎片化/缓慢增长
        gc.collect()
        return {"ok": True}


    # ---------------- 导出 ----------------
    @router.get("/api/export/schedule", dependencies=[Depends(srv.require_permission("export_report"))])
    def export_schedule():
        if not srv.ensure_solved():
            raise HTTPException(409, "not solved")
        s = srv._sess()
        with s.lock:
            viz = s.viz
            sel_date = s.selected_date
        res = pd.DataFrame({
            "时间": [str(t) for t in viz["time_index"]][:96],
            "充电功率(kW)": viz["charge_power"][:96],
            "放电功率(kW)": viz["discharge_power"][:96],
            "SOC(%)": [round(sc * 100, 2) for sc in viz["soc"][:96]],
            "电池温度(℃)": viz["battery_temp"][:96],
            "电价(元/kWh)": viz["price"][:96],
            "预测负荷(kW)": viz["load_forecast"][:96],
        })
        buf = io.StringIO()
        res.to_csv(buf, index=False, encoding="utf-8-sig")
        return Response(buf.getvalue(), media_type="text/csv",
                        headers={"Content-Disposition": f"attachment; filename=schedule_{sel_date}.csv"})


    @router.get("/api/export/plan", dependencies=[Depends(srv.require_permission("export_report"))])
    def export_plan():
        if not srv.ensure_solved():
            raise HTTPException(409, "not solved")
        s = srv._sess()
        with s.lock:
            viz = s.viz
        buf = io.StringIO()
        buf.write("时间,充电功率(kW),放电功率(kW),SOC(%),电池温度(℃),电价(元/kWh)\n")
        for i in range(96):
            t = str(viz["time_index"][i]) if i < len(viz["time_index"]) else f"{i//4:02d}:{(i%4)*15:02d}"
            ch = viz["charge_power"][i] if i < len(viz["charge_power"]) else 0
            dis = viz["discharge_power"][i] if i < len(viz["discharge_power"]) else 0
            soc = viz["soc"][i] * 100 if i < len(viz["soc"]) else 0
            temp = viz["battery_temp"][i] if i < len(viz["battery_temp"]) else 25
            price = viz["price"][i] if i < len(viz["price"]) else 0
            buf.write(f"{t},{ch:.1f},{dis:.1f},{soc:.1f},{temp:.1f},{price:.2f}\n")
        return Response(buf.getvalue(), media_type="text/csv",
                        headers={"Content-Disposition": "attachment; filename=energy_storage_schedule_plan.csv"})


    @router.post("/api/params", dependencies=[Depends(srv.require_permission("update_params"))])
    def set_params(req: srv.ParamsReq):
        s = srv._sess()
        updates = req.model_dump(exclude_none=True)
        clear_cache = updates.pop("clear_cache", False)
        with s.lock:
            merged_min = updates.get("soc_min", s.params["soc_min"])
            merged_max = updates.get("soc_max", s.params["soc_max"])
            if merged_min >= merged_max:
                raise HTTPException(422, f"最低SOC({merged_min})必须小于最高SOC({merged_max})")
            changed = False
            for k, v in updates.items():
                if k in s.params and s.params[k] != v:
                    s.params[k] = v
                    changed = True
            if clear_cache or changed:
                s.clear_solve_state()
        return {"ok": True, "params": s.params}


    @router.post("/api/settings/save", dependencies=[Depends(srv.require_permission("update_params"))])
    def settings_save():
        path = srv._user_config_path()
        os.makedirs(os.path.dirname(path), exist_ok=True)
        cfg = {k: srv._sess().params.get(k) for k in srv._USER_CONFIG_KEYS}
        tmp = f"{path}.{os.getpid()}.{threading.get_ident()}.tmp"
        try:
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(cfg, f, ensure_ascii=False, indent=2)
            os.replace(tmp, path)
        finally:
            if os.path.exists(tmp):
                try:
                    os.remove(tmp)
                except OSError:
                    pass
        return {"ok": True, "msg": f"配置已保存至 config{os.sep}user_config.json（{len(cfg)}项），重启后自动恢复"}


    @router.post("/api/settings/reset", dependencies=[Depends(srv.require_permission("update_params"))])
    def settings_reset():
        if os.path.exists(srv._user_config_path()):
            os.remove(srv._user_config_path())
        defaults = srv._default_params()
        with srv._sess().lock:
            srv._sess().params.update(defaults)
            srv._sess().clear_solve_state()
        return {"ok": True, "params": srv._sess().params}



    return router
