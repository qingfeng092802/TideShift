"""路由模块：dr_chat（通过 build_router(srv) 延迟绑定服务上下文，保持零循环依赖）。"""
import asyncio
import copy
import json
import math
import os
import re
import time
import urllib.parse as _uparse
import urllib.request as _ureq
from datetime import datetime
from typing import Any, Optional

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel, Field

from src.agents.chat_agent import AgentContext, SchedulingTools
from src.agents.demand_response_agent import DRSignal
from src.services import model_config_service
from src.utils import trace
from src.utils.logger import get_logger
from src.utils.text_guard import StreamingHtmlSanitizer, guard_ai_output, sanitize_error_reply
from src.utils.url_guard import SSRFBlockedError, assert_safe_llm_url, normalize_llm_base_url, safe_urlopen

_log = get_logger("server")


# ---------------- DR 手动触发 ----------------
class DRReq(BaseModel):
    start: str
    end: str
    target: float
    subsidy: float
    dr_type: str  # 削峰 / 填谷 / 备用
    force: bool = False  # 与已有DR事件重叠时强制叠加


class ProviderItem(BaseModel):
    id: str = Field(..., min_length=1, max_length=64)
    name: str = Field(default="", max_length=128)
    base_url: str = Field(default="", max_length=512)
    api_key: str = Field(default="", max_length=512)
    api_format: str = Field(default="OpenAI 兼容 (/v1/chat/completions)", max_length=128)
    models: list[str] = Field(default_factory=list, max_length=32)


class ProviderStateSchema(BaseModel):
    providers: list[ProviderItem] = Field(default_factory=list, max_length=20)
    active_id: Optional[str] = Field(default=None, max_length=64)
    llm_params: Optional[dict] = None


class ProviderSaveReq(BaseModel):
    state: ProviderStateSchema


class ProviderTestPayload(BaseModel):
    id: Optional[str] = Field(default=None, max_length=64)
    name: str = Field(default="", max_length=128)
    base_url: str = Field(default="", max_length=512)
    api_key: str = Field(default="", max_length=512)
    api_format: str = Field(default="OpenAI 兼容 (/v1/chat/completions)", max_length=128)
    models: list[str] = Field(default_factory=list, max_length=32)


class ProviderTestReq(BaseModel):
    provider: ProviderTestPayload


# ---------------- 对话 ----------------
class ChatReq(BaseModel):
    # 上限与中间件的 1MB body 上限互补：单条消息 8000 字符远够用，且能挡住
    # "一条超长消息撑爆上下文/账单"的滥用（pydantic 在解析阶段就拒绝）。
    message: str = Field(..., max_length=8000)


