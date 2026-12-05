"""OKX 模拟盘已平仓交易 → 复盘用 trade 结构（只读，不下单、不撤单）。

数据源（按可靠性）：
  1) OKX 模拟盘 GET /api/v5/account/positions-history（经 desk.okx_demo，强制 x-simulated-trading: 1，只读）
     —— 开/平均价、张数、已实现盈亏（含手续费/资金费）、开平时间、平仓类型。
  2) 本地模拟盘记录关联 decision_id：state/ledger/demo_orders.json（registry）、demo_events.jsonl
     （trigger_placed/trigger_filled/open_ok/eth_backfill_ok）、state/ledger/entry_limit.json（条件单成交登记，
     triggered_ms 为交易所时刻，平仓后仍保留）、旧纸面账本 trades.csv（含归档，补单仓沿用其 signal_id）、
     demo_ws_events.jsonl（止损/止盈触发）。
  3) 转换结果缓存到 state/ledger/demo_closed.json；API 不可用时用缓存（离线也能复盘已见过的平仓）。
  4) 账单口径校正（2026-12-05 用户决定）：ADL 等平仓在 bills-archive 里没有平仓腿，positions-history
     的 realizedPnl/pnl 是价格差口径、与账单对不上。转换时按每日对账（scripts/reconcile_daily.py）
     同款窗口口径核对 bills：窗口内无平仓腿的条目改按账单口径记账（见 _apply_bills_caliber）。
trade_id = DEMO-<posId>-<cTime>：OKX 会复用 posId（同一 posSide 多次开平），加开仓毫秒时间戳保证稳定唯一。
"""
from __future__ import annotations

import csv
import datetime as _dt

from desk import settings

CACHE = settings.STATE / "ledger" / "demo_closed.json"
ARCHIVE_TRADES = settings.STATE / "archive"
WIN_MS = 180_000           # 本地事件与交易所时间的匹配窗口
TEST_EVENTS = ("test_open", "test_close", "test_market", "test_trigger")
CLOSE_TYPE = {"1": "部分平仓", "2": "平仓", "3": "强平", "4": "部分强平", "5": "自动减仓(ADL)"}


def _ms(s) -> int | None:
    try:
        return int(_dt.datetime.strptime(str(s)[:24].strip(), "%Y-%m-%d %H:%M:%S%z").timestamp() * 1000)
    except ValueError:
        try:
            return int(_dt.datetime.strptime(str(s).strip(), "%Y-%m-%d %H:%M%z").timestamp() * 1000)
        except ValueError:
            return None


def _ts(ms) -> str:
    return _dt.datetime.fromtimestamp(int(ms) / 1000, settings.TZ).strftime("%Y-%m-%d %H:%M:%S%z")


def _near(t, ms, win=WIN_MS) -> bool:
    m = _ms(t)
    return m is not None and abs(m - int(ms)) <= win


def paper_trades() -> list[dict]:
    """本地纸面账本 + 归档账本里的全部交易（只读）。"""
    out = []
    try:
        from desk import ledger
        out += ledger.store.read_trades()
    except Exception:
        pass
    for p in sorted(ARCHIVE_TRADES.glob("paper-ledger-*/journal/trades.csv")) if ARCHIVE_TRADES.exists() else []:
        with p.open(encoding="utf-8") as f:
            out += list(csv.DictReader(f))
    return out


def _f(x, d=None):
    try:
        return float(x)
    except (TypeError, ValueError):
        return d


