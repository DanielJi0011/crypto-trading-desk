"""交易经理受限下单工具（2026-10-31 用户决定；交易经理所有入口固定走本工具，无开关）。

做法：交易经理在讨论汇总之后，按固定参数「调用」一次下单工具（严格 JSON schema 结构化输出）；代码只做两件事：
1) 参数校验 + 硬护栏预检（沿用 demo_exec.check_open、sizing、stop_cooldown、drift 等现有函数，不另写一套）；
   不通过 → 把具体原因与允许范围原样返回交易经理，让它当场改参数重试（最多 TOOL_MAX_ATTEMPTS 次）；
2) 通过 → 原样映射为 ManagerDecision，交给现有执行层（组合经理 _pm_execute_demo_locked 及其背后的
   open_now / place_trigger / place_add_trigger / keep_same_trigger / cancel_triggers / apply_tm_expiry）执行。
不做关键词识别、不静默改数：交易经理给的点位、张数（margin_pct）、risk_scale、保留/重挂以其参数为准，只受硬护栏封顶。
理由文字只进复盘日报，不参与执行。只对 OKX 模拟盘（demo）下单，本模块不含任何实盘下单逻辑。"""
from __future__ import annotations

import json
from typing import Literal

from pydantic import BaseModel, Field

TOOL_MAX_ATTEMPTS = 3          # 沿用项目「模型调用失败重试 3 次」约定
OPEN_ACTS = ("open", "add", "pending", "replace_pending")
TRIGGER_ACTS = ("pending", "replace_pending", "keep_pending")


class OrderToolCall(BaseModel):
    """交易经理下单工具的参数（固定、受限）。"""
    action: Literal["open", "add", "pending", "keep_pending", "replace_pending", "cancel_pending", "hold", "close", "reduce"] = Field(
        description="open=无持仓现价开仓；add=有持仓同向现价加仓；pending=挂新条件入场单（无现有挂单时）；"
                    "keep_pending=保留现有挂单（不撤、张数不变，只按你给的止损止盈/有效期更新）；replace_pending=撤现有挂单按你给的参数重挂；"
                    "cancel_pending=撤掉现有挂单不再挂；hold=不开仓不动挂单（有持仓时可用 new_stop/new_tp 调点）；close=平掉持仓；reduce=部分减仓")
    side: Literal["long", "short"] | None = Field(default=None, description="方向：open/add/pending/keep_pending/replace_pending 必填，必须与共识方向一致")
    entry: float | None = Field(default=None, description="open/add 必填：现价入场价（写当前价）")
    trigger_px: float | None = Field(default=None, description="pending/replace_pending/keep_pending 必填：触发价（keep_pending 填现有挂单触发价）")
    condition: Literal["gte", "lte"] | None = Field(default=None, description="pending/replace_pending 必填：gte=涨到≥触发价开仓，lte=跌到≤触发价开仓")
    stop_loss: float | None = Field(default=None, description="开仓/加仓/挂单类必填：止损价（做多在下方、做空在上方，距入场≤12%，超过 8% 的宽止损单风险预算降档为 0.75 倍）")
    take_profit: float | None = Field(default=None, description="开仓/加仓/挂单类必填：止盈价，盈亏比≥1.5")
    margin_pct: float | None = Field(default=None, description="可选：本单保证金占权益%（定张数，以你为准，只受硬护栏封顶）；留空=按单笔风险定仓×risk_scale。"
                                      "keep_pending（保留挂单）不改张数，此字段不起作用，不要填")
    risk_scale: float = Field(default=1.0, description="0~1：未给 margin_pct 时按风险定仓的缩放。keep_pending（保留挂单）不改张数，此字段不起作用，不要填")
    leverage: float = Field(default=1, description="杠杆（只作上限，新开仓上限由代码强制）")
    expire_hours: float | None = Field(default=None, description="pending/replace_pending/keep_pending 必填（keep_expiry=true 时可不填）：有效期小时，"
                                       "从挂单时刻起算：pending/replace_pending 从本次新挂单时刻起算；keep_pending 从现有挂单的原挂单时刻起算（不是从现在起算）")
    keep_expiry: bool = Field(default=False, description="仅 keep_pending/replace_pending 可用：true=沿用现有挂单原到期时刻，忽略 expire_hours；若原到期早于下一场开场后 2 小时，系统会自动顺延到下一场开场后 2 小时")
    new_stop: float | None = Field(default=None, description="hold/reduce 有持仓时可选：新止损（只能收紧）")
    new_tp: float | None = Field(default=None, description="hold/reduce 有持仓时可选：新止盈（须在现价盈利一侧）")
    exit_mode_switch: Literal["trailing", "fixed"] | None = Field(default=None, description="hold/reduce 有持仓时可选：把该仓位的退出模式原地切换为 trailing=移动止损 / fixed=固定止盈止损（不平仓、不重开）。这是你自己的判断——行情判定只是参考输入，代码不按阶段替你决定切不切。切换时止损保持现值、绝不放松；切 fixed 必须同时给 switch_take_profit（新固定止盈）；切 trailing 时 switch_take_profit 作计划止盈（激活线基准，不挂单），可省略=沿用原固定止盈。切换时不要同时给 new_tp")
    switch_take_profit: float | None = Field(default=None, description="配合 exit_mode_switch：切 fixed 时的新固定止盈（必填，按现价与现止损算盈亏比须≥1.5）；切 trailing 时的计划止盈（可省略，省略则沿用原固定止盈作计划止盈）")
    reduce_fraction: float | None = Field(default=None, description="reduce 必填：减仓比例 0.1~0.9")
    horizon_days: int = Field(default=5, description="持有周期天数 1~30")
    invalidation: str = Field(default="", description="必填：什么情况说明判断错了")
    rationale: str = Field(default="", description="必填：中文理由（只进复盘日报，不参与执行）。"
                           "reason/rationale 里的任何操作意图都不会被执行，要动作必须通过 action 字段（例如 reduce 或改 new_tp）")


REQUIRED = {"open": ("side", "entry", "stop_loss", "take_profit"),
            "add": ("side", "entry", "stop_loss", "take_profit"),
            "pending": ("side", "trigger_px", "condition", "stop_loss", "take_profit", "expire_hours"),
            "replace_pending": ("side", "trigger_px", "condition", "stop_loss", "take_profit", "expire_hours"),
            "keep_pending": ("side", "trigger_px", "stop_loss", "take_profit", "expire_hours"),
            "reduce": ("reduce_fraction",), "close": (), "hold": (), "cancel_pending": ()}


def required(call) -> tuple:
    """keep_expiry=true 的 keep_pending/replace_pending 不要求 expire_hours（沿用原到期时刻）。"""
    r = REQUIRED[call.action]
    return tuple(k for k in r if k != "expire_hours") if call.keep_expiry and call.action in ("keep_pending", "replace_pending") else r


def _parse_ts(v):
    import datetime as _dt
    if not v:
        return None
    for f in ("%Y-%m-%d %H:%M:%S%z", "%Y-%m-%dT%H:%M:%S%z"):
        try:
            return _dt.datetime.strptime(str(v), f)
        except ValueError:
            pass
    try:
        return _dt.datetime.fromisoformat(str(v))
    except ValueError:
        return None


def remaining_hours(expires) -> float | None:
    """现有挂单原到期时刻距现在的小时数；无到期或已过期返回 None。"""
    from desk import settings
    t = _parse_ts(expires)
    if t is None:
        return None
    if t.tzinfo is None:
        t = t.replace(tzinfo=settings.now().tzinfo)
    h = (t - settings.now()).total_seconds() / 3600
    return h if h > 0 else None


def _num(v):
    try:
        return float(v) if v not in (None, "") and float(v) > 0 else None
    except (TypeError, ValueError):
        return None


