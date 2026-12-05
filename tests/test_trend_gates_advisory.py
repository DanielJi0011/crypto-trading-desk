"""近价门（TREND_DIST）与末段衰竭降级（TREND_OVERSOLD）降为 advisory（2026-12-05 用户决定）：
默认 advisory = 数值照常计算/披露，validate 越线只往 _gate_notes 留痕、不拒绝，门账记
advisory/bind=False；mode=block 恢复原硬拦（近价拒绝含 H4 让位、降级 open 禁令 + rs 上限/clamp）。
夹具与 test_gate_convergence 同源（生产形状：regime 经 build_regime 从真实 config 构建，
特征表不写 hi_20/lo_20）。现价 100、ATR14=10 → 近价带 97~103；4H 波段高点 106 / 低点 92。"""
import pytest

from desk import gate_ledger as GL
from desk import settings
from desk import regime_judge as RJ
from desk import tm_order_tool as T

OTC = T.OrderToolCall
INV = dict(invalidation="判断错了就认", rationale="测试理由")

MK = {"last": 100.0, "close": 100.0, "bar_date": "2026-11-10", "ret_5d": -1.0, "ret_20d": -5.0,
      "atr14": 10.0, "hi_20": 120.0, "lo_20": 95.0}
BK = {"equity": 100000.0, "live_equity": 100000.0, "cash": 100000.0, "exposure": 0.0,
      "positions": [], "triggers": [], "pending_entries": []}
H4F = {"h4_swing_high": 106.0, "h4_swing_high_time": "2026-11-02 04:00",
       "h4_swing_low": 92.0, "h4_swing_low_time": "2026-11-02 08:00",
       "h4_bars": 100, "h4_missing": False}


def _cfg(**over):
    cfg = settings.load_config()
    if over:
        cfg["manager"] = {**cfg["manager"], **over}
    return cfg


def _judge(**over):
    j = {"direction": "short", "strength": "strong", "stage": "mid", "confidence": 0.8,
         "evidence": ["MA50 斜率 -1.20%"], "summary": "空头趋势进行中", "exhaustion_signals": []}
    j.update(over)
    return j


def _reg(cfg=None, judge="default"):
    j = _judge() if judge == "default" else judge
    return RJ.build_regime(cfg or _cfg(), j, {"bars": 260, **H4F})


def _late_reg(cfg=None):
    reg = _reg(cfg=cfg, judge=_judge(stage="late_exhaustion", confidence=0.7,
                                     exhaustion_signals=["structure_break"]))
    assert reg["downgrade"] is True and reg["active"] is True
    return reg


@pytest.fixture
def vctx(monkeypatch):
    monkeypatch.setattr(T, "guard_errors", lambda cfg, call, ctx: [])
    monkeypatch.setattr(T, "keep_errors", lambda cfg, call, ctx: [])

    def make(regime):
        return _cfg(), {"inst": "BTC-USDT-SWAP", "mk": dict(MK), "bk": dict(BK), "pos": None,
                        "existing": None, "S": -0.5, "consensus_side": "short", "trend": regime}
    return make


def _notes(ctx):
    return ctx.get("_gate_notes") or []


# ---------------- 配置 ----------------

def test_trend_cfg_mode_parsing():
    assert RJ.trend_cfg({})["dist_mode"] == "advisory"
    assert RJ.trend_cfg({})["oversold_mode"] == "advisory"
    assert RJ.trend_cfg({"manager": {"trend_dist_mode": "block"}})["dist_mode"] == "block"
    assert RJ.trend_cfg({"manager": {"trend_oversold_mode": "block"}})["oversold_mode"] == "block"
    assert RJ.trend_cfg({"manager": {"trend_dist_mode": "bogus"}})["dist_mode"] == "advisory"
    assert RJ.trend_cfg({"manager": {"trend_oversold_mode": "bogus"}})["oversold_mode"] == "advisory"
    tc = RJ.trend_cfg(_cfg())      # dev config.yaml 显式 advisory（与生产同口径）
    assert tc["dist_mode"] == "advisory" and tc["oversold_mode"] == "advisory"


# ---------------- TREND_DIST：advisory 放行 + 留痕 ----------------

def test_dist_advisory_far_trigger_passes_with_note(vctx):
    # 触发价 110 远超近价带（97~103）：默认 advisory 不拒绝，只留痕一条
    cfg, ctx = vctx(_reg())
    call = OTC(action="pending", side="short", trigger_px=110.0, condition="gte",
               stop_loss=113.0, take_profit=103.5, expire_hours=48, **INV)
    assert T.validate(cfg, call, ctx) == []
    notes = _notes(ctx)
    assert len(notes) == 1 and "[TREND_DIST]" in notes[0] and "advisory" in notes[0], notes