def link(row: dict, events: list[dict], reg: dict, papers: list[dict], entries=()) -> dict:
    """为一条 positions-history 找本地决策 id / 止损止盈 / 入场理由。返回 {decision_id, sl, tp, reason, source, test}。"""
    inst, c = row["instId"], int(row["cTime"])
    side = "short" if row.get("posSide") == "short" or row.get("direction") == "short" else "long"
    r = {"decision_id": None, "sl": None, "tp": None, "reason": "", "source": "", "test": False, "exit_mode": None,
         "trail_activated": False}
    placed = {str(e.get("algoId")): e for e in events if e.get("event") == "trigger_placed"}
    p = (reg.get("positions") or {}).get(inst) or {}
    if p.get("decision_id") and p.get("side", side) == side and _near(p.get("opened"), c):
        r.update(decision_id=p["decision_id"], source="registry.positions", exit_mode=p.get("exit_mode"))
        tp = placed.get(str(p.get("from_algo")))
        if tp:
            r.update(sl=tp.get("stop_loss"), tp=tp.get("take_profit"), exit_mode=tp.get("exit_mode") or r["exit_mode"])
    if not r["decision_id"]:
        # entry_limit 登记（条件单成交的权威记录，平仓后仍保留）：triggered_ms 是交易所触发时刻，
        # 与 positions-history 的 cTime 同源（实测差 <1s）。registry.opened 与 trigger_fired 事件用的
        # 是 watch 5 分钟轮询的检测时刻，滞后可达 280s+，超过 WIN_MS 就会关联丢失（2026-11-13 SOL、
        # 2026-11-15 ETH 两笔平仓记录因此空白）——故以 entry_limit 为条件单成交的首选回退来源。
        best = None
        for e in entries:
            if e.get("inst") != inst or e.get("result") != "filled" or not e.get("decision_id"):
                continue
            if e.get("side") and e["side"] != side:
                continue
            tm = e.get("triggered_ms")
            if tm is None or abs(int(tm) - c) > WIN_MS:
                continue
            if best is None or abs(int(tm) - c) < abs(int(best["triggered_ms"]) - c):
                best = e
        if best is not None:
            r.update(decision_id=best["decision_id"], sl=best.get("stop_loss"), tp=best.get("take_profit"),
                     exit_mode=best.get("exit_mode"), source=f"entry_limit({best.get('algoId')})")
    for e in events:
        if r["decision_id"] or e.get("inst_id") != inst or not _near(e.get("time"), c):
            continue
        ev = e.get("event")
        if ev in ("trigger_filled", "trigger_fired") and str(e.get("algoId")) in placed:   # R12：新事件名 trigger_fired，旧记录 trigger_filled 兼容
            tp = placed[str(e["algoId"])]
            r.update(decision_id=tp.get("decision_id"), sl=tp.get("stop_loss"), tp=tp.get("take_profit"),
                     exit_mode=tp.get("exit_mode"), source=f"demo_events.trigger_filled({e['algoId']})")
        elif ev == "open_ok" and e.get("decision_id"):
            r.update(decision_id=e["decision_id"], sl=e.get("sl"), tp=e.get("tp"), exit_mode=e.get("exit_mode"),
                     source="demo_events.open_ok")
        elif ev == "eth_backfill_ok" or (ev or "").endswith("backfill_ok"):
            r.update(sl=e.get("sl"), tp=e.get("tp"), source=f"demo_events.{ev}")
            sl = _f(e.get("sl"))
            want = "sell" if side == "short" else "buy"
            cand = [t for t in papers if t.get("inst_id") == inst and t.get("side") == want and t.get("signal_id")
                    and sl is not None and abs((_f(t.get("sl_px"), 0) or 0) - sl) <= max(0.02, sl * 1e-4)]
            if cand:
                t = cand[-1]
                r.update(decision_id=t["signal_id"], reason=t.get("entry_reason", ""),
                         source=f"demo_events.{ev} → 纸面仓 {t['trade_id']}")
    if r.get("exit_mode") == "trailing" and r.get("decision_id"):
        # 是否真正激活过（激活/跟进事件带 decision_id 落在 demo 事件流里）：未激活先触原始止损的仍按「止损」记账
        r["trail_activated"] = any(e.get("event") in ("trailing_activated", "trailing_stop_moved")
                                   and e.get("decision_id") == r["decision_id"] for e in events)
    if r.get("decision_id"):
        # 保本锁是否真正上过锁（breakeven_locked 事件带 decision_id）：出场价≈入场价时记账为「保本锁」
        r["breakeven_locked"] = any(e.get("event") == "breakeven_locked"
                                    and e.get("decision_id") == r["decision_id"] for e in events)
    if not r["decision_id"]:
        r["test"] = any(e.get("event") in TEST_EVENTS and e.get("inst_id") == inst and
                        (_near(e.get("time"), c, 60_000) or _near(e.get("time"), row.get("uTime") or c, 60_000))
                        for e in events)
    return r


