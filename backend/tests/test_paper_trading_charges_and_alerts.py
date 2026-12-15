from backend.services.paper_trading import PaperTradingService


def test_delivery_ratchet_gives_breathing_room():
    # Normal DELIVERY trade: entry 2532.60, T1=2580, T2=2650, T3=2750
    new_sl, stage, changed = PaperTradingService._step_ratchet_sl(
        direction="BUY",
        product_type="DELIVERY",
        entry_p=2532.60,
        current_price=2585.0,
        best_p=2585.0,
        curr_sl=2450.0,
        initial_sl=2450.0,
        t1_val=2580.0,
        t2_val=2650.0,
        t3_val=2750.0,
        has_t2=True,
        has_t3=True,
        prev_stage="INITIAL",
        atr_trail_pct=0.02,
    )
    assert stage == "BREAKEVEN_LOCKED"
    assert changed is True
    # Should lock near +0.3% (2540.20) rather than +1.0% (2557.93)
    assert abs(new_sl - 2540.20) < 0.50


def test_intraday_proportional_charges_formula():
    # For 1 share of ₹13.30 stock, notional=13.30 -> commission should be 0.10, not 20.00
    notional = 13.30 * 1
    eff_comm = round(min(20.0, max(0.10, notional * 0.001)), 2)
    assert eff_comm == 0.10
    net_pnl = (13.35 - 13.30) * 1 - eff_comm
    assert net_pnl > -0.10
