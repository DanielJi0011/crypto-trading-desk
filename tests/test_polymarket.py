"""Polymarket 整合（2026-12-17）：选市场、概率渲染、失败降级。全部离线打桩。"""
import datetime as dt

from desk import polymarket as PM


def _ev(title, markets, volume=1000000):
    return {"title": title, "volume": volume, "markets": markets}


def _m(q, p, chg=0.01):
    return {"question": q, "outcomePrices": f'["{p}", "{1 - p}"]', "active": True,
            "closed": False, "oneDayPriceChange": chg, "volume24hr": 5000}


def _fake_search(query):
    if query.startswith("Fed Decision"):
        return [_ev("Fed Decision in January?", [_m("no change?", 0.2), _m("increase 25bps?", 0.775)])]
    if query.startswith("How many Fed rate cuts"):
        return [_ev(query + "?", [_m("no cuts?", 0.625), _m("1 cut?", 0.155)])]
    if "Bitcoin" in query:
        return [_ev("What price will Bitcoin hit in December?",
                    [_m("Will Bitcoin dip to $40,000 in December?", 0.666),
                     _m("Will Bitcoin dip to $35,000 in December?", 0.255),
                     _m("Will Bitcoin reach $52,500 in December?", 0.145),
                     _m("Will Bitcoin reach $47,500 in December?", 0.48)])]
    if "Ethereum" in query:
        return [_ev("What price will Ethereum hit in December?",
                    [_m("Will Ethereum dip to $1,200 in December?", 0.55),
                     _m("Will Ethereum reach $1,800 in December?", 0.3)])]
    if "recession" in query:
        return [_ev("US recession by end of 2027?", [_m("US recession by end of 2027?", 0.37)])]
    if "Clarity" in query:
        return [_ev("Clarity Act (H.R.3633) signed into law in 2026?",
                    [_m("Clarity Act signed into law in 2026?", 0.0055)])]
    return []


def test_fetch_all_groups_and_ladder_pick(monkeypatch):
    monkeypatch.setattr(PM, "_search", _fake_search)
    out = PM.fetch_all(dt.datetime(2026, 12, 17, tzinfo=dt.timezone.utc))
    assert out["ok"] and not out["errors"]
    labels = [g["label"] for g in out["groups"] if g["items"]]
    assert len(labels) == 6
    btc = next(g for g in out["groups"] if "Bitcoin" in g["label"])
    qs = [i["question"] for i in btc["items"]]
    # 下行档取概率最接近 50% 的 40,000（66.6%），上行档取 47,500（48%）
    assert any("40,000" in q for q in qs) and any("47,500" in q for q in qs)
    fed = out["groups"][0]
    assert fed["items"][0]["prob"] == 0.775   # 按概率降序


def test_brief_and_report_render(monkeypatch):
    monkeypatch.setattr(PM, "_search", _fake_search)
    out = PM.fetch_all(dt.datetime(2026, 12, 17, tzinfo=dt.timezone.utc))
    b = PM.brief(out)
    assert "Polymarket" in b and "77.5%" in b and "24h" in b
    lines = PM.report_lines(out)
    assert any("来源：Polymarket Gamma API" in x for x in lines)


def test_degrade_unavailable(monkeypatch, tmp_path):
    monkeypatch.setattr(PM, "CACHE", tmp_path / "pm_cache.json")
    monkeypatch.setattr(PM, "fetch_all", lambda: {"ok": False, "groups": [], "errors": ["boom"]})
    out = PM.safe_get({"polymarket": {"enabled": True}})
    assert out["source"] == "unavailable" and not out["ok"]
    assert "不可用" in PM.brief(out)   # 标注缺口，不臆测


def test_disabled():
    assert PM.brief(PM.safe_get({"polymarket": {"enabled": False}})) == ""
    assert PM.report_lines(PM.safe_get({"polymarket": {"enabled": False}})) == []