def _exit_reason(row, sl, tp, ws_events, exit_mode=None, breakeven=False) -> str:
    typ = str(row.get("type") or "")
    if typ in ("3", "4", "5"):
        return CLOSE_TYPE[typ]
    px, u = _f(row.get("closeAvgPx")), int(row.get("uTime") or 0)
    entry = _f(row.get("openAvgPx"))
    at_entry = bool(px and entry and abs(px - entry) / px <= 0.003)   # 出场价≈入场价（保本锁出场口径）
    for e in ws_events:
        if e.get("inst_id") == row["instId"] and e.get("kind") in ("stop_loss", "take_profit") and _near(e.get("time"), u, 120_000):
            if e["kind"] == "stop_loss":
                if breakeven and at_entry:
                    return "保本锁"   # 保本锁仓位的入场价止损事件单独标注（不算止损笔数）
                return "移动止损" if exit_mode == "trailing" else "止损"   # 移动止损仓位的止损事件单独标注
            return "止盈"
    if breakeven and at_entry:
        return "保本锁"
    if px and sl and abs(px - float(sl)) / px <= 0.003:
        return "止损"
    if px and tp and abs(px - float(tp)) / px <= 0.003:
        return "止盈"
    return CLOSE_TYPE.get(typ, "平仓")


def to_trade(row: dict, info: dict, ct_val: float, ws_events=()) -> dict:
    side = "short" if row.get("posSide") == "short" or row.get("direction") == "short" else "long"
    contracts = _f(row.get("closeTotalPos")) or _f(row.get("openMaxPos"), 0)
    qty = contracts * ct_val
    entry, exit_ = _f(row.get("openAvgPx"), 0), _f(row.get("closeAvgPx"), 0)
    lev = _f(row.get("lever"), 1) or 1
    margin = entry * qty / lev
    pnl = _f(row.get("realizedPnl"), 0)
    fee = -(_f(row.get("fee"), 0) or 0)
    return {"trade_id": f"DEMO-{row['posId']}-{row['cTime']}", "status": "closed", "mode": "okx_demo", "venue": "okx_demo",
            "inst_id": row["instId"], "inst_type": "SWAP", "side": "sell" if side == "short" else "buy", "pos_side": side,
            "sz": f"{qty:.8g}", "contracts": f"{contracts:g}", "notional_usd": f"{entry * qty:.6f}", "leverage": lev,
            "entry_time": _ts(row["cTime"]), "entry_px": f"{entry:g}",
            "sl_px": "" if info.get("sl") in (None, "") else f"{float(info['sl']):g}",
            "tp_px": "" if info.get("tp") in (None, "") else f"{float(info['tp']):g}",
            "exit_time": _ts(row["uTime"]), "exit_px": f"{exit_:g}",
            "exit_reason": _exit_reason(row, _f(info.get("sl")), _f(info.get("tp")), ws_events,
                                        "trailing" if (info.get("exit_mode") == "trailing" and info.get("trail_activated")) else None,
                                        breakeven=bool(info.get("breakeven_locked"))),
            "fee_usd": f"{fee:.6f}", "funding_usd": row.get("fundingFee") or "0", "gross_pnl_usd": row.get("pnl") or "",
            "pnl_usd": f"{pnl:.6f}", "pnl_pct": f"{pnl / margin * 100:.4f}" if margin else "0",
            "signal_id": info.get("decision_id") or "", "decision_id": info.get("decision_id") or "",
            "entry_reason": info.get("reason", ""), "link_source": info.get("source", ""),
            "pos_id": row["posId"], "close_type": row.get("type")}


def _api_rows() -> list[dict]:
    from desk import okx_demo as X
    from desk import demo_exec
    return demo_exec.positions_history()   # R5：翻页取全


