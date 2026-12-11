"""交易经理「更像大师」四件套（2026-12-11 用户批准）回归测试：
① 特征表补前高/前低 + 近3日高低 + 最近7根日线收盘；
② 交易经理提示词注入自己的账（累计/最近10笔/否决战绩）；
③ 下单说明加决策前自检清单 + 大师原则段；
④ 同币同向相似案例（带止损距离 ATR 倍数）。
全部离线，夹具按生产形状搭（tm_ledger 行键名、4H 枢轴合成序列）。"""
import pandas as pd

from desk import regime_judge as RJ
from desk import settings, tm_ledger, tm_memory
from desk import tm_order_tool as T

# 同 test_h4_entry_structure 的合成序列：确认波段高 idx2=103、idx7=106；
# 确认波段低 idx3=93、idx8=92；idx11 的 108/90 未确认必须忽略。
_HIGHS = [100, 101, 103, 102, 100, 99, 104, 106, 105, 103, 102, 108, 107]
_LOWS = [95, 94, 96, 93, 94.5, 97, 98, 96, 92, 93, 95, 90, 91]
MK = {"last": 100.0, "close": 100.0, "bar_date": "2026-11-10", "ret_5d": -1.0,
      "ret_20d": -5.0, "atr14": 10.0, "hi_20": 120.0, "lo_20": 95.0}


def _df4(highs=_HIGHS, lows=_LOWS, start="2026-11-01"):
    n = len(highs)
    return pd.DataFrame({"Date": pd.date_range(start, periods=n, freq="4h"),
                         "Open": [(h + l) / 2 for h, l in zip(highs, lows)],
                         "High": highs, "Low": lows,
                         "Close": [(h + l) / 2 for h, l in zip(highs, lows)],
                         "Volume": [1.0] * n, "VolumeUSDT": [1.0] * n,
                         "ts": list(range(n))})


# ---------------- ① 前高/前低 ----------------

def test_swing_points_prior_pivots():
    s = RJ.swing_points(_df4())
    assert s["h4_swing_high"] == 106.0
    assert s["h4_swing_high_prev"] == 103.0
    assert s["h4_swing_high_prev_time"] == "2026-11-01 08:00"
    assert s["h4_swing_low"] == 92.0
    assert s["h4_swing_low_prev"] == 93.0
    assert s["h4_swing_low_prev_time"] == "2026-11-01 12:00"


def test_swing_points_single_pivot_prev_none():
    s = RJ.swing_points(_df4(_HIGHS[:8], _LOWS[:8]))  # 只剩 idx2 高 / idx3 低两个枢轴
    assert s["h4_swing_high"] == 103.0 and s["h4_swing_high_prev"] is None
    assert s["h4_swing_low"] == 93.0 and s["h4_swing_low_prev"] is None


def test_swing_points_empty_prev_none():
    s = RJ.swing_points(None)
    assert s["h4_swing_high_prev"] is None and s["h4_swing_low_prev"] is None


def test_feature_block_renders_prior_and_recent():
    f = {"bars": 260, "h4_swing_high": 1494.06, "h4_swing_high_time": "2026-12-10 12:00",
         "h4_swing_low": 1401.61, "h4_swing_low_time": "2026-12-09 00:00",
         "h4_swing_high_prev": 1541.53, "h4_swing_high_prev_time": "2026-12-09 08:00",
         "h4_swing_low_prev": 1437.0, "h4_swing_low_prev_time": "2026-12-08 20:00",
         "hi_3d": 1541.53, "lo_3d": 1401.61,
         "recent_closes": [1500.0, 1480.0, 1462.0, 1520.0, 1478.0, 1448.0, 1455.0]}
    txt = RJ.feature_block(f, MK)
    assert "prior swing high 1541.53" in txt
    assert "prior swing low 1437" in txt
    assert "last-3d high 1541.53 / low 1401.61" in txt
    assert "last 7 daily closes 1500 -> 1480" in txt


def test_feature_block_legacy_dict_no_crash():
    # 旧决策记录的特征 dict 没有新键：渲染不崩、不出现近端段
    f = {"bars": 260, "h4_swing_high": 106.0, "h4_swing_low": 92.0}
    txt = RJ.feature_block(f, MK)
    assert "prior swing" not in txt and "last-3d" not in txt


# ---------------- ②④ 自己的账 + 相似案例 ----------------

def _row(i, inst="ETH-USDT-SWAP", side="sell", pnl=-100.0, entry=1500.0, sl=1560.0):
    return {"trade_id": f"T{i}", "inst_id": inst, "side": side,
            "open_decision_id": f"D{i}", "entry_px": entry, "exit_px": entry + 30,
            "entry_time": f"2026-11-{i:02d} 08:00:00+0800",
            "exit_time": f"2026-11-{i:02d} 20:00:00+0800",
            "sl_px": sl, "tp_px": None, "pnl_usd": pnl, "pnl_pct": -1.0,
            "realized_rr": -0.5, "hold_days": 0.5, "vetoed_consensus": False,
            "exit_reason": "止损", "decided_by": "trade_manager",
            "recorded_at": "2026-11-01 00:00:00+0800"}


def _patch_ledger(monkeypatch, rows):
    monkeypatch.setattr(tm_ledger, "read", lambda: rows)
    monkeypatch.setattr(tm_ledger, "veto_stats",
                        lambda: {"n": 90, "judged": 80, "veto_right": 45, "veto_wrong": 35})
    monkeypatch.setattr(settings, "read_jsonl",
                        lambda p: [{"decision_id": f"D{i}", "market": {"atr14": 100.0}}
                                   for i in range(1, 30)])


def test_record_block_last10_and_similar(monkeypatch):
    rows = [_row(i) for i in range(1, 15)]  # 14 笔 ETH 空单
    rows.append(_row(20, inst="BTC-USDT-SWAP", pnl=500.0))
    _patch_ledger(monkeypatch, rows)
    txt = tm_memory.record_block("ETH-USDT-SWAP", "short")
    assert "all-time: 15 closed" in txt
    assert txt.count("- 2026-11-") == 10 + 3  # 最近10笔 + 3笔相似（去重后取更早的）
    assert "similar past trades" in txt
    assert "stop dist 0.60xATR" in txt  # |1560-1500| / ATR100
    assert "vetoes of consensus: 90 total" in txt


def test_record_block_no_similar_when_side_mismatch(monkeypatch):
    _patch_ledger(monkeypatch, [_row(i) for i in range(1, 5)])
    txt = tm_memory.record_block("ETH-USDT-SWAP", "long")
    assert "similar past trades" not in txt
    assert "last 10 closed" in txt


def test_record_block_empty_and_failsoft(monkeypatch):
    _patch_ledger(monkeypatch, [])
    assert tm_memory.record_block("ETH-USDT-SWAP", "short") == ""
    monkeypatch.setattr(tm_ledger, "read", lambda: (_ for _ in ()).throw(RuntimeError("boom")))
    assert tm_memory.record_block("ETH-USDT-SWAP", "short") == ""


# ---------------- ③ 自检清单 + 原则 ----------------

def test_instructions_checklist_present():
    cfg = settings.load_config()
    txt = T.instructions({"inst": "ETH-USDT-SWAP"}, cfg)
    assert "Pre-trade checklist" in txt
    assert "invalidation level" in txt
    assert "ATR14 multiples" in txt
    assert "twice a day" in txt
    assert "never by the size you want" in txt
    # 既有段落不被挤掉
    assert "Stop placement" in txt and "Entry placement" in txt
