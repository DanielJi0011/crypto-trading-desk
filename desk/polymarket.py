"""Polymarket 预测市场概率（2026-12-17 用户要求整合）：给情绪/新闻分析师的背景数据。

选市场原则（宁缺毋滥，只留对 BTC/ETH/SOL 永续趋势交易有信息量的）：
1. 下一次美联储议息结果分布（加息/不变/降息概率）——流动性预期的最直接定价；
2. 今年/明年降息次数分布——利率路径；
3. BTC/ETH 当月价格阶梯（dip/reach 档）——市场对当月下行/上行空间的定价，
   只取概率最接近 50% 的下行档与上行档各一（信息量最大，远端档是噪音）；
4. 美国衰退概率——风险偏好尾部；
5. CLARITY 法案年内签署概率——加密监管事件。
不取：体育/政治人物/娱乐类、单日价格区间（与现价信息重复）、远端小概率档。

接口：Gamma API（gamma-api.polymarket.com）公开只读、无需 key。
抓取失败优雅降级：用缓存（标注旧值）或标注不可用，绝不抛异常拖垮整场。
只给数据，不给方向性解读；概率是市场定价，不是预测结论。
缓存：state/polymarket_cache.json，TTL 内复用（同场三币 + 再讨论共用一次抓取）。
"""
from __future__ import annotations

import datetime as dt
import json
import logging

from desk import settings

log = logging.getLogger("ta-desk.polymarket")
API = "https://gamma-api.polymarket.com/public-search"
CACHE = settings.STATE / "polymarket_cache.json"
TTL_HOURS = 3


def enabled(cfg) -> bool:
    return bool(((cfg or {}).get("polymarket") or {}).get("enabled", True))


def _search(query: str) -> list[dict]:
    import requests
    r = requests.get(API, params={"q": query, "limit_per_type": 5}, timeout=15)
    r.raise_for_status()
    return r.json().get("events") or []


def _active_markets(ev: dict) -> list[dict]:
    return [m for m in ev.get("markets") or [] if m.get("active") and not m.get("closed")]


def _prob(m: dict) -> float | None:
    try:
        return float(json.loads(m.get("outcomePrices") or "[]")[0])
    except Exception:
        return None


def _item(m: dict) -> dict | None:
    p = _prob(m)
    if p is None:
        return None
    chg = m.get("oneDayPriceChange")
    return {"question": m.get("question") or "", "prob": round(p, 4),
            "chg_24h": round(float(chg), 4) if chg is not None else None,
            "vol24": round(float(m.get("volume24hr") or 0))}


def _pick_event(events: list[dict], title_pred) -> dict | None:
    cands = [e for e in events if title_pred(e.get("title") or "") and _active_markets(e)]
    if not cands:
        return None
    return max(cands, key=lambda e: float(e.get("volume") or 0))


def _group(label: str, ev: dict | None, items: list[dict]) -> dict:
    return {"label": label, "event": (ev or {}).get("title"), "items": [i for i in items if i]}


def fetch_all(now: dt.datetime | None = None) -> dict:
    """抓全部市场组。单组失败只记 error，不影响其他组。"""
    now = now or settings.now()
    groups, errors = [], []

    def run(label, fn):
        try:
            groups.append(fn())
        except Exception as e:
            errors.append(f"{label}: {type(e).__name__}")
            groups.append({"label": label, "event": None, "items": []})

    def fed_next():
        ev = _pick_event(_search("Fed Decision in"), lambda t: t.startswith("Fed Decision in"))
        ms = sorted(_active_markets(ev or {}), key=lambda m: -(_prob(m) or 0))[:4]
        return _group("下一次美联储议息", ev, [_item(m) for m in ms])

    def fed_cuts():
        years = (now.year + 1, now.year) if now.month >= 11 else (now.year, now.year + 1)  # 年末当年已基本定局，看明年
        for y in years:
            ev = _pick_event(_search(f"How many Fed rate cuts in {y}"),
                             lambda t, y=y: t == f"How many Fed rate cuts in {y}?")
            if ev:
                ms = sorted(_active_markets(ev), key=lambda m: -(_prob(m) or 0))[:3]
                return _group(f"{y}年降息次数", ev, [_item(m) for m in ms])
        return _group("降息次数", None, [])

    def ladder(coin: str):
        month = now.strftime("%B")
        ev = _pick_event(_search(f"What price will {coin} hit in {month}"),
                         lambda t: t == f"What price will {coin} hit in {month}?")
        ms = _active_markets(ev or {})
        items = []
        for kw in ("dip to", "reach"):
            tier = [m for m in ms if kw in (m.get("question") or "") and _prob(m) is not None]
            if tier:
                items.append(_item(min(tier, key=lambda m: abs(_prob(m) - 0.5))))
        return _group(f"{coin}当月价格阶梯", ev, items)

    def recession():
        evs = [e for e in _search("US recession by end of")
               if (e.get("title") or "").startswith("US recession by end of") and _active_markets(e)]
        ev = max(evs, key=lambda e: e.get("endDate") or "") if evs else None  # 取最远到期，年末近端已定局信息量低
        return _group("美国衰退", ev, [_item(m) for m in _active_markets(ev or {})[:1]])

    def clarity():
        ev = _pick_event(_search("Clarity Act signed into law"),
                         lambda t: "signed into law" in t)
        return _group("CLARITY法案", ev, [_item(m) for m in _active_markets(ev or {})[:1]])

    run("下一次美联储议息", fed_next)
    run("降息次数", fed_cuts)
    run("Bitcoin当月价格阶梯", lambda: ladder("Bitcoin"))
    run("Ethereum当月价格阶梯", lambda: ladder("Ethereum"))
    run("美国衰退", recession)
    run("CLARITY法案", clarity)
    return {"fetched_at": now.isoformat(), "groups": groups, "errors": errors,
            "ok": any(g["items"] for g in groups)}