# ------------------------------------------------------------------ 账单口径校正（2026-12-05 用户决定）
# 背景：2026-12-04 BTC 空单被 ADL 平仓，bills-archive 里该仓窗口只有资金费与开仓手续费
# （合计 -7.80）、没有平仓腿——ADL 的已实现盈亏在账单侧不落袋；而 positions-history 按价格差
# 记了 +111.93，每晚对账因此差 -119.73。用户定：这类「账单无平仓腿」的平仓，账本按账单口径记。
# 判定与金额一律与 scripts/reconcile_daily.py 同款：窗口 = 同币种、开仓 < ts <= 平仓 + 120s
# （开仓手续费窗口下限放宽 120s）；平仓腿 = type=2 且 subType∈{5,6}；资金费 = type=8 取 pnl；
# 开仓成交 = type=2 且 subType∈{3,4} 只取 fee。
# fail-soft：账单取不到、或账单归档未覆盖该仓开仓时刻（保留期外）→ 保持原值，等下次重建再校，
# 绝不中断转换、绝不把缓存搞坏。
BILLS_BEGIN_MS = int(_dt.datetime(2026, 10, 19, tzinfo=_dt.timezone.utc).timestamp() * 1000)  # 与对账脚本回溯起点一致
BILLS_SLACK_MS = 120_000    # 与对账脚本 SLACK_MS 一致
_BILLS_UNSET = object()     # closed_trades 的 bills 参数哨兵：未传 ≠ 显式传 None（不校正）


def _api_bills() -> list[dict] | None:
    """bills-archive 全量翻页（与 reconcile_daily.fetch_bills 同口径：before 向后翻、billId 去重、
    50011 退避重试）。任何失败/不完整 → 返回 None（本场不校正，保持原口径）。"""
    import time
    from desk import okx_demo as X
    try:
        out, seen, before = [], set(), None
        for _ in range(60):
            kw = {"instType": "SWAP", "begin": str(BILLS_BEGIN_MS), "limit": "100"}
            if before:
                kw["before"] = before
            page = None
            for attempt in range(4):
                try:
                    page = X.get("/api/v5/account/bills-archive", **kw).get("data") or []
                    break
                except Exception as e:
                    if "50011" not in str(e) or attempt == 3:
                        raise
                    time.sleep(2 ** attempt)
            time.sleep(0.25)
            new = [b for b in page if b.get("billId") not in seen]
            for b in new:
                seen.add(b["billId"])
            out.extend(new)
            if len(page) < 100 or not new:
                break
            before = page[0]["billId"]
        return out
    except Exception:
        return None


def _bills_windows(bills: list[dict]):
    """账单拆三类（与对账脚本 bills_side 同口径）：平仓腿只记 (inst, ts) 判存在，
    资金费记金额、开仓成交记手续费；used 标记供逐仓消费（与对账脚本同序归属）。"""
    legs, funding, opens = [], [], []
    for b in bills:
        typ, sub = str(b.get("type")), str(b.get("subType"))
        try:
            ts = int(b["ts"])
        except (KeyError, TypeError, ValueError):
            continue
        if typ == "2" and sub in ("5", "6"):
            legs.append({"inst": b["instId"], "ts": ts, "used": False})
        elif typ == "2" and sub in ("3", "4"):
            opens.append({"inst": b["instId"], "ts": ts, "fee": _f(b.get("fee"), 0) or 0, "used": False})
        elif typ == "8":
            funding.append({"inst": b["instId"], "ts": ts, "amt": _f(b.get("pnl"), 0) or 0, "used": False})
    return legs, funding, opens


def _apply_bills_caliber(trades: list[dict], bills: list[dict]) -> None:
    """就地校正一批新转换的 trade：窗口内无平仓腿 → gross 记 0、pnl 记窗口账单合计
    （资金费 + 开仓手续费），原始计算值保留在 bills_caliber_adjustment 审计字段。
    按平仓时间升序逐仓消费账单（与对账脚本同序，避免重叠窗口重复归属）。"""
    if not bills:
        return
    try:
        oldest = min(int(b["ts"]) for b in bills)
    except (KeyError, TypeError, ValueError):
        return
    legs, funding, opens = _bills_windows(bills)
    for t in sorted(trades, key=lambda x: x["exit_time"]):
        c_ms = int(t["trade_id"].rsplit("-", 1)[-1])
        u_ms = _ms(t["exit_time"]) or 0
        if not u_ms or oldest > c_ms:
            continue          # 账单归档未覆盖该仓窗口（保留期外/数据不全）→ 保持原值
        inst = t["inst_id"]
        w_legs = [g for g in legs if not g["used"] and g["inst"] == inst
                  and c_ms < g["ts"] <= u_ms + BILLS_SLACK_MS]
        w_fund = [f for f in funding if not f["used"] and f["inst"] == inst
                  and c_ms < f["ts"] <= u_ms + BILLS_SLACK_MS]
        w_open = [o for o in opens if not o["used"] and o["inst"] == inst
                  and c_ms - BILLS_SLACK_MS < o["ts"] <= u_ms + BILLS_SLACK_MS]
        for g in w_legs + w_fund + w_open:
            g["used"] = True
        if w_legs:
            continue          # 有平仓腿：正常平仓，positions-history 口径与账单一致，不动
        total = sum(f["amt"] for f in w_fund) + sum(o["fee"] for o in w_open)
        margin = (_f(t["notional_usd"], 0) or 0) / (_f(t["leverage"], 1) or 1)
        t["bills_caliber_adjustment"] = {"orig_gross_pnl_usd": _f(t["gross_pnl_usd"]),
                                         "orig_pnl_usd": _f(t["pnl_usd"]),
                                         "bills_window_total_usd": round(total, 6),
                                         "reason": "no_close_leg_in_bills_window"}
        t["gross_pnl_usd"] = "0"
        t["pnl_usd"] = f"{total:.6f}"
        t["pnl_pct"] = f"{total / margin * 100:.4f}" if margin else "0"