def validate(cfg, call: OrderToolCall, ctx: dict) -> list[str]:
    """返回拒绝原因列表（空=通过）。ctx: inst, mk, bk, pos, consensus_side, existing（现有条件单 dict 或 None）。
    只用现有函数做硬护栏预检，不改任何参数。"""
    from desk import sizing
    errs: list[str] = []
    a, pos, ex, cs = call.action, ctx.get("pos"), ctx.get("existing"), ctx.get("consensus_side")
    mk, bk, inst = ctx["mk"], ctx["bk"], ctx["inst"]
    rc = sizing.rcfg(cfg)
    ctx.pop("_gate_notes", None)   # 门收敛留痕（§3.5 让位 / §3.7 周线咨询 / §3.8 突破保底）：每轮校验重记，避免重试间串味
    # 1) 必填项
    miss = [k for k in required(call) if (getattr(call, k) in (None, "") if k in ("side", "condition") else _num(getattr(call, k)) is None)]
    if not (call.invalidation or "").strip():
        miss.append("invalidation")
    if not (call.rationale or "").strip():
        miss.append("rationale")
    if miss:
        errs.append(f"[MISSING] action={a} 缺必填参数：{'、'.join(miss)}（必须给具体正数，不能留空）")
        return errs
    # 2) 动作与账户状态
    if a == "open" and pos:
        errs.append("[STATE] 该币已有持仓，不能 open；同向加仓请用 add，或 hold/close/reduce")
    if a == "add" and not pos:
        errs.append("[STATE] 该币没有持仓，不能 add；请用 open 或 pending")
    if a in ("close", "reduce") and not pos:
        errs.append(f"[STATE] 该币没有持仓，不能 {a}")
    if a in ("keep_pending", "replace_pending", "cancel_pending") and not ex:
        errs.append(f"[STATE] 该币没有现有条件挂单，不能 {a}；新挂单请用 pending")
    if ex and a in ("pending", "hold", "open"):
        errs.append(f"[STATE] 该币有现有条件挂单 {ex.get('algoId')}（{ex.get('side')} 触发价 {ex.get('trigger_px')}，"
                    f"{ex.get('sz')} 张）：必须明确 keep_pending（保留）、replace_pending（撤旧重挂）或 cancel_pending（撤单），"
                    "或 close/reduce 处理持仓")
    if a == "keep_pending" and ex and _num(call.trigger_px) and not sizing.same_px(
            float(call.trigger_px), float(ex["trigger_px"]), float(sizing.scfg(cfg)["same_px_tol_pct"])):
        errs.append(f"[KEEP] keep_pending 的 trigger_px 须等于现有挂单触发价 {ex['trigger_px']}；改价位请用 replace_pending")
    if call.keep_expiry and a not in ("keep_pending", "replace_pending"):
        errs.append(f"[EXPIRY] keep_expiry=true 只用于 keep_pending/replace_pending（沿用现有挂单原到期时刻）；{a} 请改为 false")
    elif call.keep_expiry and ex and remaining_hours(ex.get("expires")) is None:
        errs.append(f"[EXPIRY] 现有挂单原到期时刻 {ex.get('expires') or '未登记'} 无法沿用（未登记或已过期）；请设 keep_expiry=false 并给 expire_hours")
    if a == "reduce" and call.reduce_fraction is not None and not (0.1 <= float(call.reduce_fraction) <= 0.9):
        errs.append(f"[REDUCE] reduce_fraction={call.reduce_fraction} 超出允许范围 0.1~0.9（全平请用 close）")
    if call.exit_mode_switch and a not in ("hold", "reduce"):
        errs.append(f"[EXIT_SWITCH] exit_mode_switch 只用于有持仓时的 hold/reduce（当前 action={a}）：切换退出模式是原地换单，"
                    "不平仓、不重开，不要用 close/open 绕")
    if errs:
        return errs
    # 3) 方向：交易经理不能翻转共识
    if a in OPEN_ACTS or a == "keep_pending":
        if cs is None:
            errs.append("[DIRECTION] 当前加权共识无方向，不能开仓/挂单；只能 hold、cancel_pending、close、reduce")
        elif call.side != cs:
            errs.append(f"[DIRECTION] side={call.side} 与共识方向 {cs} 相反：交易经理不能翻转多空，只能按共识方向下单或 hold/否决")
        if pos and call.side != pos.get("side"):
            errs.append(f"[DIRECTION] 现有持仓方向 {pos.get('side')}，不反手（须先 close）")
        if errs:
            return errs
    # 3.5) 趋势市护栏（2026-11-11 改版：判定来源为 LLM 行情判定，desk/regime_judge）：只在本场判定生效
    #      （方向与下单方向一致且强度 strong/moderate）时触发；判定失败/无趋势完全不触发。
    #      作用域 = 新入场 open/pending/replace_pending（keep_pending 沿用原单，不在此列）。
    #      2026-11-21 门收敛：近价带与 §3.8 波段位冲突时 H4 优先（近价带单侧放宽到波段位），让位放行留痕。
    #      2026-12-05 用户决定：近价门（TREND_DIST）与末段衰竭降级（TREND_OVERSOLD）双双降为
    #      advisory（默认）——数值照常计算披露，越线只往 _gate_notes 留痕、不返回 errs 拒绝，
    #      入场距离与末段仓位归交易经理；mode=block 恢复原硬拦（近价含 H4 让位、降级含 open
    #      禁令与 rs 上限）。mode 只认 regime 里 build_regime 写入的 cfg 代码计算值（trend_cfg），
    #      与 §3.7/§3.8 同口径。注意：tr.downgrade 标志本身不变，§3.6/§3.6b 的移动止损/保本锁
    #      末段资格逻辑照常读它（退出机制层，不在本节范围）。
    tr = ctx.get("trend") or {}
    if tr.get("enabled") and tr.get("active") and a in ("open", "pending", "replace_pending") and call.side == tr.get("side"):
        tc = tr.get("cfg") or {}
        atr, last = float(mk.get("atr14") or 0), float(mk["last"])
        rs = float(call.risk_scale if call.risk_scale is not None else 1.0)
        rs_cap = float(tc.get("oversold_risk_scale", 0.5))
        dist_block = tc.get("dist_mode", "advisory") == "block"
        os_block = tc.get("oversold_mode", "advisory") == "block"
        if tr.get("downgrade"):
            if a == "open":
                if os_block:
                    errs.append("[TREND_OVERSOLD] 本场行情判定为末段衰竭（late_exhaustion）降级中：禁用现价 open，只许近价 pending"
                                f"（触发价距现价≤{float(tc.get('near_atr', 0.3)):g}×ATR14），且 risk_scale≤{rs_cap:g}")
                else:
                    ctx.setdefault("_gate_notes", []).append(
                        "[TREND_OVERSOLD] 本场末段衰竭（late_exhaustion）降级中，本单为现价 open："
                        "咨询模式（advisory）不拦截，仅披露留痕（硬拦需 manager.trend_oversold_mode=block）")
            if rs > rs_cap + 1e-12:
                if os_block:
                    errs.append(f"[TREND_OVERSOLD] 本场行情判定为末段衰竭（late_exhaustion）降级中：risk_scale={rs:g} 超过降级上限 {rs_cap:g}，请改小后重试")
                else:
                    ctx.setdefault("_gate_notes", []).append(
                        f"[TREND_OVERSOLD] 本场末段衰竭（late_exhaustion）降级中，本单 risk_scale={rs:g} 超过降级参考上限 "
                        f"{rs_cap:g}：咨询模式（advisory）不拦截、不夹紧，仅披露留痕（硬拦需 manager.trend_oversold_mode=block）")
        if a in ("pending", "replace_pending") and atr > 0 and _num(call.trigger_px):
            cap = float(tc.get("near_atr", 0.3)) * atr
            trig = float(call.trigger_px)
            lo_b, hi_b = last - cap, last + cap
            # 入场门优先级（2026-11-21 门收敛，用户批准）：近价带边缘与 §3.8 的 4H 波段位冲突时
            # H4 优先——做空把近价上限放宽到波段高点、做多把下限放宽到波段低点（另一侧不变）。
            # 波段值只认 regime 里的代码计算值、且结构门启用时才让位；波段缺失/结构门关闭维持原带。
            # 2026-12-05 起让位仅在近价门 block 模式下计算：advisory 时近价带本身不拒绝、带外
            # 只留痕，让位无从谈起（不留死逻辑）。
            _h4 = (ctx.get("trend") or {}).get("h4") or {}
            _yield_to = None
            if dist_block and _h4.get("enabled"):
                if call.side == "short" and _h4.get("swing_high") is not None and float(_h4["swing_high"]) > hi_b:
                    hi_b = _yield_to = float(_h4["swing_high"])
                elif call.side == "long" and _h4.get("swing_low") is not None and float(_h4["swing_low"]) < lo_b:
                    lo_b = _yield_to = float(_h4["swing_low"])
            if trig < lo_b - 1e-9 or trig > hi_b + 1e-9:
                if dist_block:
                    errs.append(f"[TREND_DIST] 趋势市近价护栏（依本场 LLM 行情判定）：触发价 {trig:g} 距现价 {last:g} 为 {abs(trig - last):.6g}，"
                                f"超过上限 {float(tc.get('near_atr', 0.3)):g}×ATR14={cap:.6g}；允许触发价范围 "
                                f"{lo_b:.6g}~{hi_b:.6g}（gte 小反弹或 lte 跌破均可），请改近后重试，"
                                "或改用 open 现价入场，不要改成 hold 绕过")
                else:
                    ctx.setdefault("_gate_notes", []).append(
                        f"[TREND_DIST] 触发价 {trig:g} 距现价 {last:g} 为 {abs(trig - last):.6g}，超过近价参考带 "
                        f"{float(tc.get('near_atr', 0.3)):g}×ATR14={cap:.6g}（参考范围 {lo_b:.6g}~{hi_b:.6g}）："
                        "咨询模式（advisory）不拦截，仅披露留痕（硬拦需 manager.trend_dist_mode=block）")
            elif _yield_to is not None and abs(trig - last) > cap + 1e-9:
                # 触发价超出原近价带、靠 H4 让位才放行 → 留痕（经 to_decision 进决策记录）
                ctx.setdefault("_gate_notes", []).append(
                    f"[TREND_DIST→H4_STRUCT] 近价门与 4H 结构门冲突：H4 优先，近价带放宽至波段位 {_yield_to:g}"
                    f"（TREND_DIST yielded to H4_STRUCT），触发价 {trig:g} 在放宽范围内放行")
        if errs:
            return errs
    # 3.6) 移动止损退出标记（2026-11-14 用户批准，desk/trailing_stop.py）：趋势市生效（方向一致、强度
    #      strong/moderate）、非末段衰竭的新入场（open，或无持仓时的 pending/replace_pending）→ 该仓位
    #      改用移动止损退出。此处只把计划止盈与开仓 ATR 记进 ctx（执行层据此不挂固定止盈单）；
    #      TM 的计划止盈仍过下面 §4 的其余硬护栏校验；RR≥min_rr 对移动止损单仅记录不拦截
    #      （2026-12-08 用户批准，见 §4）。加仓腿/keep_pending 不在范围。
    if a in ("open", "pending", "replace_pending") and not (a != "open" and pos):
        from desk import demo_exec as _DX
        if (_DX.ecfg(cfg)["trailing_stop"].get("enabled") and tr.get("enabled") and tr.get("active")
                and not tr.get("downgrade") and call.side and call.side == tr.get("side")
                and _num(call.take_profit) and float(mk.get("atr14") or 0) > 0):
            ctx["_trailing_exit"] = {"plan_tp": float(call.take_profit), "atr14": float(mk["atr14"])}
    # 3.6b) 保本锁资格标记（2026-11-20 用户批准，desk/breakeven_lock.py）：作用域与 §3.6 相同的新入场
    #       （open，或无持仓时的 pending/replace_pending；有持仓时的 pending 是加仓腿，不在范围）。
    #       条件：保本锁开关开、本单未被标移动止损（互斥——移动止损第一步棘轮即近保本位，是超集）、
    #       开仓时未处末段衰竭降级（tr.downgrade 生效 = 生效 stage 为 late_exhaustion、方向一致且
    #       强度生效；判定失败/无趋势不是衰竭，照常纳入）。R 在此刻按下单参数冻结：R=|计划入场价 −
    #       原始止损|（open 用 entry，缺失时用现价；pending 用触发价），成交后随登记落盘，盯盘脚本
    #       据此在浮盈达到 trigger_r×R 时把止损移到实际入场价；严禁用日后收紧过的现止损重算 R。
    if a in ("open", "pending", "replace_pending") and not (a != "open" and pos) and "_trailing_exit" not in ctx:
        from desk import demo_exec as _DXB
        _late = bool(tr.get("enabled") and tr.get("active") and tr.get("downgrade")
                     and call.side and call.side == tr.get("side"))
        _eref = (_num(call.entry) or float(mk["last"])) if a == "open" else _num(call.trigger_px)
        if (_DXB.ecfg(cfg)["breakeven_lock"].get("enabled") and not _late
                and _num(call.stop_loss) and _eref):
            _r = abs(float(_eref) - float(call.stop_loss))
            if _r > 0:
                ctx["_breakeven_open"] = {"entry_ref": float(_eref), "orig_stop": float(call.stop_loss),
                                          "r_dist": _r, "stage_at_open": (tr.get("judge") or {}).get("stage")}
    # 3.7) 周线方向过滤（决策 2，2026-11-15 用户批准，desk/regime_judge.weekly_block_reason）：周线方向是
    #      纯代码数据（完整周收盘 vs 周 MA20 位置 + 五周斜率），与 LLM 判定是否生效无关——判定失败但
    #      特征表在，过滤照常生效。作用域同 §3.5：新入场 open/pending/replace_pending；keep_pending
    #      沿用原单、add 是已有持仓的加仓腿，均不在此列。周线中性/缺失/过滤关闭 → 不拦（fail-soft）。
    #      2026-11-21 门收敛（用户批准）：mode=advisory（默认）时逆周线不硬拦，只留痕披露；
    #      mode=block 时恢复原硬拦。mode 只认 regime 里 build_regime 写入的代码计算值。
    if a in ("open", "pending", "replace_pending"):
        from desk import regime_judge as _RJ
        _wb = _RJ.weekly_block_reason(ctx.get("trend"), call.side)
        if _wb:
            _wk = (ctx.get("trend") or {}).get("weekly") or {}
            if _wk.get("mode", "advisory") == "block":
                errs.append(_wb)
                return errs
            ctx.setdefault("_gate_notes", []).append(
                f"[WEEKLY_DIR] 周线方向为 {_wk.get('direction')}，本单 side={call.side} 逆周线："
                "咨询模式（advisory）不拦截，仅披露留痕（硬拦需 manager.weekly_filter.mode=block）")
    # 3.8) 4H 入场结构（2026-11-15 用户批准，desk/regime_judge.h4_block_reason）：4H 波段是纯代码数据
    #      （已收盘 4H K 线的最近确认枢轴高/低点），与 LLM 判定是否生效无关——判定失败但特征表在，
    #      结构检查照常运行。作用域同 §3.7：新入场 open/pending/replace_pending（open 以现价为入场价
    #      比对）；add 加仓腿、keep_pending 沿用原单不在此列。波段缺失/开关关闭 → 不拦（fail-soft）。
    #      2026-11-21 门收敛：突破保底（海龟式 failsafe，无状态）——现价已越过 20 日极值且与下单
    #      方向一致时不拦截，留痕 [H4_BREAKOUT_PASS]（见下方裁定）。
    #      2026-12-05 用户决定：mode=advisory（默认）时不硬拦，只留痕披露——入场点位决策归交易
    #      经理；mode=block 时恢复原硬拦（含突破保底）。mode 只认 regime 里 build_regime 写入的
    #      代码计算值，与 §3.7 周线过滤同口径。
    if a in ("open", "pending", "replace_pending"):
        from desk import regime_judge as _RJ
        _px = float(mk["last"]) if a == "open" else _num(call.trigger_px)
        _hb = _RJ.h4_block_reason(ctx.get("trend"), call.side, _px)
        if _hb and ((ctx.get("trend") or {}).get("h4") or {}).get("mode", "advisory") != "block":
            ctx.setdefault("_gate_notes", []).append(
                f"[H4_STRUCT] 本单入场价 {_px:g} 落在 4H 波段内部（side={call.side}）："
                "咨询模式（advisory）不拦截，仅披露留痕（硬拦需 manager.h4_entry_structure.mode=block）")
            _hb = None
        if _hb:
            # 突破保底：极值取自 mk（manager.market_ctx 的 20 日高/低，与特征表同源同口径）；
            # 生产特征表 features() 从不写 hi_20/lo_20（只在内部算 pos_in_range），特征表仅作回退。
            # 做空看现价 ≤ lo_20、做多看现价 ≥ hi_20。极值缺失/非法 → 不触发保底，照常拦截。
            import math as _math
            _feat = (ctx.get("trend") or {}).get("features") or {}
            _last = float(mk["last"])
            _key = "lo_20" if call.side == "short" else "hi_20" if call.side == "long" else None
            _ext = mk.get(_key) if _key else None
            if _ext is None:
                _ext = _feat.get(_key) if _key else None
            _brk = (isinstance(_ext, (int, float)) and _math.isfinite(float(_ext))
                    and ((_last <= float(_ext)) if call.side == "short" else (_last >= float(_ext))))
            if _brk:
                ctx.setdefault("_gate_notes", []).append(
                    f"[H4_BREAKOUT_PASS] 现价 {_last:g} 已越过 20 日{'最低' if call.side == 'short' else '最高'} "
                    f"{float(_ext):g}（与 {call.side} 方向一致的突破），4H 结构门不拦截本单（海龟式保底）")
            else:
                errs.append(_hb)
                return errs
    # 4) 点位硬护栏（止损侧向、距离≤stop_max_pct、止盈侧向、RR≥min_rr）
    if a in OPEN_ACTS or a == "keep_pending":
        px = float(mk["last"]) if a in ("open", "add") else float(call.trigger_px)
        sl, tp, sg = float(call.stop_loss), float(call.take_profit), (1 if call.side == "long" else -1)
        smax, min_rr = float(rc["stop_max_pct"]), float(rc.get("min_rr_after_adjust", 1.5))
        lo, hi = (px * (1 - smax), px) if sg > 0 else (px, px * (1 + smax))
        if sg * (px - sl) <= 0:
            errs.append(f"[STOP_SIDE] 止损 {sl:g} 在错误一侧（{'做多须低于' if sg > 0 else '做空须高于'}入场 {px:g}）；允许区间 {lo:.6g}~{hi:.6g}")
        elif abs(px - sl) / px > smax + 1e-12:
            errs.append(f"[STOP_MAX] 止损距入场 {abs(px - sl) / px:.2%} 超过上限 {smax:.0%}；允许区间 {lo:.6g}~{hi:.6g}")
        if sg * (tp - px) <= 0:
            errs.append(f"[TP_SIDE] 止盈 {tp:g} 不在盈利一侧（入场 {px:g}）")
        if not errs:
            rr = sizing.rr_ratio(call.side, px, sl, tp)
            if rr is None or rr + 1e-12 < min_rr:
                need = px + sg * min_rr * abs(px - sl)
                if "_trailing_exit" in ctx:
                    # 移动止损退出单（§3.6 已标记）：计划止盈不挂单、只作激活线基准，RR 仅记录不拦截
                    # （2026-12-08 用户批准，交易大师改进第 2 条）。固定止盈单/加仓腿/keep_pending 照常硬拦。
                    ctx.setdefault("_gate_notes", []).append(
                        f"[RR] 本单走移动止损退出，计划止盈仅作激活线基准：盈亏比 "
                        f"{('无效' if rr is None else f'{rr:.2f}')} < {min_rr:g} 仅记录不拦截"
                        f"（2026-12-08 用户批准，RR_MIN 对移动止损入场单改记录制）")
                else:
                    errs.append(f"[RR] 盈亏比 {('无效' if rr is None else f'{rr:.2f}')} < {min_rr:g}；按此止损，止盈至少 {need:.6g}（或收紧止损）")
        try:   # 风控带影子账本（2026-12-17）：宽止损原始点位留痕，记账失败不影响校验
            from desk import risk_band_shadow as _rbs
            _rbs.log_attempt(inst=inst, act=a, side=call.side, entry=px, stop=sl, tp=tp,
                             dist=abs(px - sl) / px, threshold=float(rc.get("wide_stop_threshold_pct", 0.08)),
                             cap=smax, outcome=("rejected:" + ";".join(errs)) if errs else "passed_point_guard",
                             decision_id=ctx.get("decision_id"))
        except Exception:
            pass
        if errs:
            return errs
    # 5) 冷却、价格漂移（现价单）
    if a in OPEN_ACTS or a == "keep_pending":
        from desk import stop_cooldown
        b = stop_cooldown.blocked(cfg, inst, call.side)
        if b:
            errs.append(f"[COOLDOWN] {inst} {call.side} 方向 {b['since_h']} 小时前被止损，冷却还剩 {b['left_h']} 小时，同向不能开仓/挂单")
    if a in ("open", "add"):
        e = drift_error(cfg, inst, mk)
        if e:
            errs.append(e)
    if errs:
        return errs
    # 6) 组合层硬护栏：check_open（保证金 33%、总名义 100%、同向净名义、单笔风险 1.0%（宽止损档 0.75%）、总热度 3%、日亏、KILL/HALT、最多 3 仓每币一仓）
    if a in OPEN_ACTS:
        errs += guard_errors(cfg, call, ctx)
    elif a == "keep_pending":
        errs += keep_errors(cfg, call, ctx)
    elif a in ("hold", "reduce") and pos:
        errs += position_adjust_errors(cfg, call, pos, mk)
        errs += exit_switch_errors(cfg, call, ctx)
    return errs


