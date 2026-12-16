"""风控带优化（2026-12-17 用户授权）：止损上限 8%→12%、宽止损降档 0.75、
每笔风险 1.5%→1.0%、总热度 4%→3%、宽止损影子账本。"""
import json

import pytest

from desk import settings, sizing
from desk import tm_order_tool as T

OTC = T.OrderToolCall
INV = dict(invalidation="判断错了就认", rationale="测试理由")
MK = {"last": 100.0, "close": 100.0, "bar_date": "2026-12-16", "ret_5d": -1.0, "ret_20d": -5.0,
      "atr14": 5.0, "hi_20": 120.0, "lo_20": 80.0}
BK = {"equity": 100000.0, "live_equity": 100000.0, "cash": 100000.0, "exposure": 0.0,
      "positions": [], "triggers": [], "pending_entries": []}


def _cfg():
    return settings.load_config()


def test_config_values():
    rc = sizing.rcfg(_cfg())
    assert rc["risk_per_trade_pct"] == 0.01
    assert rc["stop_max_pct"] == 0.12
    assert rc["wide_stop_threshold_pct"] == 0.08
    assert rc["wide_stop_risk_mult"] == 0.75
    assert rc["max_open_risk_pct"] == 0.03
    assert rc["stop_min_pct"] == 0.01          # 下限不动
    assert rc["min_rr_after_adjust"] == 1.5    # 盈亏比不动
    assert rc["max_margin_pct"] == 0.33        # 保证金不动


def test_wide_stop_mult_boundary():
    rc = sizing.rcfg(_cfg())
    assert sizing.wide_stop_mult(rc, 0.079) == 1.0
    assert sizing.wide_stop_mult(rc, 0.08) == 1.0    # 恰 8% 不降档
    assert sizing.wide_stop_mult(rc, 0.081) == 0.75
    assert sizing.wide_stop_mult(rc, 0.12) == 0.75


def _size(stop):
    rc = sizing.rcfg(_cfg())
    return sizing.size(rc, equity=100000.0, S=1.0, entry=100.0, stop=stop, side="long",
                       full_size=0.5, half_below=0.2, lev_cap=1.0, mmr=0.005, atr=2.0)


def test_sizing_derate_wide_stop():
    narrow = _size(95.0)    # 5% 止损
    wide = _size(90.0)      # 10% 止损
    assert narrow["ok"] and wide["ok"]
    assert narrow["risk_usd"] == pytest.approx(1000.0)   # 1.0% 满额
    assert wide["risk_usd"] == pytest.approx(750.0)      # 宽止损降档 0.75
    assert wide["wide_stop_mult"] == 0.75 and narrow["wide_stop_mult"] == 1.0


def test_risk_cap_usd_derate():
    from desk import demo_exec as DX
    cfg = _cfg()
    assert DX.risk_cap_usd(cfg, 100000.0) == pytest.approx(1000.0)
    assert DX.risk_cap_usd(cfg, 100000.0, 0.05) == pytest.approx(1000.0)
    assert DX.risk_cap_usd(cfg, 100000.0, 0.10) == pytest.approx(750.0)


@pytest.fixture
def vctx(monkeypatch, tmp_path):
    from desk import risk_band_shadow as RBS
    monkeypatch.setattr(T, "guard_errors", lambda cfg, call, ctx: [])
    monkeypatch.setattr(RBS, "LEDGER", tmp_path / "risk_band_shadow.jsonl")
    return tmp_path / "risk_band_shadow.jsonl"


def _validate(sl, tp):
    ctx = {"inst": "BTC-USDT-SWAP", "mk": dict(MK), "bk": dict(BK), "pos": None, "existing": None,
           "S": -0.5, "consensus_side": "short", "decision_id": "D-TEST"}
    call = OTC(action="pending", side="short", trigger_px=100.0, condition="gte",
               stop_loss=sl, take_profit=tp, expire_hours=24, **INV)
    return T.validate(_cfg(), call, ctx)


def test_validate_wide_stop_10pct_passes_and_shadow_logged(vctx):
    errs = _validate(110.0, 80.0)   # 止损距 10%，旧上限 8% 会拒，新上限 12% 放行
    assert not any("STOP_MAX" in e for e in errs), errs
    recs = [json.loads(x) for x in vctx.read_text().splitlines()]
    assert len(recs) == 1 and recs[0]["band"] == "wide_8_12"
    assert recs[0]["stop"] == 110.0 and recs[0]["outcome"] == "passed_point_guard"


def test_validate_over_12pct_rejected_and_shadow_logged(vctx):
    errs = _validate(113.0, 74.0)   # 13% > 12% 上限
    assert any("STOP_MAX" in e for e in errs), errs
    recs = [json.loads(x) for x in vctx.read_text().splitlines()]
    assert len(recs) == 1 and recs[0]["band"] == "over_cap"
    assert recs[0]["outcome"].startswith("rejected:")


def test_validate_narrow_stop_no_shadow(vctx):
    errs = _validate(105.0, 90.0)   # 5% 常规档
    assert not any("STOP_MAX" in e for e in errs), errs
    assert not vctx.exists()


def test_check_open_heat_cap_3pct(monkeypatch):
    from desk import demo_exec as DX, equity_guard
    monkeypatch.setattr(DX, "today_realized", lambda: 0.0)
    monkeypatch.setattr(equity_guard, "reasons", lambda cfg, eq: [])
    cfg = _cfg()
    bk = {"equity": 100000.0, "live_equity": 100000.0, "exposure": 50000.0,
          "positions": [{"inst_id": "ETH-USDT-SWAP", "side": "short", "notional": 50000.0,
                         "price": 100.0, "avg_px": 100.0, "sl_px": 105.0, "margin": 50000.0}],
          "triggers": [], "pending_entries": []}
    # 现有在险 2500；新单名义 20000×5%=1000 → 合计 3500 > 3% 热度上限 3000，拒绝
    reasons, _ = DX.check_open(cfg, bk, "BTC-USDT-SWAP", qty=200.0, px=100.0, sl=105.0, side="short", lev=1.0)
    assert any("OPEN_RISK" in r for r in reasons), reasons
    # 新单名义 10000×5%=500 → 合计恰 3000，不超热度
    reasons, _ = DX.check_open(cfg, bk, "BTC-USDT-SWAP", qty=100.0, px=100.0, sl=105.0, side="short", lev=1.0)
    assert not any("OPEN_RISK" in r for r in reasons), reasons