def _ct_val(inst, cache) -> float:
    if inst in cache:
        return cache[inst]
    from desk import okx_demo as X
    cache[inst] = float(X.instrument(inst)["ctVal"])
    return cache[inst]


def drop_excluded(cache: dict) -> dict:
    """清掉缓存里已排除的交易（排除清单生效前已写入的行，下次同步时不再出现）。"""
    from desk import excluded_trades
    return {k: v for k, v in cache.items() if not excluded_trades.is_excluded(k)}


def closed_trades(rows: list[dict] | None = None, ct_vals: dict | None = None, use_cache=True,
                  bills=_BILLS_UNSET) -> list[dict]:
    """模拟盘已平仓交易（不含冒烟测试单）。rows=None 时只读调用 OKX 模拟盘；失败则退回缓存。
    bills：账单口径校正用的 bills-archive 原始行；未传时仅在 rows 走 API 现拉路径时顺带拉取
    （显式传 rows 的离线/测试路径不碰网络），拉不到（None）则本场不校正、保持原口径。"""
    from desk import demo_exec, okx_demo as X
    from desk import excluded_trades
    cache = settings.read_json(CACHE, {}) if use_cache else {}
    fetched = rows is None
    if fetched:
        try:
            rows = _api_rows()
        except Exception:
            return sorted(drop_excluded(cache).values(), key=lambda t: t["exit_time"])
    events = settings.read_jsonl(X.EVENTS)
    ws = settings.read_jsonl(settings.STATE / "ledger" / "demo_ws_events.jsonl")
    el = settings.read_json(settings.STATE / "ledger" / "entry_limit.json", {})
    entries = list(((el or {}).get("entries") or {}).values())
    reg, papers, cts = demo_exec.reg(), paper_trades(), dict(ct_vals or {})
    batch = []
    for row in rows:
        if str(row.get("type")) in ("1", "4") or not row.get("uTime"):
            continue          # 部分平仓：等全部平掉后作为一笔复盘
        info = link(row, events, reg, papers, entries)
        if info["test"]:
            continue
        t = to_trade(row, info, _ct_val(row["instId"], cts), ws)
        if excluded_trades.is_excluded(t["trade_id"]):
            continue          # 用户排除的交易：不进缓存、不复盘、不记账
        cache[t["trade_id"]] = t
        batch.append(t)
    if bills is _BILLS_UNSET:
        bills = _api_bills() if fetched else None
    if bills:
        _apply_bills_caliber(batch, bills)
    cache = drop_excluded(cache)
    if use_cache:
        settings.write_json(CACHE, cache)
    return sorted(cache.values(), key=lambda t: t["exit_time"])


def review_candidates(cfg, reviewed: set, demo: bool) -> list[dict]:
    """待复盘：本地纸面账本 closed（旧 BTC/ETH 纸面仓仍可能平仓）+ 模拟盘平仓，按 trade_id 去重。"""
    from desk import excluded_trades, ledger
    out, seen = [], set(reviewed)
    pool = [t for t in ledger.store.read_trades() if t["status"] == "closed"]
    if demo:
        pool += closed_trades()
    for t in pool:
        if t["trade_id"] not in seen and not excluded_trades.is_excluded(t["trade_id"]):
            seen.add(t["trade_id"]); out.append(t)
    return out