def _is_oversold_rs_err(e: str) -> bool:
    """§3.5 末段降级里「risk_scale 超过降级上限」那一条（与「禁用现价 open」那条区分：后者夹 rs 也救不了）。"""
    return e.startswith("[TREND_OVERSOLD]") and "risk_scale=" in e and "超过降级上限" in e


def try_clamp_oversold(call: OrderToolCall, errs: list, ctx: dict) -> OrderToolCall | None:
    """[TREND_OVERSOLD] 改 clamp（2026-11-22 共识包 C 项，用户批准）：
    验证失败**仅**由末段降级 risk_scale 上限一条引起时，把 risk_scale 夹到上限返回新参数；
    同时存在任何其他失败 → 返回 None，照旧拒绝重试。上限只读 ctx.trend.cfg 的生产配置值
    （与 validate §3.5 同源），不改数值本身；夹紧方向与降级语义一致（只收紧、不放宽）。"""
    if len(errs) != 1 or not _is_oversold_rs_err(errs[0]):
        return None
    tr = ctx.get("trend") or {}
    if not (tr.get("enabled") and tr.get("active") and tr.get("downgrade")):
        return None
    cap = float((tr.get("cfg") or {}).get("oversold_risk_scale", 0.5))
    rs = float(call.risk_scale if call.risk_scale is not None else 1.0)
    if rs <= cap + 1e-12:
        return None
    return call.model_copy(update={"risk_scale": cap})


