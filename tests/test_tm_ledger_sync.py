"""交易经理台账口径自愈（2026-12-06 用户决定）：平仓账本（demo_closed.json）后续被校正
（如 2026-12-05 账单口径校正）时，已落盘的 tm_ledger 行同步对齐 pnl 口径。

夹具复现生产形状：record_closed 的入参是 demo_trades.to_trade 的输出（数值字段为字符串），
tm_ledger 行为 entry_of 的输出（数值字段为 float）。真实事故形状：2026-12-04 BTC 空单被 ADL
平仓，平仓当时按 positions-history 价格差口径记 +111.931525 落盘 tm_ledger；次日平仓账本按
账单口径校正为 -7.802591，台账行必须跟着对齐（日报战绩 +7584.88/70.8% → +7465.15/66.7%）。"""
import pytest

from desk import settings

ADL_ID = "DEMO-4154186450949845000-1796306803869"


def _trade_recorded(pnl="111.931525", pnl_pct="4.9526"):
    """平仓当时 record_closed 收到的 trade（to_trade 输出形状，未校正的价格差口径）。"""
    return {"trade_id": ADL_ID, "status": "closed", "mode": "okx_demo", "venue": "okx_demo",
            "inst_id": "BTC-USDT-SWAP", "inst_type": "SWAP", "side": "sell", "pos_side": "short",
            "sz": "0.0426", "contracts": "4.26", "notional_usd": "2260.057800", "leverage": 1.0,
            "entry_time": "2026-12-03 22:06:43+0800", "entry_px": "53053",
            "sl_px": "56800", "tp_px": "",
            "exit_time": "2026-12-04 15:54:42+0800", "exit_px": "50242.3",
            "exit_reason": "平仓", "fee_usd": "-0.452012", "funding_usd": "-7.3505792491136351",
            "gross_pnl_usd": "119.734116", "pnl_usd": pnl, "pnl_pct": pnl_pct,
            "signal_id": "D-20261203-E-BTC", "decision_id": "D-20261203-E-BTC",
            "entry_reason": "", "link_source": "registry.positions",
            "pos_id": "4154186450949845000", "close_type": "6"}


def _closed_corrected():
    """校正后的 demo_closed.json 条目（账单口径，带审计字段）。"""
    t = _trade_recorded(pnl="-7.802591", pnl_pct="-0.3452")
    t["gross_pnl_usd"] = "0"
    t["exit_reason"] = "自动减仓(ADL)"
    t["bills_caliber_adjustment"] = {"orig_gross_pnl_usd": 119.734116, "orig_pnl_usd": 111.931525,
                                     "bills_window_total_usd": -7.802591,
                                     "reason": "no_close_leg_in_bills_window"}
    return t


@pytest.fixture()
def ledger_clean():
    from desk import tm_ledger
    for p in (tm_ledger.PATH, tm_ledger.DECISIONS, tm_ledger.SCORES):
        if p.exists():
            p.unlink()
    yield tm_ledger
    for p in (tm_ledger.PATH, tm_ledger.DECISIONS, tm_ledger.SCORES):
        if p.exists():
            p.unlink()


def test_sync_adl_row_to_bills_caliber(ledger_clean):
    L = ledger_clean
    cfg = settings.load_config()
    L.record_closed(cfg, [_trade_recorded()])
    before = L.read()[0]
    assert before["pnl_usd"] == 111.931525 and before["pnl_pct"] == 4.9526 and before["realized_rr"] == 0.75

    changed = L.sync_with_closed(cfg, {ADL_ID: _closed_corrected()})
    assert [r["trade_id"] for r in changed] == [ADL_ID]
    row = L.read()[0]
    assert row["pnl_usd"] == -7.802591 and row["pnl_pct"] == -0.3452 and row["realized_rr"] == 0.75
    sync = row["bills_caliber_sync"]
    assert sync["old_pnl_usd"] == 111.931525 and sync["new_pnl_usd"] == -7.802591 and sync["synced_at"]
    # 只对齐 pnl 类字段：其余字段（含 recorded_at、开仓决策号、出场原因）一律不动
    for k in ("trade_id", "inst_id", "side", "open_decision_id", "entry_px", "exit_px", "entry_time",
              "exit_time", "sl_px", "tp_px", "hold_days", "vetoed_consensus", "exit_reason",
              "decided_by", "recorded_at"):
        assert row[k] == before[k], k
    s = L.stats()
    assert s["n"] == 1 and s["pnl"] == -7.8 and s["win_rate"] == 0.0


