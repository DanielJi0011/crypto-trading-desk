#!/usr/bin/env python3
"""每日对账（只读）：OKX 账单 bills-archive vs 本地账本 demo_closed.json。

用户 2026-11-22 批准建立。严格只读：只调用 OKX 只读 GET 接口、只读本地
文件；绝不写账本、绝不下单、绝不改任何交易台状态文件。

为什么以 bills 为交易所侧数据源：positions-history 对合并仓是全生命周期
一笔口径，看不见腿级平仓；bills 能看见每一腿的落袋（例：2026-11-20 夜
ETH 老腿部分平仓 billId 4116645265050120193，+206.2756）。

对账口径：
- 账单侧平仓腿：type=2 且 subType∈{5,6}（平多/平空）的成交账单，按 ordId
  合并同一单的多次成交（一腿可能多笔成交），金额取 pnl+fee；资金费账单
  （type=8，金额在 pnl 字段）按持仓窗口（同币种、开仓<ts<=平仓）归入对应
  仓位。注意 positions-history 的 realizedPnl 连开仓手续费一起扣：账单侧
  还须把窗口内的开仓成交（subType∈{3,4}，含合并仓的加仓腿）手续费一并
  计入，才能与账本 pnl_usd 对齐（2026-11-22 首次试跑实证：不计开仓费时
  每条系统性高出恰为该仓开仓费）。
- 账本侧：demo_closed.json 条目，沿用 desk 既有过滤规则——
  excluded_trades 排除清单（被用户排除的外部交易）与 demo_trades 的测试单
  判定（demo_events 中 TEST_EVENTS 在开/平仓 60 秒内出现）；不新造排除。
- 合并仓在账本是 1 条、在 bills 是多腿（一到多个 ordId 组）：同一持仓
  窗口内的账单腿合计与账本条目对得上即为正常，不算笔数差。
- 部分减仓（仓位未全平时的减仓腿）：减仓腿落在未平仓位的存续期内，
  不进 demo_closed.json（全平时才由 tm_ledger 合并入账），故单列认定——
  账单腿的 ordId 在 demo_ws_events 中有 reduceOnly=true 的成交记录、且
  该币种在 demo_orders 中有未平仓位、且腿时间不早于该仓开仓，三条同时
  满足才认定为已识别的部分减仓腿；金额单列展示、不计入已实现总额
  （用户 2026-11-30 批准扩展此口径）。仓位全平后，该仓窗口会把减仓腿
  一并吞入，走既有合并仓口径。
- 判定不一致：① 总额差超过容差；② 任一账本条目在窗口内对不上账单；
  ③ 有账单平仓腿落在任何已知仓位窗口之外（真实/测试/被排除仓位窗口）、且不是可认定的部分减仓腿。
  未归入任何已平仓窗口的资金费（当前未平仓持仓的资金费等）只单列展示，
  不判不一致。

注意：bills-archive 仅保留有限历史（约 3 个月），本脚本回溯至 2026-10-19；
若台子历史超出归档保留期，需改为增量对账口径。

输出：stdout 一行 JSON。退出码 0=一致，2=不一致，1=读取/运行失败。
"""
from __future__ import annotations

import datetime as _dt
import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

BEGIN_MS = int(_dt.datetime(2026, 10, 19, tzinfo=_dt.timezone.utc).timestamp() * 1000)
TOTAL_TOL = 0.02    # 总额容差 USDT（账单分腿多位小数 vs 账本 6 位小数舍入）
ENTRY_TOL = 0.05    # 单条容差 USDT
SLACK_MS = 120_000  # 窗口归属时间余量（平仓成交/资金费结算与 uTime 的秒级差）


def _load_demo_env() -> None:
    """okx_demo 只从环境变量读 OKX_DEMO_*；未设置时从 state/secrets.env 补载（只补 DEMO 键，绝不打印值）。"""
    keys = ("OKX_DEMO_API_KEY", "OKX_DEMO_SECRET_KEY", "OKX_DEMO_PASSPHRASE")
    if all(os.environ.get(k) for k in keys):
        return
    p = Path(__file__).resolve().parent.parent / "state" / "secrets.env"
    for line in p.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line.startswith("OKX_DEMO_") and "=" in line:
            k, v = line.split("=", 1)
            os.environ.setdefault(k.strip(), v.strip().strip().strip('"').strip("'"))


def fetch_bills() -> list[dict]:
    """bills-archive 全量翻页（实测分页：before=本页首条 billId 向后翻；按 billId 去重）。

    页间加延时、遇 50011 限流退避重试——只读请求，但 OKX 对账单接口有频率上限。"""
    import time
    from desk import okx_demo as X
    out, seen, before = [], set(), None
    for _ in range(60):
        kw = {"instType": "SWAP", "begin": str(BEGIN_MS), "limit": "100"}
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