def test_dist_advisory_in_band_no_note(vctx):
    cfg, ctx = vctx(_reg())
    call = OTC(action="pending", side="short", trigger_px=102.0, condition="gte",
               stop_loss=104.5, take_profit=95.0, expire_hours=48, **INV)
    assert T.validate(cfg, call, ctx) == []
    assert not any("TREND_DIST" in n for n in _notes(ctx))


def test_dist_advisory_no_yield_note_at_swing(vctx):
    # advisory 下触发价恰在波段高点 106（原带外）：只有 advisory 留痕，不再有让位留痕
    cfg, ctx = vctx(_reg())
    call = OTC(action="pending", side="short", trigger_px=106.0, condition="gte",
               stop_loss=108.5, take_profit=99.0, expire_hours=48, **INV)
    assert T.validate(cfg, call, ctx) == []
    notes = _notes(ctx)
    assert len(notes) == 1 and "[TREND_DIST]" in notes[0] and "yielded" not in notes[0], notes


def test_dist_block_far_trigger_rejected(vctx):
    # block 恢复硬拦：同一远触发价被 [TREND_DIST] 拒绝、无 advisory 留痕
    cfg, ctx = vctx(_reg(cfg=_cfg(trend_dist_mode="block")))
    call = OTC(action="pending", side="short", trigger_px=110.0, condition="gte",
               stop_loss=113.0, take_profit=103.5, expire_hours=48, **INV)
    errs = T.validate(cfg, call, ctx)
    assert any("[TREND_DIST]" in e for e in errs), errs
    assert _notes(ctx) == []


# ---------------- TREND_OVERSOLD：advisory 放行 + 留痕 ----------------

def test_oversold_advisory_open_passes_with_note(vctx):
    # 末段降级中现价 open：默认 advisory 不拒绝，留痕 [TREND_OVERSOLD]
    cfg, ctx = vctx(_late_reg())
    call = OTC(action="open", side="short", entry=100.0, stop_loss=102.5, take_profit=95.5, **INV)
    assert T.validate(cfg, call, ctx) == []
    assert any("[TREND_OVERSOLD]" in n and "advisory" in n for n in _notes(ctx)), _notes(ctx)


def test_oversold_advisory_rs_over_cap_passes_unclamped(vctx):
    # 末段降级中 rs=1.0 超参考上限 0.5：放行、不夹紧、无 clamp（validate 无错 → clamp 路径不触发）
    cfg, ctx = vctx(_late_reg())
    call = OTC(action="pending", side="short", trigger_px=102.0, condition="gte",
               stop_loss=104.5, take_profit=95.0, expire_hours=48, risk_scale=1.0, **INV)
    assert T.validate(cfg, call, ctx) == []
    assert any("[TREND_OVERSOLD]" in n and "risk_scale=1" in n for n in _notes(ctx)), _notes(ctx)
    assert T.try_clamp_oversold(call, [], ctx) is None


def test_oversold_block_open_rejected(vctx):
    # block 恢复硬拦：末段降级现价 open 被 [TREND_OVERSOLD] 拒绝
    cfg, ctx = vctx(_late_reg(cfg=_cfg(trend_oversold_mode="block")))
    call = OTC(action="open", side="short", entry=100.0, stop_loss=102.5, take_profit=95.5, **INV)
    errs = T.validate(cfg, call, ctx)
    assert any("[TREND_OVERSOLD]" in e for e in errs), errs


def test_oversold_block_rs_error_still_clampable(vctx):
    # block 下 rs 超限仍走原 clamp 语义（与 test_oversold_clamp 同口径，此处钉一条）
    cfg, ctx = vctx(_late_reg(cfg=_cfg(trend_oversold_mode="block")))
    call = OTC(action="pending", side="short", trigger_px=102.0, condition="gte",
               stop_loss=104.5, take_profit=95.0, expire_hours=48, risk_scale=1.0, **INV)
    errs = T.validate(cfg, call, ctx)
    assert len(errs) == 1 and T._is_oversold_rs_err(errs[0]), errs
    clamped = T.try_clamp_oversold(call, errs, ctx)
    assert clamped is not None and clamped.risk_scale == 0.5


# ---------------- 门账记账 ----------------