def drift_error(cfg, inst, mk) -> str | None:
    from desk import drift, okx_data
    c = drift.dcfg(cfg)
    ref = (mk or {}).get("_analysis_ref") or {}
    if not c["enabled"] or not ref.get("px"):
        return None
    try:
        now_px = float(okx_data.last_price(inst))
    except Exception:
        return None   # 与现有 drift.skip 一致：取不到现价不阻断（执行层还会再查一次）
    dev = (now_px - float(ref["px"])) / float(ref["px"]) * 100
    if abs(dev) > float(c["max_pct"]):
        return (f"[DRIFT] 分析时 {float(ref['px']):.6g} → 现价 {now_px:.6g}，偏离 {dev:+.2f}% 超过 ±{float(c['max_pct']):g}%：现价单不下；"
                "可改用 pending 挂条件单或 hold")
    return None


def _qty(cfg, call, ctx, px, sl):
    """张数：给了 margin_pct 以交易经理为准；否则按现有 demo_size（单笔风险×risk_scale）。返回 (qty_coin, contracts, how) 或错误串。"""
    from desk import manager, okx_demo as X, config_safety
    bk, inst = ctx["bk"], ctx["inst"]
    lev = float(min(max(float(call.leverage or 1), 1), config_safety.max_open_leverage(cfg)))
    if _num(call.margin_pct):
        eq = float(bk.get("live_equity") or bk["equity"])
        notional = float(call.margin_pct) / 100 * eq * lev
        how = f"交易经理 margin_pct={float(call.margin_pct):g}%"
    else:
        agg = {"side": call.side, "entry_px": px, "stop_loss": sl, "S": ctx.get("S") or 0.0}
        r = manager.demo_size(cfg, agg, ctx["mk"], bk, to_decision(call, ctx), inst)
        if not r.get("ok"):
            return f"[SIZING] 按风险定仓失败：{r.get('reason')}"
        notional, lev = float(r["notional"]), float(r.get("leverage") or lev)
        how = f"按风险定仓×risk_scale {float(call.risk_scale):g}"
    sz = X.contracts(inst, notional / px)
    if not sz:
        return "[SIZE] 不足最小张数，请提高 margin_pct 或 hold"
    qty = float(sz) * float(X.instrument(inst)["ctVal"])
    return qty, sz, lev, how


def allowed_range(cfg, ctx, px, sl) -> str:
    from desk import demo_exec as DX
    g = cfg["guardrails"]
    eq = float(ctx["bk"]["equity"])
    dist = abs(px - sl) / px
    by_risk = DX.risk_cap_usd(cfg, eq, dist) / dist / eq * 100 if dist > 0 else 0
    return f"允许 margin_pct ≤ {min(float(g['max_position_pct']), by_risk):.2f}%（单笔保证金上限 {g['max_position_pct']}%，按此止损单笔风险上限约 {by_risk:.2f}%）"


