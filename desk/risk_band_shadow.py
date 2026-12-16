"""风控带影子账本（2026-12-17 用户批准，大师建议 + 历史测算）。

背景：止损距离上限 8% 时期，被上限拦掉/被迫拉远的单子没有留痕
（测算报告 risk-band-backtest-2026-12-17 第 2 节），无法用历史数据回答
「放宽到 12% 值不值」。上限放宽到 12% 后，本账本记录交易经理每一次
下单尝试中，止损距离超过旧上限 8% 的原始点位：
- 8%–12% 档：新放宽档，单独记账，攒样本复盘这一档的实际表现；
- >12%：仍被护栏拒绝的原始点位（经理想要的 vs 上限允许的），
  之后经理压缩点位重试的尝试会以同一 decision/场次另行记录，可对照。
8% 以内的常规单不记（决策记录已有全量留痕，避免账本膨胀）。
只记账、零下单；写入失败绝不影响交易流程（调用方已 try 包裹，本模块内部再兜一层）。

账本：state/ledger/risk_band_shadow.jsonl，一行一次尝试，与 gate_ledger 同风格。
"""
from __future__ import annotations

from desk import settings

LEDGER = settings.STATE / "ledger" / "risk_band_shadow.jsonl"


def band_of(dist: float, threshold: float, cap: float) -> str | None:
    if dist <= threshold + 1e-12:
        return None
    return "wide_8_12" if dist <= cap + 1e-12 else "over_cap"


def log_attempt(*, inst, act, side, entry, stop, tp, dist, threshold, cap, outcome, decision_id=None):
    """记录一次宽止损下单尝试。dist<=threshold 时不记，返回 None；记了返回记录 dict。"""
    band = band_of(float(dist), float(threshold), float(cap))
    if band is None:
        return None
    rec = {"v": 1, "ts": settings.now_str(), "date": settings.today(), "session": settings.SESSION,
           "decision_id": decision_id, "inst": inst, "act": act, "side": side,
           "entry": float(entry), "stop": float(stop), "tp": float(tp) if tp else None,
           "stop_dist_pct": round(float(dist), 6), "band": band,
           "threshold_pct": float(threshold), "cap_pct": float(cap), "outcome": outcome}
    try:
        LEDGER.parent.mkdir(parents=True, exist_ok=True)
        settings.append_jsonl(LEDGER, rec)
    except Exception:
        return None
    return rec