def test_ledger_records_advisory_states(vctx, tmp_path, monkeypatch):
    monkeypatch.setattr(GL, "LEDGER", tmp_path / "gate_ledger.jsonl")
    monkeypatch.setattr(GL, "_event", lambda kind, **kw: None)
    # 近价门：远触发价 → advisory / bind=False，版本快照带 mode、tier 为 advisory
    reg = _reg()
    ctx = {"inst": "BTC-USDT-SWAP", "mk": dict(MK), "bk": dict(BK), "pos": None,
           "existing": None, "S": -0.5, "consensus_side": "short", "trend": reg}
    call = OTC(action="pending", side="short", trigger_px=110.0, condition="gte",
               stop_loss=113.0, take_profit=103.5, expire_hours=48, **INV)
    gates, _, _ = GL.evaluate_gates(_cfg(), call, ctx)
    td = next(g for g in gates if g["id"] == "TREND_DIST")
    assert td["state"] == "advisory" and td["bind"] is False and td["excess_atr"] is not None
    # 末段降级：现价 open → advisory / bind=False（不再 would_block）
    lreg = _late_reg()
    lctx = {"inst": "BTC-USDT-SWAP", "mk": dict(MK), "bk": dict(BK), "pos": None,
            "existing": None, "S": -0.5, "consensus_side": "short", "trend": lreg}
    ocall = OTC(action="open", side="short", entry=100.0, stop_loss=102.5, take_profit=95.5, **INV)
    gates, _, _ = GL.evaluate_gates(_cfg(), ocall, lctx)
    ov = next(g for g in gates if g["id"] == "TREND_OVERSOLD")
    assert ov["state"] == "advisory" and ov["bind"] is False
    tiers = GL._tiers()
    assert tiers["TREND_DIST"] == "advisory" and tiers["TREND_OVERSOLD"] == "advisory"


def test_ledger_snapshot_carries_modes(vctx, tmp_path, monkeypatch):
    monkeypatch.setattr(GL, "LEDGER", tmp_path / "gate_ledger.jsonl")
    monkeypatch.setattr(GL, "_event", lambda kind, **kw: None)
    reg = _reg()
    ctx = {"inst": "BTC-USDT-SWAP", "mk": dict(MK), "bk": dict(BK), "pos": None,
           "existing": None, "S": -0.5, "consensus_side": "short", "trend": reg}
    rec = {"decision_id": "D-20261205-BTC", "date": "2026-12-05", "session": "evening",
           "source": "daily", "time": "2026-12-05 21:10:00+0800", "inst_id": "BTC-USDT-SWAP",
           "market": {"ret_20d": -5.0}, "config_hash": "abc123",
           "execution": {"ok": True, "type": "pending"}}
    call = OTC(action="pending", side="short", trigger_px=102.0, condition="gte",
               stop_loss=104.5, take_profit=95.0, expire_hours=48, **INV).model_dump()
    row = GL.record_from_decision(_cfg(), rec, ctx, {"attempts": 1, "call": call, "history": []}, reg)
    assert row is not None
    assert row["gate_cfg"]["dist_mode"] == "advisory" and row["gate_cfg"]["oversold_mode"] == "advisory"
    assert row["tiers"]["TREND_DIST"] == "advisory" and row["tiers"]["TREND_OVERSOLD"] == "advisory"


# ---------------- 提示词措辞 ----------------

def test_regime_block_advisory_wording():
    s = RJ.regime_block(_late_reg(), dict(MK))
    assert "ADVISORY only ([TREND_DIST])" in s and "will NOT be rejected" in s
    assert "ADVISORY only ([TREND_OVERSOLD])" in s and "risk_scale<=0.5" in s
    assert "beyond that is rejected" not in s and "market open DISABLED" not in s


def test_regime_block_block_wording():
    reg = _late_reg(cfg=_cfg(trend_dist_mode="block", trend_oversold_mode="block"))
    s = RJ.regime_block(reg, dict(MK))
    assert "beyond that is rejected" in s and "H4 takes precedence over [TREND_DIST]" in s
    assert "market open DISABLED" in s and "([TREND_OVERSOLD] hard check)" in s


def test_instructions_block_wording(vctx):
    cfg, ctx = vctx(_reg(cfg=_cfg(trend_dist_mode="block")))
    s = T.instructions(ctx, cfg)
    assert "will be rejected with the allowed range" in s and "do not switch to hold to bypass" in s
    assert "allowed near-price trigger range 97~103" in s