def build_router(srv: Any) -> APIRouter:
    router = APIRouter()

    @router.post("/api/dr/trigger", dependencies=[Depends(srv.require_permission("trigger_dr"))])
    def dr_trigger(req: DRReq):
        # 严格解析 HH:MM（拒绝 24:00 / 25:61 / 99:99）
        parsed = []
        for _t in (req.start, req.end):
            if not re.fullmatch(r"\d{2}:\d{2}", _t):
                raise HTTPException(400, "时间格式应为 HH:MM（如 08:00）")
            try:
                dt_obj = datetime.strptime(_t, "%H:%M")
            except ValueError as exc:
                raise HTTPException(400, f"非法时间值：{_t}（有效范围 00:00~23:59）") from exc
            parsed.append(dt_obj.hour * 60 + dt_obj.minute)
        if parsed[0] >= parsed[1]:
            raise HTTPException(400, "开始时间必须早于结束时间")
        if not math.isfinite(req.target) or req.target <= 0 or req.target > 10000:
            raise HTTPException(400, "目标削减功率须在 (0, 10000] kW 之间")
        if not math.isfinite(req.subsidy) or not (0 <= req.subsidy <= 20):
            raise HTTPException(400, "补贴单价应在 [0, 20] 元/kWh 之间")
        if parsed[1] - parsed[0] > 480:
            raise HTTPException(400, "DR 时段长度不能超过 8 小时")
        _DR_TYPE_MAP = {"削峰": "peak_shaving", "填谷": "valley_filling", "备用": "reserve"}
        if req.dr_type not in _DR_TYPE_MAP:
            raise HTTPException(400, f"未知 DR 类型：{req.dr_type}（可选：削峰 / 填谷 / 备用）")

        def _m(t: str) -> int:
            return int(t[:2]) * 60 + int(t[3:5])

        with srv._sess().lock:
            _overlaps = []
            for _sig in srv._active_manual_dr_for_date(srv._sess(), srv._sess().selected_date):
                _d, _s0 = str(_sig.start_time).split(" ", 1)
                _d2, _e0 = str(_sig.end_time).split(" ", 1)
                if _m(_s0) < parsed[1] and parsed[0] < _m(_e0):
                    _overlaps.append(f"{_s0}-{_e0}")
            if _overlaps and not req.force:
                return JSONResponse(
                    {"ok": False, "overlap": True, "overlaps": _overlaps,
                     "msg": f"与已有DR事件时间重叠：{'、'.join(_overlaps)}；确需叠加请再次提交（force）"},
                    status_code=409)
            sig = DRSignal(start_time=f"{srv._sess().selected_date} {req.start}",
                           end_time=f"{srv._sess().selected_date} {req.end}",
                           target_reduction_kw=float(req.target),
                           subsidy_per_kwh=float(req.subsidy),
                           dr_type=_DR_TYPE_MAP[req.dr_type])
            srv._sess().manual_dr_signals.append(sig)
            srv._sess().clear_solve_state()
        return {"ok": True, "msg": f"已触发DR事件：{req.start}-{req.end} · 目标{req.target:.0f}kW",
                "count": len(srv._active_manual_dr_for_date(srv._sess(), srv._sess().selected_date))}


    # ---------------- 供应商管理 ----------------
    @router.get("/api/providers", dependencies=[Depends(srv.require_permission("manage_providers"))])
    def get_providers():
        # API Key 不再回传明文——has_key + api_key_masked 脱敏
        safe = copy.deepcopy(srv._sess().mp_state)
        for _p in safe.get("providers", []):
            _k = _p.get("api_key", "")
            _p["has_key"] = bool(_k)
            _p["api_key_masked"] = srv.auth_mod.mask_key(_k)
            _p.pop("api_key", None)
        safe["presets"] = model_config_service.get_preset_providers()
        return safe


    @router.post("/api/providers/save", dependencies=[Depends(srv.require_permission("manage_providers"))])
    def save_providers(req: ProviderSaveReq):
        state_dict = req.state.model_dump()
        # 保存入口同样执行 SSRF 校验，堵住“先存内网 URL 再调 /api/explain”绕过链
        for p in state_dict.get("providers", []):
            raw_url = (p.get("base_url") or "").strip()
            if raw_url:
                norm = normalize_llm_base_url(raw_url)
                try:
                    assert_safe_llm_url(norm)
                except SSRFBlockedError as e:
                    raise HTTPException(400, f"供应商 {p.get('name') or p.get('id')} Base URL 被拦截：{e}") from e
                p["base_url"] = norm

        s = srv._sess()
        with s.lock:
            old_keys = {p.get("id"): p.get("api_key", "") for p in s.mp_state.get("providers", [])}
            for p in state_dict.get("providers", []):
                if not p.get("api_key") and p.get("id") in old_keys:
                    p["api_key"] = old_keys[p["id"]]
            if state_dict.get("llm_params") is None:
                state_dict["llm_params"] = dict(s.mp_state.get("llm_params") or {
                    "temperature": 0.3, "max_tokens": 2048, "timeout": 60, "stream": False
                })
            s.mp_state = state_dict
            s.save_model_config()
        return {"ok": True}


    @router.post("/api/providers/test", dependencies=[Depends(srv.require_permission("manage_providers"))])
    def test_provider(req: ProviderTestReq):
        """= 原 _test_llm_connection：最小连通性测试。"""
        provider = req.provider
        base = normalize_llm_base_url(provider.base_url or "")
        if not base:
            return {"ok": False, "msg": "Base URL 为空"}
        stored_entry = next(
            (p for p in srv._sess().mp_state.get("providers", []) if provider.id and p.get("id") == provider.id),
            None,
        )
        stored_key = ""
        if not provider.api_key and stored_entry is not None:
            s_base = normalize_llm_base_url(str(stored_entry.get("base_url") or ""))
            u_req = _uparse.urlsplit(base)
            u_st = _uparse.urlsplit(s_base)
            if (
                s_base
                and u_req.scheme.lower() == u_st.scheme.lower()
                and (u_req.hostname or "").lower() == (u_st.hostname or "").lower()
                and (u_req.port or (443 if u_req.scheme.lower() == "https" else 80))
                == (u_st.port or (443 if u_st.scheme.lower() == "https" else 80))
            ):
                stored_key = str(stored_entry.get("api_key", ""))
            else:
                return {"ok": False, "msg": "目标 Base URL 与已存供应商不同源，拒绝复用存储 API Key"}
        try:
            assert_safe_llm_url(base)  # SSRF 防护（公共模块 src/utils/url_guard）
        except SSRFBlockedError as e:
            return {"ok": False, "msg": str(e)}
        key = provider.api_key or stored_key or os.getenv("DEEPSEEK_API_KEY", "")
        if not key:
            return {"ok": False, "msg": "未配置 API Key"}
        model = provider.models[0] if provider.models else "deepseek-chat"
        t0 = time.time()
        try:
            body = json.dumps({"model": model, "max_tokens": 5,
                               "messages": [{"role": "user", "content": "ping"}]}).encode()
            if "Anthropic" in (provider.api_format or ""):
                request = _ureq.Request(base + "/messages", data=body, method="POST",
                                        headers={"content-type": "application/json", "x-api-key": key,
                                                 "anthropic-version": "2023-06-01"})
            else:
                request = _ureq.Request(base + "/chat/completions", data=body, method="POST",
                                        headers={"content-type": "application/json",
                                                 "Authorization": f"Bearer {key}"})
            # safe_urlopen：把连接钉死在 assert_safe_llm_url 已校验的那个 IP 上，
            # 并拒绝跟随重定向——否则 urlopen 会二次解析域名（DNS rebinding）
            # 或 302 到内网地址，把上面那次校验整个绕过去。
            with safe_urlopen(request, timeout=15) as resp:
                resp.read()
            return {"ok": True, "msg": f"连接成功（{time.time()-t0:.1f}s · {model}）"}
        except Exception as e:
            _log.warning("供应商连通性测试失败: %s", e)
            if srv.errors_mod.debug_enabled():
                detail = getattr(e, "read", lambda: b"")()
                try:
                    detail = detail.decode("utf-8")[:160]
                except Exception:
                    detail = ""
                return {"ok": False, "msg": f"失败：{e} {detail}".strip()}
            code = getattr(e, "code", None)
            if isinstance(code, int):
                return {"ok": False, "msg": f"连接失败：远端返回 HTTP {code}"}
            if isinstance(e, TimeoutError):
                return {"ok": False, "msg": "连接超时，请检查 Base URL 与网络连通性"}
            return {"ok": False, "msg": "连接失败，请检查 Base URL、API Key 与网络设置"}


    # ---------------- AI 解释 ----------------
    @router.post("/api/explain", dependencies=[Depends(srv.require_permission("ask_chat"))])
    @trace.traced("explain")
    def explain():
        if not srv.ensure_solved():
            raise HTTPException(409, "not solved")
        key, base, model, _ = srv._sess().active_llm()
        viz_ex = srv._sess().viz
        ctx = AgentContext(
            coordinator=srv._sess().coordinator,
            report=srv._sess().report,
            baseline=srv._sess().baseline,
            viz_data=viz_ex,
            dr_signals=srv._sess().dr_signals,
            historical_data=srv._sess().df,
            selected_date=srv._sess().selected_date,
            engine=srv._sess().engine,
            schedule=viz_ex.get("final_schedule") if isinstance(viz_ex, dict) else None,
            llm_api_key=key,
            llm_base_url=base,
            llm_model=model,
        )
        tools = SchedulingTools(ctx)
        out = tools.explain_day()
        # 透传来源（"llm" | "rule" | "none"）：调用方据此在界面上标注本次解释是
        # LLM 生成还是规则模板降级，无需解析正文前缀。
        return {"text": out, "source": tools.last_explain_source}


    @router.post("/api/chat", dependencies=[Depends(srv.require_permission("ask_chat"))])
    @trace.traced("chat")
    def chat(req: ChatReq):
        if not srv.ensure_solved():
            raise HTTPException(409, "not solved")
        s = srv._sess()
        with s.lock:
            epoch = s.solve_epoch
            s.chat_history.append({"role": "user", "content": req.message})
        key, base, model, params = srv._sess().active_llm()
        viz_now = srv._sess().viz
        ctx = AgentContext(
            coordinator=srv._sess().coordinator,
            report=srv._sess().report,
            baseline=srv._sess().baseline,
            viz_data=viz_now,
            dr_signals=srv._sess().dr_signals,
            historical_data=srv._sess().df,
            selected_date=srv._sess().selected_date,
            engine=srv._sess().engine,
            schedule=viz_now.get("final_schedule") if isinstance(viz_now, dict) else None,
            llm_api_key=key,
            llm_base_url=base,
            llm_model=model,
        )
        agent: Any = srv.create_agent(ctx, api_key=key, base_url=base, model=model, params=params)
        _rt = trace.current_run()
        if _rt is not None:
            _rt.attrs.update(mode=getattr(agent, "mode", "unknown"),
                             date=srv._sess().selected_date,
                             question_len=len(req.message or ""))
        try:
            response = guard_ai_output(agent.respond(req.message))
        except Exception as e:
            _log.exception("对话Agent异常: %s", e)
            response = sanitize_error_reply(e)
        # chat_history 只 append 不裁剪 → 环形上限 200 条（返回窗口仍是最近 16 条）
        # 读写都要在锁内：/api/chat 是 sync 端点，FastAPI 放线程池跑，
        # 与事件循环里的 /api/chat/stream 真的会并发改同一个 list。
        s = srv._sess()
        with s.lock:
            s.chat_history.append({"role": "assistant", "content": response})
            if len(s.chat_history) > 200:
                del s.chat_history[:-200]
            tail = s.chat_history[-16:]
        # 对话工具可能重跑调度：仅在世代号未过期时回写，防止覆盖新数据/参数结果
        if ctx.report is not None and ctx.report is not s.report:
            with s.lock:
                if s.solve_epoch == epoch:
                    s.coordinator, s.report, s.baseline, s.viz = ctx.coordinator, ctx.report, ctx.baseline, ctx.viz_data
        return {"reply": response, "history": tail,
                "mode": getattr(agent, "mode", "unknown"),
                "notice": getattr(agent, "fallback_reason", "") or ""}


    async def _respond_in_thread(agent, message: str):
        """非流式回复也产出 ("content", text)，让上面的心跳循环只有一种输入。

        关键是**必须换线程**：`agent.respond` 是同步的，规则模式下它可能直接跑一次
        MILP（实测 solve p50 49.7 s）。在 `async def` 端点里原地调用它，冻住的是整个
        事件循环——看板所有接口、进度轮询一起停摆，而且心跳自己也发不出去。
        """
        yield "content", await asyncio.to_thread(agent.respond, message)


    @router.post("/api/chat/stream", dependencies=[Depends(srv.require_permission("ask_chat"))])
    async def chat_stream(req: ChatReq):
        """流式对话（SSE）。

        协议（每条都是 `data: {json}\\n\\n`）：
          `{"delta": "..."}`       正文增量，进 history
          `{"reasoning": "..."}`   思维链增量，**不**进正文也不进 history，前端折叠显示
          `{"heartbeat": 4.0}`     静默秒数（工具在跑 MILP），仅用于前端提示
          `{"notice": "..."}`      降级/告警说明，一次对话最多一条
          `{"done": true, "history": [...], "mode": "..."}` 收尾
        是否真正逐字由 llm_params.stream 决定——前端只实现一套解析逻辑：
        开关关闭时服务端一次性发出整段 delta，视觉上等同「整段返回」。
        前端对未识别的键一律忽略，所以加事件种类不破坏旧页面。

        ⚠️ 追溯 run 开在 `gen()` **里面**，不能用 `@trace.traced` 包这个端点：装饰器的
        `with` 只圈到"生成器对象被创建"那一刻就退出，真正的 LLM 调用与工具执行发生在
        之后被逐块消费时。那样记出来的运行是亚毫秒、0 环节——追溯页会拿到一个看起来
        正常、其实什么都没量的数字（这个错就是这么被追溯页发现的）。
        """
        if not srv.ensure_solved():
            raise HTTPException(409, "not solved")

        # ⚠️ contextvar（_CURRENT_SESSION）在流式生成器的执行上下文中不保证可见，
        # 因此在进入生成器之前把会话对象捕获进闭包，生成器内一律用 s。
        s = srv._sess()
        with s.lock:
            epoch = s.solve_epoch
            s.chat_history.append({"role": "user", "content": req.message})
        key, base, model, params = s.active_llm()
        ctx = AgentContext(coordinator=s.coordinator, report=s.report, baseline=s.baseline,
                           viz_data=s.viz, dr_signals=s.dr_signals, historical_data=s.df,
                           selected_date=s.selected_date, engine=s.engine,
                           schedule=s.viz.get("final_schedule") if isinstance(s.viz, dict) else None,
                           llm_api_key=key, llm_base_url=base, llm_model=model)
        agent = srv.create_agent(ctx, api_key=key, base_url=base, model=model, params=params)
        use_stream = bool(params.get("stream")) and callable(getattr(agent, "astream", None))

        def _sse(obj) -> str:
            return "data: " + json.dumps(obj, ensure_ascii=False) + "\n\n"

        async def gen():
            acc = []
            html_guard = StreamingHtmlSanitizer()
            notice = getattr(agent, "fallback_reason", "") or ""
            with trace.run("chat_stream",
                           mode=getattr(agent, "mode", "unknown"),
                           date=s.selected_date, stream=use_stream,
                           question_len=len(req.message or "")):
                if notice:
                    # 降级原因先于正文到达：前端据此在气泡上方挂横幅。
                    # 只写日志等于没写——用户看到的只是"回复很机械"。
                    yield _sse({"notice": notice})
                source = (agent.astream(req.message) if use_stream
                          else _respond_in_thread(agent, req.message))
                ait = source.__aiter__()
                nxt = None
                try:
                    # 心跳：工具里的 MILP 单次求解实测 p50 49.7 s / max 68.2 s
                    # （追溯日志 solve 口径），这段时间流上一个字节都没有。
                    # 前端因此在静默超过 _SSE_IDLE_S 时收到 heartbeat，用来显示
                    # "正在求解"；同时避免任何中间层按空闲超时掐连接。
                    idle = 0.0
                    while True:
                        if nxt is None:
                            nxt = asyncio.ensure_future(ait.__anext__())
                        try:
                            # shield：wait_for 超时默认会 cancel 掉被等的任务，
                            # 那样下一次读的就是"已被取消的 __anext__"，整条流就断了。
                            kind, piece = await asyncio.wait_for(
                                asyncio.shield(nxt), srv._SSE_IDLE_S)
                        except asyncio.TimeoutError:
                            idle += srv._SSE_IDLE_S
                            yield _sse({"heartbeat": round(idle, 1)})
                            continue
                        except StopAsyncIteration:
                            break
                        nxt = None
                        idle = 0.0
                        if kind == "reasoning":
                            # 思维链不进 acc：它不是回复正文，不该进 history、
                            # 也不该被 Markdown 渲染成正文的一部分。
                            yield _sse({"reasoning": piece})
                        else:
                            piece_out = html_guard.feed(piece)
                            if piece_out:
                                acc.append(piece_out)
                                yield _sse({"delta": piece_out})
                    tail_out = html_guard.flush()
                    if tail_out:
                        acc.append(tail_out)
                        yield _sse({"delta": tail_out})
                except Exception as e:
                    _log.exception("流式对话Agent异常: %s", e)
                    msg = sanitize_error_reply(e)
                    acc.append(msg)
                    yield _sse({"delta": msg})
                finally:
                    if nxt is not None:
                        nxt.cancel()
                    # 回合必须闭合：客户端中途断开时，旧实现只 append 了 user 那条，
                    # history 里就永久留下一句没有回复的提问，下一轮再叠上去，
                    # 上下文顺序整个错位。
                    response = guard_ai_output("".join(acc)) or "（空回复）"
                    with s.lock:
                        s.chat_history.append({"role": "assistant", "content": response})
                        if len(s.chat_history) > 200:
                            del s.chat_history[:-200]
                        tail = s.chat_history[-16:]
                # 与 /api/chat 一致：工具可能重跑调度 → 校验世代号后同步最新结果
                schedule_updated = False
                if ctx.report is not None and ctx.report is not s.report:
                    with s.lock:
                        if s.solve_epoch == epoch:
                            s.coordinator, s.report, s.baseline, s.viz = (
                                ctx.coordinator, ctx.report, ctx.baseline, ctx.viz_data)
                            schedule_updated = True
                yield _sse({"done": True, "history": tail,
                            "mode": getattr(agent, "mode", "unknown"),
                            "schedule_updated": schedule_updated})

        return StreamingResponse(
            gen(), media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


    @router.post("/api/chat/clear", dependencies=[Depends(srv.require_permission("ask_chat"))])
    def chat_clear():
        s = srv._sess()
        with s.lock:
            s.chat_history = [{"role": "assistant",
                               "content": "对话已清空。可以问我收益、温度、调度原因，或让我调参重跑。"}]
            return {"ok": True, "history": list(s.chat_history)}


    @router.get("/api/chat/history", dependencies=[Depends(srv.require_permission("read_dashboard"))])
    def chat_history():
        s = srv._sess()
        with s.lock:
            return {"history": s.chat_history[-16:]}


    return router