def guard_errors(cfg, call, ctx) -> list[str]:
    from desk import demo_exec as DX
    if not DX.is_demo(cfg):   # 纸面模式（paper）不对接 OKX 合约规格，护栏由 pm_execute 纸面路径自行执行
        return []
    bk, inst, pos = ctx["bk"], ctx["inst"], ctx.get("pos")
    px = float(ctx["mk"]["last"]) if call.action in ("open", "add") else float(call.trigger_px)
    sl = float(call.stop_loss)
    q = _qty(cfg, call, ctx, px, sl)
    if isinstance(q, str):
        return [q]
    qty, sz, lev, how = q
    bk2 = bk if call.action in ("open", "add") else {**bk, "triggers": [t for t in bk.get("triggers") or [] if t.get("instId") != inst]}
    reasons, _checks = DX.check_open(cfg, bk2, inst, qty, px, sl, call.side, lev, add=pos if pos else None)
    rc = receipt(bk, sz, qty, px, sl, lev, how)
    if not reasons:
        ctx.setdefault("_sized", {})[call.action] = {"sz": sz, "qty": qty, "leverage": lev, "how": how, **rc}
        return []
    return [f"[GUARD] {r}" for r in reasons] + [f"[RANGE] 本次 {receipt_text(rc)}；{allowed_range(cfg, ctx, px, sl)}"]


def receipt(bk, sz, qty, px, sl, lev, how) -> dict:
    """预检回执：张数、名义、保证金、止损风险金额与占权益%（止损风险=张数×面值×|入场−止损|，不含手续费滑点）。"""
    eq = float(bk.get("live_equity") or bk.get("equity") or 0)
    notional = float(qty) * float(px)
    risk = float(qty) * abs(float(px) - float(sl))
    lev = float(lev or 1)
    return {"how": how, "sz": sz, "notional": round(notional, 2), "margin": round(notional / lev, 2), "leverage": lev,
            "stop_loss_usd": round(risk, 2), "risk_pct_equity": round(risk / eq * 100, 3) if eq > 0 else None,
            "margin_pct_equity": round(notional / lev / eq * 100, 3) if eq > 0 else None}


def receipt_text(r: dict) -> str:
    if not r:
        return ""
    pct = lambda v: "—" if v is None else f"{v:.2f}%"
    return (f"{r.get('how')} → {r.get('sz')} 张，名义 {r.get('notional'):,.2f} USDT，保证金 {r.get('margin'):,.2f} USDT"
            f"（占权益 {pct(r.get('margin_pct_equity'))}，杠杆 {r.get('leverage'):g}x），止损亏损约 {r.get('stop_loss_usd'):,.2f} USDT"
            f"（占权益 {pct(r.get('risk_pct_equity'))}）")


def keep_errors(cfg, call, ctx) -> list[str]:
    """保留现有挂单：按原张数，用现有 sizing.pending_keep_sltp（与执行层同一函数）预检交易经理的止损止盈，任何「保持原值」都返回给交易经理。"""
    from desk import manager, sizing
    ex, mk, rc, M = ctx["existing"], ctx["mk"], sizing.rcfg(cfg), cfg.get("manager") or {}
    r = sizing.pending_keep_sltp(ex["side"], ex["trigger_px"], ex.get("stop_loss"), ex.get("take_profit"),
                                 float(call.stop_loss), float(call.take_profit), float(mk["last"]),
                                 float(rc.get("min_rr_after_adjust", 1.5)), float(M.get("tp_min_gap_pct", 0.3)),
                                 allow_widen=True, stop_max_pct=float(rc["stop_max_pct"]),
                                 widen_check=manager.pending_widen_guard(cfg, ctx["inst"], ex, ctx["bk"]))
    bad = [x for x in r["reasons"] if "保持原" in x or "弃用" in x]
    if not bad:
        try:   # 保留挂单的回执：原张数 × 新止损
            from desk import demo_exec as DX, okx_demo as X
            if DX.is_demo(cfg) and ex.get("sz"):
                qty = float(ex["sz"]) * float(X.instrument(ctx["inst"])["ctVal"])
                ctx.setdefault("_sized", {})["keep_pending"] = receipt(ctx["bk"], ex["sz"], qty, float(ex["trigger_px"]),
                                                                      float(call.stop_loss), call.leverage, "保留原挂单张数")
        except Exception:
            pass
    return [f"[KEEP_GUARD] {x}（原挂单 {ex.get('sz')} 张不变）" for x in bad]


def position_adjust_errors(cfg, call, pos, mk) -> list[str]:
    from desk import sizing
    errs, sg, last = [], (1 if pos["side"] == "long" else -1), float(mk["last"])
    cur = _num(pos.get("sl_px"))
    if _num(call.new_stop) is not None:
        ns = float(call.new_stop)
        if sg * (last - ns) <= 0:
            errs.append(f"[NEW_STOP] new_stop {ns:g} 在现价 {last:g} 错误一侧（会立即触发）")
        elif cur is not None and sg * (ns - cur) < 0:
            errs.append(f"[NEW_STOP] 已有持仓止损只能收紧：现止损 {cur:g}，{'多单只能上移' if sg > 0 else '空单只能下移'}（允许 {'≥' if sg > 0 else '≤'} {cur:g}）")
    if _num(call.new_tp) is not None and sg * (float(call.new_tp) - last) <= 0:
        errs.append(f"[NEW_TP] new_tp {float(call.new_tp):g} 不在现价 {last:g} 盈利一侧")
    if not errs and (_num(call.new_stop) or _num(call.new_tp)):
        stop = _num(call.new_stop) or pos.get("sl_px")
        tp = _num(call.new_tp) or pos.get("tp_px")
        ok, msg, _ = sizing.guard_rr(pos["side"], float(pos.get("avg_px") or 0), stop, tp,
                                     float(sizing.rcfg(cfg).get("min_rr_after_adjust", 1.5)))
        if not ok:
            errs.append(f"[RR] 调点后 {msg}")
    return errs


def exit_switch_errors(cfg, call, ctx) -> list[str]:
    """退出模式切换校验（2026-11-24 用户批准）：切换是交易经理对已有持仓的自主裁量，代码只过
    现有硬护栏——HALT/KILL 全冻结不切、已是目标模式不切、旧纸面仓不切、无止损不切；切 trailing
    需移动止损机制启用、计划止盈在现价盈利一侧、本场 ATR14 可用（棘轮基准）；切 fixed 必须给
    新止盈且按现价/生效止损/新止盈算 RR≥min_rr（与 §4 同一 min_rr_after_adjust 口径）。
    行情判定阶段不是代码门：本函数不读 ctx.trend，切不切、切哪个方向全凭交易经理判断。"""
    sw = call.exit_mode_switch
    if not sw:
        return []
    from desk import demo_exec as DX, settings, sizing
    pos, mk, inst = ctx["pos"], ctx["mk"], ctx["inst"]
    errs: list[str] = []
    if settings.halt_active() or settings.kill_active():
        return ["[EXIT_SWITCH] HALT/KILL 全冻结期间不切换退出模式"]
    if pos.get("legacy"):
        return ["[EXIT_SWITCH] 旧纸面仓由旧仓盯盘管理，不切换退出模式"]
    if _num(call.new_tp) is not None:
        errs.append("[EXIT_SWITCH] 切换退出模式时不要同时给 new_tp（切 fixed 的新止盈用 switch_take_profit；切 trailing 后没有固定止盈）")
    meta = (DX.reg().get("positions") or {}).get(inst) or {}
    cur_mode = "trailing" if meta.get("exit_mode") == "trailing" else "fixed"
    if cur_mode == sw:
        errs.append(f"[EXIT_SWITCH] 该仓位已是{'移动止损' if sw == 'trailing' else '固定止盈止损'}，无需切换")
        return errs
    last, cur_stop = float(mk["last"]), _num(pos.get("sl_px"))
    if cur_stop is None:
        errs.append("[EXIT_SWITCH] 当前持仓无止损，禁止切换退出模式")
        return errs
    sg = 1 if pos["side"] == "long" else -1
    if sw == "trailing":
        if not DX.ecfg(cfg)["trailing_stop"].get("enabled"):
            errs.append("[EXIT_SWITCH] 移动止损机制未启用（execution.trailing_stop.enabled=false），不能切移动止损")
        plan = _num(call.switch_take_profit) or _num(pos.get("tp_px"))
        if plan is None:
            errs.append("[EXIT_SWITCH] 切移动止损须给 switch_take_profit 作计划止盈（原仓位无固定止盈可沿用）")
        elif sg * (plan - last) <= 0:
            errs.append(f"[EXIT_SWITCH] 计划止盈 {plan:g} 不在现价 {last:g} 盈利一侧")
        if float(mk.get("atr14") or 0) <= 0:
            errs.append("[EXIT_SWITCH] 本场 ATR14 缺失，无法为移动止损棘轮定基准，不能切换")
    else:   # 切 fixed：止损取生效值（同场给了 new_stop 且已过只收紧校验时按新止损算 RR）
        tp = _num(call.switch_take_profit)
        if tp is None:
            errs.append("[EXIT_SWITCH] 切固定止盈止损必须给 switch_take_profit（新固定止盈）")
        else:
            if sg * (tp - last) <= 0:
                errs.append(f"[EXIT_SWITCH] 新止盈 {tp:g} 不在现价 {last:g} 盈利一侧")
            eff_stop = _num(call.new_stop) or cur_stop
            min_rr = float(sizing.rcfg(cfg).get("min_rr_after_adjust", 1.5))
            rr = sizing.rr_ratio(pos["side"], last, eff_stop, tp)
            if rr is None or rr + 1e-12 < min_rr:
                need = last + sg * min_rr * abs(last - eff_stop)
                errs.append(f"[EXIT_SWITCH] 切固定止盈止损的盈亏比 {('无效' if rr is None else f'{rr:.2f}')} < {min_rr:g}"
                            f"（现价 {last:g}、止损 {eff_stop:g}、新止盈 {tp:g}）；按此止损，新止盈至少 {need:.6g}，"
                            "或改用 reduce/close 处理该仓位")
    return errs