def bills_side(bills: list[dict]):
    """账单拆解：平仓腿（按 ordId 合并成交）+ 开仓成交（只取手续费）+ 资金费条目。"""
    groups: dict[str, dict] = {}
    opens: list[dict] = []
    funding: list[dict] = []
    for b in bills:
        typ, sub = str(b.get("type")), str(b.get("subType"))
        pnl = float(b.get("pnl") or 0)
        if typ == "2" and sub in ("5", "6"):
            g = groups.setdefault(b.get("ordId") or b["billId"],
                                  {"ord": b.get("ordId"), "inst": b["instId"], "ts": 0,
                                   "gross": 0.0, "fee": 0.0, "contracts": 0.0, "fills": 0})
            g["ts"] = max(g["ts"], int(b["ts"]))
            g["gross"] += pnl
            g["fee"] += float(b.get("fee") or 0)
            g["contracts"] += abs(float(b.get("sz") or 0))
            g["fills"] += 1
        elif typ == "2" and sub in ("3", "4"):
            opens.append({"inst": b["instId"], "ts": int(b["ts"]),
                          "fee": float(b.get("fee") or 0), "used": False})
        elif typ == "8":
            funding.append({"inst": b["instId"], "ts": int(b["ts"]), "amt": pnl, "used": False})
    legs = list(groups.values())
    for g in legs:
        g["used"] = False
    return legs, opens, funding


def ledger_windows():
    """账本窗口：demo_closed.json 全部条目（真实/测试）+ 被排除仓位（窗口取自 positions-history）。"""
    from desk import demo_exec, excluded_trades, settings
    from desk import okx_demo as X
    from desk.demo_trades import TEST_EVENTS, _ms, _near

    closed = settings.read_json(settings.STATE / "ledger" / "demo_closed.json", {}) or {}
    events = settings.read_jsonl(X.EVENTS)
    windows = []
    for tid, t in closed.items():
        c_ms = int(tid.rsplit("-", 1)[-1])
        u_ms = _ms(t.get("exit_time")) or 0
        is_test = any(e.get("event") in TEST_EVENTS and e.get("inst_id") == t["inst_id"]
                      and (_near(e.get("time"), c_ms, 60_000) or _near(e.get("time"), u_ms, 60_000))
                      for e in events)
        kind = "excluded" if excluded_trades.is_excluded(tid) else ("test" if is_test else "real")
        windows.append({"kind": kind, "id": tid, "inst": t["inst_id"], "open": c_ms,
                        "close": u_ms, "pnl": float(t.get("pnl_usd") or 0)})
    have = {w["id"] for w in windows}
    for tid in excluded_trades.load():
        if tid in have:
            continue
        pos_id = str(tid).split("-")[1] if str(tid).count("-") >= 2 else ""
        for row in demo_exec.positions_history():
            if str(row.get("posId")) == pos_id:
                windows.append({"kind": "excluded", "id": tid, "inst": row["instId"],
                                "open": int(row["cTime"]), "close": int(row["uTime"] or 0),
                                "pnl": float(row.get("realizedPnl") or 0)})
                break
    return windows


def reduce_leg_index():
    """部分减仓认定索引（用户 2026-11-30 批准扩展口径）。

    返回 (reduce_ords, open_pos)：
    - reduce_ords：demo_ws_events.jsonl 中 reduceOnly=true 成交的
      {ordId: inst_id}（同一 ordId 只记第一条）；
    - open_pos：demo_orders.json 当前未平仓位的 {inst_id: 开仓毫秒}
      （opened 解析失败的跳过）。
    """
    from desk import settings
    from desk.demo_trades import _ms

    reduce_ords: dict[str, str] = {}
    for e in settings.read_jsonl(settings.STATE / "ledger" / "demo_ws_events.jsonl"):
        if str(e.get("reduceOnly")) == "true" and e.get("ordId"):
            reduce_ords.setdefault(str(e["ordId"]), e.get("inst_id"))
    orders = settings.read_json(settings.STATE / "ledger" / "demo_orders.json", {}) or {}
    open_pos: dict[str, int] = {}
    for inst, p in (orders.get("positions") or {}).items():
        ms = _ms(p.get("opened"))
        if ms:
            open_pos[inst] = ms
    return reduce_ords, open_pos