def test_sync_idempotent(ledger_clean):
    L = ledger_clean
    cfg = settings.load_config()
    L.record_closed(cfg, [_trade_recorded()])
    L.sync_with_closed(cfg, {ADL_ID: _closed_corrected()})
    text1 = L.PATH.read_text(encoding="utf-8")
    assert L.sync_with_closed(cfg, {ADL_ID: _closed_corrected()}) == []
    assert L.PATH.read_text(encoding="utf-8") == text1     # 第二次跑文件逐字节不变


def test_sync_consistent_pnl_untouched(ledger_clean):
    # 对照：pnl 已一致（含 0.01 内舍入差）→ 不改动、不留审计标记
    L = ledger_clean
    cfg = settings.load_config()
    L.record_closed(cfg, [_trade_recorded()])
    same = _trade_recorded()                                # 与台账行完全同值
    assert L.sync_with_closed(cfg, {ADL_ID: same}) == []
    near = _trade_recorded(pnl="111.936525")                # 差 0.005 < 0.01
    assert L.sync_with_closed(cfg, {ADL_ID: near}) == []
    row = L.read()[0]
    assert row["pnl_usd"] == 111.931525 and "bills_caliber_sync" not in row


def test_sync_missing_entry_untouched(ledger_clean):
    # 对照：平仓账本里没有该 trade_id（如排除清单的交易）→ 不改动
    L = ledger_clean
    cfg = settings.load_config()
    L.record_closed(cfg, [_trade_recorded()])
    assert L.sync_with_closed(cfg, {}) == []
    other = {**_closed_corrected(), "trade_id": "DEMO-999-1790000000000"}
    assert L.sync_with_closed(cfg, {other["trade_id"]: other}) == []
    row = L.read()[0]
    assert row["pnl_usd"] == 111.931525 and "bills_caliber_sync" not in row


def test_sync_only_touches_mismatched_rows(ledger_clean):
    L = ledger_clean
    cfg = settings.load_config()
    other = {**_trade_recorded(), "trade_id": "DEMO-222-1790000000000", "signal_id": "D-OTHER",
             "pnl_usd": "50.000000", "pnl_pct": "2.2124"}
    L.record_closed(cfg, [_trade_recorded(), other])
    changed = L.sync_with_closed(cfg, {ADL_ID: _closed_corrected()})
    assert [r["trade_id"] for r in changed] == [ADL_ID]
    rows = {r["trade_id"]: r for r in L.read()}
    assert rows["DEMO-222-1790000000000"]["pnl_usd"] == 50.0
    assert "bills_caliber_sync" not in rows["DEMO-222-1790000000000"]
    s = L.stats()
    assert s["n"] == 2 and s["pnl"] == 42.2 and s["win_rate"] == 0.5


def test_sync_failsoft(ledger_clean, monkeypatch):
    # fail-soft：入参是垃圾、或读平仓账本缓存抛错 → 返回 []、不抛错、台账文件完好
    L = ledger_clean
    cfg = settings.load_config()
    L.record_closed(cfg, [_trade_recorded()])
    text0 = L.PATH.read_text(encoding="utf-8")
    assert L.sync_with_closed(cfg, 12345) == []
    assert L.sync_with_closed(cfg, ["not-a-dict", None]) == []

    def _boom(path, default):
        raise RuntimeError("cache broken")
    monkeypatch.setattr(settings, "read_json", _boom)
    assert L.sync_with_closed(cfg) == []                    # closed=None → 读缓存失败也被吞掉
    assert L.PATH.read_text(encoding="utf-8") == text0
    assert L.read()[0]["pnl_usd"] == 111.931525


def test_sync_disabled_and_empty(ledger_clean):
    L = ledger_clean
    assert L.sync_with_closed(settings.load_config(), {ADL_ID: _closed_corrected()}) == []   # 台账为空
    cfg = settings.load_config()
    cfg.setdefault("ledger", {})["tm_attribution"] = False
    assert L.sync_with_closed(cfg, {ADL_ID: _closed_corrected()}) == []                      # 开关关