def to_decision(call: OrderToolCall, ctx: dict):
    """把通过校验的工具参数原样映射为现有执行层使用的 ManagerDecision（不改任何数）。"""
    from desk import manager
    a = call.action
    base = dict(risk_scale=float(call.risk_scale if call.risk_scale is not None else 1.0), leverage=float(call.leverage or 1),
                horizon_days=int(min(max(call.horizon_days or 5, 1), 30)), invalidation=call.invalidation,
                rationale=call.rationale, confidence=0.6)
    if a in ("open", "add"):
        d = dict(action="buy" if call.side == "long" else "short", entry=call.entry, stop_loss=call.stop_loss, take_profit=call.take_profit)
    elif a in TRIGGER_ACTS:
        ex = ctx.get("existing") or {}
        d = dict(action="pending", entry_side=call.side, entry_trigger_px=call.trigger_px,
                 entry_condition=call.condition or ex.get("condition"), entry_stop_loss=call.stop_loss,
                 entry_take_profit=call.take_profit, entry_size_pct=float(call.margin_pct) if _num(call.margin_pct) else 1.0,
                 entry_expire_hours=call.expire_hours)
        if call.keep_expiry and a in ("keep_pending", "replace_pending"):
            # keep_pending：不改到期（apply_tm_expiry 收到 None 即不动）；replace_pending：新单沿用原到期时刻（执行时按剩余小时重算）
            d["entry_expire_hours"] = None if a == "keep_pending" else remaining_hours(ex.get("expires"))
    elif a == "close":
        d = dict(action="sell")
    elif a == "reduce":
        d = dict(action="reduce", reduce_fraction=call.reduce_fraction, new_stop=call.new_stop, new_tp=call.new_tp,
                 exit_mode_switch=call.exit_mode_switch, switch_take_profit=call.switch_take_profit)
    else:   # hold / cancel_pending
        d = dict(action="hold", new_stop=call.new_stop, new_tp=call.new_tp,
                 exit_mode_switch=call.exit_mode_switch, switch_take_profit=call.switch_take_profit)
        if a == "cancel_pending":
            base["confidence"] = 0.0   # 明确否决 → 走现有否决路径撤单
    dec = manager.ManagerDecision(**{**base, **d})
    dec._order_tool = {"action": a, "margin_pct": _num(call.margin_pct), "call": call.model_dump(),
                       "keep_expiry_at": (ctx.get("existing") or {}).get("expires") if call.keep_expiry and a in ("keep_pending", "replace_pending") else None}
    if ctx.get("_trailing_exit"):   # 移动止损退出（validate §3.6 已判定资格）：执行层据此不挂固定止盈
        dec._trailing_exit = dict(ctx["_trailing_exit"])
    if ctx.get("_breakeven_open"):   # 保本锁资格（validate §3.6b 已判定）：执行层据此把冻结 R 写进持仓/挂单登记
        dec._breakeven_open = dict(ctx["_breakeven_open"])
    if ctx.get("_gate_notes"):   # 门收敛留痕（validate §3.5 让位 / §3.7 周线咨询 / §3.8 突破保底）：执行层记入决策记录
        dec._gate_notes = list(ctx["_gate_notes"])
    return dec