def reconcile() -> dict:
    from desk import settings
    from desk import okx_demo as X
    from desk.demo_trades import TEST_EVENTS, _near

    bills = fetch_bills()
    legs, opens, funding = bills_side(bills)
    windows = ledger_windows()
    events = settings.read_jsonl(X.EVENTS)
    reduce_ords, open_pos = reduce_leg_index()
    problems: list[str] = []
    bills_real_total = 0.0
    real_windows = [w for w in windows if w["kind"] == "real"]
    matched_legs = 0
    test_legs = 0
    reduce_legs = 0
    buckets = {"test": 0.0, "excluded": 0.0, "partial_reduce": 0.0}
    for w in sorted(windows, key=lambda x: x["close"]):
        w_legs = [g for g in legs if not g["used"] and g["inst"] == w["inst"]
                  and w["open"] < g["ts"] <= w["close"] + SLACK_MS]
        w_fund = [f for f in funding if not f["used"] and f["inst"] == w["inst"]
                  and w["open"] < f["ts"] <= w["close"] + SLACK_MS]
        w_open = [o for o in opens if not o["used"] and o["inst"] == w["inst"]
                  and w["open"] - SLACK_MS < o["ts"] <= w["close"] + SLACK_MS]
        amt = (sum(g["gross"] + g["fee"] for g in w_legs) + sum(f["amt"] for f in w_fund)
               + sum(o["fee"] for o in w_open))
        for g in w_legs:
            g["used"] = True
        for f in w_fund:
            f["used"] = True
        for o in w_open:
            o["used"] = True
        if w["kind"] == "real":
            bills_real_total += amt
            matched_legs += len(w_legs)
            diff = amt - w["pnl"]
            if abs(diff) > ENTRY_TOL:
                problems.append(f"账本条目 {w['id']} 对不上：账本 {w['pnl']:+.2f}，账单窗口合计 {amt:+.2f}，差 {diff:+.2f}")
        else:
            buckets[w["kind"]] += amt
    leftover = []
    for g in [g for g in legs if not g["used"]]:
        # 账本里没有的平仓腿：先按 desk 既有测试单规则（demo_events 的 TEST_EVENTS
        # 在平仓 60 秒内出现）归入测试桶；归不掉的才是真不一致。
        if any(e.get("event") in TEST_EVENTS and e.get("inst_id") == g["inst"]
               and _near(e.get("time"), g["ts"], 60_000) for e in events):
            buckets["test"] += g["gross"] + g["fee"]
            test_legs += 1
        elif (g["ord"] and reduce_ords.get(str(g["ord"])) == g["inst"]
              and g["inst"] in open_pos and g["ts"] >= open_pos[g["inst"]]):
            # 已识别的部分减仓腿：仓位未全平，账本要等全平才合并入账，
            # 此处单列展示、不计入已实现总额，不判不一致。
            buckets["partial_reduce"] += g["gross"] + g["fee"]
            reduce_legs += 1
        else:
            leftover.append(g)
    for g in leftover:
        t = _dt.datetime.fromtimestamp(g["ts"] / 1000, _dt.timezone(_dt.timedelta(hours=8))).strftime("%Y-%m-%d %H:%M")
        problems.append(f"账单侧多出平仓腿：{g['inst']} {t} ordId={g['ord']} 金额 {g['gross'] + g['fee']:+.2f}（账本无对应仓位）")
    ledger_total = sum(w["pnl"] for w in real_windows)
    total_diff = bills_real_total - ledger_total
    if abs(total_diff) > TOTAL_TOL:
        problems.append(f"已实现盈亏总额对不上：账本 {ledger_total:+.2f}，账单 {bills_real_total:+.2f}，差 {total_diff:+.2f}")
    open_funding = sum(f["amt"] for f in funding if not f["used"])
    return {
        "status": "ok" if not problems else "mismatch",
        "ledger_total": round(ledger_total, 2),
        "bills_total": round(bills_real_total, 2),
        "total_diff": round(total_diff, 4),
        "ledger_entries": len(real_windows),
        "bills_close_legs_matched": matched_legs,
        "bills_close_legs_test": test_legs,
        "bills_close_legs_partial_reduce": reduce_legs,
        "bills_close_legs_leftover": len(leftover),
        "buckets_ignored": {"test": round(buckets["test"], 2), "excluded": round(buckets["excluded"], 2),
                            "partial_reduce": round(buckets["partial_reduce"], 2),
                            "unattributed_funding": round(open_funding, 2)},
        "problems": problems,
    }


def main() -> int:
    try:
        _load_demo_env()
        r = reconcile()
    except Exception as e:  # 读取失败与不一致分开报：exit 1
        print(json.dumps({"status": "error", "error": f"{type(e).__name__}: {e}"}, ensure_ascii=False))
        return 1
    print(json.dumps(r, ensure_ascii=False))
    return 0 if r["status"] == "ok" else 2


if __name__ == "__main__":
    sys.exit(main())
