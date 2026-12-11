"""交易经理的「自己的账」记忆块（2026-12-11 用户批准）。

背景：交易经理此前只知道权益与最近一次止损的时间，看不到自己最近的
平仓结果、否决战绩，也没有「以前同币同向做过什么、结果如何」的经验参照。
大师靠记忆校准激进程度；本模块把台子自己的账本确定性拼装进交易经理
提示词（零新增 LLM 调用）：累计战绩一行、最近 10 笔平仓、与本场同币
同向的最近 3 笔相似案例（带止损距离 ATR 倍数）、否决战绩一行。

只读账本与决策记录；任何失败返回空串，绝不阻断决策（fail-soft，
与止损披露同一口径）。
"""
from __future__ import annotations


def _side_cn(side) -> str:
    return "空" if str(side) in ("sell", "short") else "多"


def _fmt_trade(r: dict, atr: float | None = None) -> str:
    inst = str(r.get("inst_id") or "")[:3]
    when = str(r.get("exit_time") or "")[:10]
    entry, exit_px, sl = r.get("entry_px"), r.get("exit_px"), r.get("sl_px")
    pnl = float(r.get("pnl_usd") or 0)
    dist = ""
    if atr and entry and sl:
        dist = f", stop dist {abs(float(sl) - float(entry)) / atr:.2f}xATR"
    return (f"- {when} {inst} {_side_cn(r.get('side'))} entry {entry} exit {exit_px} "
            f"pnl {pnl:+.0f} USDT ({r.get('exit_reason') or '?'}{dist})")


def record_block(inst_id: str, consensus_side: str | None) -> str:
    """拼装记忆块文本；无数据或出错返回空串。consensus_side: 'long'/'short'/None。"""
    try:
        from desk import settings, tm_ledger
        rows = tm_ledger.read()
        if not rows:
            return ""
        rows = sorted(rows, key=lambda r: str(r.get("exit_time") or ""))
        s = tm_ledger.stats(rows)
        lines = ["## Your own track record (this desk's closed trades, booked to you)"]
        wr = f"{s['win_rate']:.0%}" if s.get("win_rate") is not None else "n/a"
        lines.append(f"all-time: {s['n']} closed, realized {s['pnl']:+.0f} USDT, win rate {wr}"
                     + (f", avg realized RR {s['avg_rr']:+.2f}" if s.get("avg_rr") is not None else ""))
        recent = rows[-10:]
        lines.append("last 10 closed (oldest first):")
        lines += [_fmt_trade(r) for r in recent]
        # 相似案例：同币 + 与本场共识同向的最近 3 笔（不与 last-10 重复展示同一笔时仍可出现，
        # 这里刻意去重，避免同一笔占两行）
        if consensus_side in ("long", "short"):
            want = ("sell", "short") if consensus_side == "short" else ("buy", "long")
            seen = {r.get("trade_id") for r in recent}
            sim = [r for r in rows
                   if r.get("inst_id") == inst_id and str(r.get("side")) in want
                   and r.get("trade_id") not in seen][-3:]
            if sim:
                decs = {}
                try:
                    for d in settings.read_jsonl(tm_ledger.DECISIONS):
                        decs[d.get("decision_id")] = d
                except Exception:
                    decs = {}
                lines.append(f"similar past trades (same coin, same direction as this session's "
                             f"consensus: {consensus_side}; stop dist = entry-to-stop in ATR14 multiples):")
                for r in sim:
                    atr = ((decs.get(r.get("open_decision_id")) or {}).get("market") or {}).get("atr14")
                    lines.append(_fmt_trade(r, atr=float(atr) if atr else None))
        v = tm_ledger.veto_stats()
        if v.get("n"):
            lines.append(f"your vetoes of consensus: {v['n']} total, {v['judged']} judged so far "
                         f"({v['veto_right']} avoided a loss, {v['veto_wrong']} missed a move)")
        lines.append("Use this as calibration, not as a rule: recent form and repeated patterns "
                     "(e.g. repeated stop-outs on the same coin) are information for sizing and "
                     "selectivity; they do not oblige or forbid any action.")
        return "\n".join(lines)
    except Exception:
        return ""