def instructions(ctx: dict, cfg=None) -> str:
    ex, pos = ctx.get("existing"), ctx.get("pos")
    lines = ["", "## Order tool (the tool parameters govern; the code does not parse your rationale text)",
             "OUTPUT ORDER (mandatory): emit the order-tool call FIRST, before any analysis prose. The tool call is the deliverable: "
             "if a long analysis comes first, the response can hit the output limit and be cut off before the tool call is emitted, "
             "and the decision is then lost entirely (recorded as no conclusion). Put your reasoning in the tool call's rationale field; "
             "any prose after the call must be short.",
             "After the discussion, call the order tool once with the fixed OrderToolCall parameters. The code checks only required fields and hard guardrails; "
             "it never changes your levels, size, or keep/re-hang decision. On failure it returns reasons and allowed ranges: fix and call again on the spot "
             f"(max {TOOL_MAX_ATTEMPTS} attempts; still failing = no conclusion, no order).",
             f"Weighted-consensus direction: {ctx.get('consensus_side') or 'none'} (you cannot flip it; order in this direction or veto).",
             "Required: open/add -> side, entry, stop_loss, take_profit; pending/replace_pending -> side, trigger_px, condition, stop_loss, "
             "take_profit, expire_hours; keep_pending -> side, trigger_px (the existing order's trigger), stop_loss, take_profit, expire_hours; "
             "reduce -> reduce_fraction; every action needs invalidation and rationale.",
             "margin_pct optional: if given, size follows it (hard-guardrail caps only; excess rejected with the cap stated); if omitted, size = per-trade risk x risk_scale.",
             "expire_hours counts from placement: pending/replace_pending from this new placement; keep_pending from the existing order's ORIGINAL placement time (not from now). "
             "To keep the original expiry, set keep_expiry=true on keep_pending/replace_pending (expire_hours then ignored).",
             "keep_pending keeps the original size: size fields (risk_scale, margin_pct) have no effect; do not fill them (filled values are ignored and noted in the receipt).",
             "Intent written in reason/rationale is never executed; actions must go through the action field (e.g. reduce, or changing new_tp). "
             "No to-dos like 'partial take-profit (handle separately)' or 'adjust later' in the rationale: there is no follow-up execution mechanism.",
             "A passed pre-check executes immediately, no confirmation back to you; a rejection returns this call's contracts, notional, margin, stop-loss amount and % of equity with the reasons.",
             "Stop placement: set the stop at the structural invalidation level — beyond the swing/structure level whose break proves the idea wrong — "
             "not at a formula distance from entry. If that structural level lies farther than the 12% hard cap from entry, do NOT compress the stop "
             "into the noise band to fit the cap: veto the trade instead, or shrink the size so the structural stop fits the risk budget. "
             "A stop compressed inside the noise band gets swept by ordinary fluctuation; that is a placement error, not prudence.",
             "Entry placement: choose the entry level by structure the way you choose the stop. Where the entry sits inside the 4H swing range "
             "(for a short: distance to the swing high; for a long: distance to the swing low) is a first-order decision, not a footnote. "
             "The near-price band is reference data, not a default answer: if you enter inside the swing range, the rationale must state why "
             "this location itself is worth taking (e.g., genuine momentum continuation, or the structural level coincides with spot) — "
             "a smaller risk_scale does not repair a poor location and is not by itself a justification. If the location cannot be justified, "
             "move the trigger to the structural level or do not trade; waiting and missing the move is an acceptable outcome.",
             "Pre-trade checklist (write all four into the rationale of any open/add/pending/replace_pending; "
             "2026-12-11): (1) the invalidation level — the structure whose break proves the idea wrong, with its price; "
             "(2) the stop buffer beyond that level, stated in ATR14 multiples; (3) why that buffer survives ordinary "
             "fluctuation until the next session — this desk decides twice a day and nobody manages the position in "
             "between, so the stop must withstand hours of unattended noise over a multi-day horizon, not minutes; "
             "check the prior swing level and the last-3d extremes in the feature block: a stop sitting inside a "
             "recently visited zone (e.g. below a prior swing high for a short) will be swept by a routine retest even "
             "when the idea is right; (4) why this size — risk-based sizing makes size grow as the stop tightens, but "
             "that arithmetic assumes being stopped means being wrong; a stop inside the noise band is hit far more "
             "often, so tight-stop size must be discounted for sweep probability, not taken at face value. "
             "Principles: stop distance is set by volatility and structure, never by the size you want; if the "
             "invalidation level is too far for the risk budget, shrink or skip — never pull the stop inside the noise "
             "to make the size work; sizing amplifies whatever system it is attached to, including its mistakes."]
    lines += baseline_lines(cfg, ctx)
    if ex:
        lines.append(f"Existing conditional order for this coin: {ex.get('algoId')} {ex.get('side')} trigger {ex.get('trigger_px')} stop {ex.get('stop_loss')} "
                     f"take-profit {ex.get('take_profit')} {ex.get('sz')} contracts, placed {ex.get('created') or 'n/a'}, expires {ex.get('expires')} "
                     f"(keep_pending's expire_hours counts from the original placement). You must explicitly choose keep_pending / replace_pending / cancel_pending (or close/reduce).")
    if pos:
        lines.append(f"Existing position in this coin: {pos.get('side')} avg {pos.get('avg_px')} stop {pos.get('sl_px')} take-profit {pos.get('tp_px')}; "
                     "the stop only tightens; same-direction adds use add (market) or pending (conditional add).")
        lines.append("Pyramiding is explicitly allowed: when this existing position is in profit and the trend case strengthens, you may add ONCE "
                     "in the same direction (add at market, or pending as a conditional add) — the usual hard guardrails apply to the combined "
                     "position (margin, total notional, per-trade risk, a stop on the add leg). It is an option, never an obligation.")
        _mode = None
        try:
            from desk import demo_exec as _DX2
            _meta = (_DX2.reg().get("positions") or {}).get(ctx["inst"]) or {}
            _mode = "trailing" if _meta.get("exit_mode") == "trailing" else "fixed"
        except Exception:
            _mode = None
        if _mode:
            lines.append(f"This position's exit mode is currently {'TRAILING (no fixed take-profit order on the exchange; a code ratchet trails the stop)' if _mode == 'trailing' else 'FIXED take-profit/stop-loss'}. "
                         "On hold/reduce you may switch it in place with exit_mode_switch ('trailing' or 'fixed') — this is your own judgment call "
                         "(the regime judgment is one input, not a rule: no stage obliges or forbids a switch). A switch never closes or reopens the position "
                         "and the stop stays exactly where it is — it never loosens. Switching to fixed requires switch_take_profit with RR>=1.5 measured "
                         "from spot and the current stop; switching to trailing takes switch_take_profit as the plan take-profit behind the activation line "
                         "(omit it to reuse the current fixed take-profit as the plan). Do not combine a switch with new_tp; you may combine it with a tightening new_stop.")
    tr = ctx.get("trend") or {}
    if tr.get("enabled"):
        _tcfg = tr.get("cfg") or {}
        _na = float(_tcfg.get("near_atr", 0.3))
        _dist_block = _tcfg.get("dist_mode", "advisory") == "block"
        if _dist_block:
            lines.append(f"In a trend session (per the 'Regime judgment (LLM)' section), follow the trend execution rules: open or a near-price pending; near-price means trigger within <={_na:g}xATR14 of spot.")
            lines.append(f"In a trend session, a pending trigger farther than {_na:g}xATR14 from spot will be rejected with the allowed range: move it closer and retry; do not switch to hold to bypass. "
                         "Exception: when the band edge conflicts with the 4H swing bound, the band extends to the swing level (H4 takes precedence over the near-price band).")
        else:
            lines.append(f"In a trend session (per the 'Regime judgment (LLM)' section), the near-price band is ADVISORY reference only ([TREND_DIST]): "
                         f"near-price means trigger within <={_na:g}xATR14 of spot, but a farther trigger will NOT be rejected — entry distance is your decision; "
                         "if you place beyond the band, note the distance in the rationale.")
        if tr.get("active"):
            _j = tr.get("judge") or {}
            _atr, _last = float(ctx["mk"].get("atr14") or 0), float(ctx["mk"]["last"])
            _cap = _na * _atr
            _range_label = "allowed near-price trigger range" if _dist_block else "reference near-price band (advisory)"
            lines.append(f"Regime judgment for this coin (LLM): {'short' if tr.get('side') == 'short' else 'long'} trend active "
                         f"(strength {_j.get('strength')}, stage {_j.get('stage')}), late-exhaustion downgrade={'yes' if tr.get('downgrade') else 'no'}; spot {_last:g}, "
                         f"{_range_label} {_last - _cap:.6g}~{_last + _cap:.6g}.")
        elif tr.get("failed"):
            lines.append("Regime judgment failed for this coin: trend rules NOT active; use the regular rules.")
        _wk = tr.get("weekly") or {}
        if _wk.get("enabled") and _wk.get("direction") in ("long", "short"):
            if _wk.get("mode") == "block":
                lines.append(f"Weekly direction filter (code, from completed weekly closes): weekly direction is {_wk['direction']}; "
                             "open/pending/replace_pending against it will be rejected ([WEEKLY_DIR]); "
                             "if consensus opposes the weekly direction, hold and say 'weekly filter' in the rationale; do not try to order.")
            else:
                lines.append(f"Weekly direction filter (code, from completed weekly closes; [WEEKLY_DIR] is ADVISORY only): weekly direction is {_wk['direction']}; "
                             "open/pending/replace_pending against it will NOT be rejected; treat it as one input, "
                             "and if you order against it, note the weekly direction in the rationale.")
        _h4 = tr.get("h4") or {}
        if _h4.get("enabled"):
            if _h4.get("mode", "advisory") == "block":
                _parts = []
                if _h4.get("swing_high") is not None:
                    _parts.append(f"short triggers must be >= latest confirmed 4H swing high {float(_h4['swing_high']):g}")
                if _h4.get("swing_low") is not None:
                    _parts.append(f"long triggers must be <= latest confirmed 4H swing low {float(_h4['swing_low']):g}")
                if _parts:
                    lines.append("4H entry structure (code, closed 4H bars): " + "; ".join(_parts) +
                                 "; non-conforming open/pending/replace_pending will be rejected ([H4_STRUCT]); "
                                 "a trigger exactly at the swing level passes. Market opens are checked against the same constraint at spot. "
                                 "Breakout failsafe: if spot has already crossed the 20-day extreme in your order's direction "
                                 "(short: spot <= 20-day low; long: spot >= 20-day high), the gate does not block ([H4_BREAKOUT_PASS]).")
            else:
                _parts = []
                if _h4.get("swing_high") is not None:
                    _parts.append(f"latest confirmed 4H swing high {float(_h4['swing_high']):g}")
                if _h4.get("swing_low") is not None:
                    _parts.append(f"latest confirmed 4H swing low {float(_h4['swing_low']):g}")
                if _parts:
                    lines.append("4H entry structure (code, closed 4H bars; [H4_STRUCT] is ADVISORY only): " + "; ".join(_parts) +
                                 "; entry levels are your decision — an open/pending/replace_pending inside the swing will NOT be rejected; "
                                 "treat the swing levels as one input, and if you enter inside the swing, note the 4H structure in the rationale.")
    if cfg is not None and tr.get("enabled"):
        try:
            from desk import demo_exec as _DX
            if _DX.ecfg(cfg)["trailing_stop"].get("enabled"):
                lines.append("Exit mode of a NEW position (code-decided at entry, not yours to choose): when this session's regime judgment is active and the stage is not late_exhaustion, "
                             "your NEW position (a fresh open while this coin has NO position) exits by trailing stop, no fixed take-profit order; "
                             "your take_profit serves only as the trailing activation-line reference (the RR>=1.5 check is record-only for trailing exits: "
                             "a plan take-profit below RR 1.5 is noted, never rejected), so give a sensible plan level as usual; "
                             "late_exhaustion or no trend keeps the fixed take-profit. "
                             "Conditional ADD orders placed while this coin has a position do NOT use the trailing stop: fixed take-profit, really on the exchange; "
                             "never describe an add-on order as trailing-stop in your rationale.")
            if _DX.ecfg(cfg)["breakeven_lock"].get("enabled"):
                lines.append("Breakeven lock (code-decided, not yours to choose): when your NEW position keeps the fixed take-profit "
                             "(a fresh open while this coin has NO position; not late_exhaustion, not a conditional add, not a trailing-stop position), "
                             f"the watch script moves its stop to the entry price once unrealized profit reaches "
                             f"{float(_DX.ecfg(cfg)['breakeven_lock'].get('trigger_r', 1.5)):g}R (the ORIGINAL stop distance, "
                             "frozen at placement). It only ever tightens, never loosens, and your take-profit stays as placed.")
        except Exception:
            pass
    return "\n".join(lines)