def safe_get(cfg) -> dict:
    """带缓存的入口：TTL 内用缓存；抓取全失败时回退旧缓存并标 stale；永不抛异常。"""
    if not enabled(cfg):
        return {"source": "disabled", "groups": [], "ok": False}
    cached = None
    try:
        if CACHE.exists():
            cached = json.loads(CACHE.read_text())
            age_h = (settings.now() - dt.datetime.fromisoformat(cached["fetched_at"])).total_seconds() / 3600
            if age_h < TTL_HOURS and cached.get("ok"):
                return {**cached, "source": "cache"}
    except Exception:
        cached = None
    try:
        fresh = fetch_all()
    except Exception as e:
        fresh = {"ok": False, "groups": [], "errors": [type(e).__name__]}
    if fresh.get("ok"):
        try:
            CACHE.parent.mkdir(parents=True, exist_ok=True)
            CACHE.write_text(json.dumps(fresh, ensure_ascii=False))
        except Exception:
            pass
        return {**fresh, "source": "live"}
    if cached and cached.get("ok"):
        return {**cached, "source": "stale_cache", "stale": True}
    return {"source": "unavailable", "groups": [], "ok": False, "errors": fresh.get("errors") or []}


def _fmt_item(i: dict) -> str:
    s = f"{i['question']} → {i['prob'] * 100:.1f}%"
    if i.get("chg_24h") is not None:
        s += f"（24h {i['chg_24h'] * 100:+.1f}pp）"
    return s


def brief(m: dict) -> str:
    """给情绪/新闻分析师的中文摘要。只陈述概率与变化，不作方向解读。"""
    if not m or m.get("source") == "disabled":
        return ""
    groups = [g for g in m.get("groups") or [] if g.get("items")]
    if not groups:
        return ("## Polymarket 预测市场概率\n本场 Polymarket 数据不可用（抓取失败且无缓存），"
                "请勿臆测相关概率。")
    L = ["## Polymarket 预测市场概率（真金白银下注的市场定价，概率=Yes 价格；pp=百分点）"]
    for g in groups:
        L.append(f"- {g['label']}：")
        L += [f"  - {_fmt_item(i)}" for i in g["items"]]
    miss = [g["label"] for g in m.get("groups") or [] if not g.get("items")]
    if miss:
        L.append("本场缺失：" + "、".join(miss))
    if m.get("stale"):
        L.append(f"注：以上为缓存旧值（抓取于 {m.get('fetched_at')}），本场实时抓取失败。")
    L.append("注：概率是市场共识定价、含流动性噪音，仅作背景数据，不是方向信号本身。")
    return "\n".join(L)


def report_lines(m: dict) -> list[str]:
    if not m or m.get("source") == "disabled":
        return []
    groups = [g for g in m.get("groups") or [] if g.get("items")]
    L = ["## Polymarket 预测市场概率", ""]
    if not groups:
        return L + ["本场数据不可用（抓取失败且无缓存）。", ""]
    for g in groups:
        L.append(f"- **{g['label']}**：" + "；".join(_fmt_item(i) for i in g["items"]))
    miss = [g["label"] for g in m.get("groups") or [] if not g.get("items")]
    if miss:
        L.append(f"- 本场缺失：{'、'.join(miss)}")
    L.append(f"- 来源：Polymarket Gamma API，抓取于 {m.get('fetched_at')}"
             + ("（缓存旧值，实时抓取失败）" if m.get("stale") else ""))
    L.append("")
    return L