def baseline_lines(cfg, ctx) -> list[str]:
    """按风险定仓的心算口径 + 本币当前基准张数示例（risk_scale=1/0.5，止损距离 2%/4%，含硬上限削减）。取不到数据只给公式。"""
    out = ["Sizing basis: contracts come from risk_scale x the 1.0% per-trade risk base (stops wider than 8% from entry: risk budget x0.75) — do the mental math on this. Base risk amount = equity x 1.0% x consensus-strength scaling x drawdown scaling; "
           "notional = risk amount x risk_scale / (stop distance % + 0.2% cost buffer); contracts = notional / entry price / contract face value; then clipped by hard caps (per-trade margin, in-flight risk, etc.)."]
    if not cfg:
        return out
    try:
        from types import SimpleNamespace
        from desk import manager, demo_exec as DX, okx_demo as X
        inst, mk, bk, cs = ctx["inst"], ctx["mk"], ctx["bk"], ctx.get("consensus_side")
        px = float(mk["last"])
        sg = 1 if cs != "short" else -1
        demo = DX.is_demo(cfg)
        ex = []
        for d in (0.02, 0.04):
            agg = {"side": cs or "long", "entry_px": px, "stop_loss": px * (1 - sg * d), "S": ctx.get("S") or 0.0}
            for rs in (1.0, 0.5):
                r = manager.demo_size(cfg, agg, mk, bk, SimpleNamespace(risk_scale=rs, leverage=1.0), inst)
                if not r.get("ok"):
                    continue
                n = float(r["notional"])
                q = f"{X.contracts(inst, n / px)} contracts" if demo else f"{n / px:.6g} coins"
                ex.append(f"stop distance {d:.0%}, risk_scale {rs:g} -> {q} (notional {n:,.0f} USDT, stop loss approx {n * d:,.0f} USDT)")
                if rs == 1.0:
                    base = r.get("risk_usd")
        if ex:
            out.append(f"Current baseline for this coin (entry {px:g}, base risk amount approx {float(base):,.0f} USDT): " + "; ".join(ex) + ".")
    except Exception:
        pass
    return out


INTENT_KEYWORDS = ("部分止盈", "另行处理", "回头再", "稍后再", "之后再", "择机", "考虑减仓", "考虑加仓", "考虑止盈")


def untriggered_intents(text: str | None) -> list[str]:
    """理由文字里疑似未落地的操作意图（简单关键词，只做提示，不做任何动作）。"""
    t = text or ""
    return [k for k in INTENT_KEYWORDS if k in t]


KEEP_IGNORED_NOTE = "保留挂单不改张数，已忽略"
SIZE_FIELDS = {"margin_pct": None, "risk_scale": 1.0}


def keep_ignored_fields(call: OrderToolCall) -> dict:
    """keep_pending 时带了张数字段（非默认值）→ 返回 {字段: 原值}；不拒绝，只在记录里忽略。"""
    if call.action != "keep_pending":
        return {}
    out = {}
    for k, dflt in SIZE_FIELDS.items():
        v = getattr(call, k)
        if v is not None and (dflt is None or float(v) != float(dflt)):
            out[k] = v
    return out


def strip_keep_size_fields(call: OrderToolCall) -> tuple[OrderToolCall, dict]:
    ign = keep_ignored_fields(call)
    return (call.model_copy(update={k: SIZE_FIELDS[k] for k in ign}) if ign else call), ign


_PARSE_EMPTY_MARKERS = ("工具调用输出为空", "OutputParserException", "JSONDecodeError")


def _parse_empty_attempt(h: dict) -> bool:
    """这一轮失败是不是「解析为空/截断类」：没有解析出参数（call=None），且原因命中空输出/解析异常标记。
    参数校验失败的轮次 call 是 dict，永远不算——其重试话术维持原样。"""
    if h.get("call") is not None:
        return False
    return any(m in e for e in (h.get("errors") or []) for m in _PARSE_EMPTY_MARKERS)


def retry_prompt(prompt: str, history: list) -> str:
    if not history:
        return prompt
    parts = [prompt, "", "## Your previous tool call was rejected — fix the parameters and call again"]
    for i, h in enumerate(history, 1):
        parts.append(f"Attempt {i} parameters: {json.dumps(h['call'], ensure_ascii=False) if h.get('call') else '(unparseable)'}")
        parts.append("Rejection reasons: " + "; ".join(h["errors"]))
    if any(_parse_empty_attempt(h) for h in history):
        # 解析为空/截断类失败（2026-11-22 晚场 SOL 事故：分析写满输出上限、工具调用没发出来）：重试只交表、不写分析。
        parts += ["", "## Retry output format (a previous attempt produced NO parseable tool call — it was empty or cut off)",
                  "This time emit ONLY the order-tool call: the call with its parameters and nothing else — no analysis prose before or after it. "
                  "Keep the rationale inside the tool call to one short sentence. Prose outside the call is discarded anyway and risks cutting the call off again."]
    return "\n".join(parts)


def run(cfg, model, prompt: str, ctx: dict) -> dict:
    """多轮：调用 → 校验 → 拒绝原因返回 → 重试。返回 {"dec", "call", "attempts", "history", "absent_why"}。"""
    history = []
    for n in range(1, TOOL_MAX_ATTEMPTS + 1):
        try:
            out = model.invoke(retry_prompt(prompt, history))
            call = out if isinstance(out, OrderToolCall) else (OrderToolCall(**out) if isinstance(out, dict) and out else None)
            if call is None:
                raise ValueError("工具调用输出为空")
        except Exception as e:
            history.append({"call": None, "errors": [f"[PARSE] 工具参数无法解析（{type(e).__name__}: {str(e)[:160]}）"]})
            continue
        errs = validate(cfg, call, ctx)
        clamp = None
        if errs:
            # [TREND_OVERSOLD] clamp：失败仅由降级 risk_scale 上限引起 → 夹到上限重验，
            # 通过即放行（回执与 _gate_notes 留痕），不再打回让交易经理重试一轮。
            clamped = try_clamp_oversold(call, errs, ctx)
            if clamped is not None and not validate(cfg, clamped, ctx):
                frm = float(call.risk_scale if call.risk_scale is not None else 1.0)
                call = clamped
                clamp = {"gate": "TREND_OVERSOLD", "field": "risk_scale",
                         "from": frm, "to": float(call.risk_scale)}
                ctx.setdefault("_gate_notes", []).append(
                    f"[TREND_OVERSOLD→CLAMP] 末段衰竭降级：risk_scale {frm:g} 超过降级上限 "
                    f"{float(call.risk_scale):g}，已夹到上限放行（clamp，不打回重试）")
                errs = []
        if not errs:
            call, ign = strip_keep_size_fields(call)
            rc = (ctx.get("_sized") or {}).get(call.action)
            note = None
            if ign:
                note = f"{KEEP_IGNORED_NOTE}（{'、'.join(f'{k}={v:g}' for k, v in ign.items())}）"
                rc = {**(rc or {}), "note": note}
            return {"dec": to_decision(call, ctx), "call": call.model_dump(), "attempts": n, "history": history, "absent_why": None,
                    "receipt": rc, "ignored": ign or None, "ignored_note": note, "clamp": clamp}
        history.append({"call": call.model_dump(), "errors": errs})
    last = "；".join(history[-1]["errors"]) if history else "无输出"
    return {"dec": None, "call": history[-1]["call"] if history else None, "attempts": TOOL_MAX_ATTEMPTS, "history": history,
            "absent_why": f"交易经理下单工具 {TOOL_MAX_ATTEMPTS} 次调用均未通过校验（最后原因：{last[:300]}）"}
