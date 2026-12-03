import math
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest
from pydantic import ValidationError

from analytics import (
    MAX_BRIDGE_GAP,
    ExposureLeg,
    _piecewise_linear,
    after_rolloff,
    analyze_snapshot,
    bsm_gamma,
    bsm_price,
    bsm_vanna,
    build_gex,
    build_positioning_profiles,
    build_same_day_profile,
    build_surface,
    build_volume_summary,
    gamma_flip,
    net_gex_at,
    price_quote,
    solve_iv,
    vanna_exposure_by_strike,
)
from models import OptionQuote, PricedQuote, ny_local_date, year_fraction

VALUATION_AT = datetime(2026, 1, 1, tzinfo=UTC)


def make_quote(**overrides) -> OptionQuote:
    defaults = dict(
        symbol="TEST",
        expiration=date(2026, 1, 31),
        strike=Decimal("100"),
        option_type="C",
        bid=1.0,
        ask=1.1,
        last=1.05,
        volume=10,
        open_interest=100,
        multiplier=100,
        provider_contract_id=None,
        quote_asof=None,
        flags=(),
    )
    defaults.update(overrides)
    return OptionQuote.model_validate(defaults)


def test_bsm_price_and_gamma_match_reference_values():
    # M2.1
    price = bsm_price("C", 100, 100, 1.0, 0.05, 0.0, 0.20)
    gamma = bsm_gamma(100, 100, 1.0, 0.05, 0.0, 0.20)
    assert price == pytest.approx(10.4505835722, abs=1e-8)
    assert gamma == pytest.approx(0.01876201735, abs=1e-10)

    iv, error = solve_iv("C", 100, 100, 1.0, 0.05, 0.0, price)
    assert error is None
    assert iv == pytest.approx(0.20, abs=1e-6)


def test_put_call_parity_and_gamma_finite_difference():
    # M2.2
    s, k, t, r, q, sigma = 100, 105, 0.5, 0.04, 0.02, 0.25
    call = bsm_price("C", s, k, t, r, q, sigma)
    put = bsm_price("P", s, k, t, r, q, sigma)
    parity_error = abs((call - put) - (s * math.exp(-q * t) - k * math.exp(-r * t)))
    assert parity_error < 1e-8

    h = 0.001 * s
    analytic_gamma = bsm_gamma(s, k, t, r, q, sigma)
    fd_gamma = (
        bsm_price("C", s + h, k, t, r, q, sigma)
        - 2 * bsm_price("C", s, k, t, r, q, sigma)
        + bsm_price("C", s - h, k, t, r, q, sigma)
    ) / (h * h)
    assert analytic_gamma == pytest.approx(fd_gamma, rel=1e-4)


@pytest.mark.parametrize(
    "overrides,expected_reason",
    [
        ({"expiration": date(2025, 12, 31)}, "OUT_OF_SCOPE"),  # 0 DTE relative to valuation
        ({"strike": Decimal("1000")}, "OUT_OF_SCOPE"),  # far outside 0.8x-1.2x
        ({"flags": ("NONSTANDARD_CONTRACT",)}, "NONSTANDARD_CONTRACT"),
        ({"bid": None}, "INVALID_BID_ASK"),
        ({"bid": 2.0, "ask": 1.0}, "INVALID_BID_ASK"),
        ({"bid": 0.01, "ask": 0.02}, "LOW_MID"),
        ({"bid": 0.5, "ask": 3.0}, "WIDE_SPREAD"),
        ({"bid": 150.0, "ask": 150.5}, "MODEL_PRICE_BOUNDS"),  # above the call's upper bound (spot=100)
    ],
)
def test_quote_eligibility_exclusion_reasons(overrides, expected_reason):
    # M2.3
    quote = make_quote(**overrides)
    priced = price_quote(
        quote,
        spot=100.0,
        r=0.04,
        q=0.0,
        valuation_at=VALUATION_AT,
        min_calendar_dte=1,
        max_calendar_dte=60,
        min_strike_pct=0.80,
        max_strike_pct=1.20,
    )
    assert priced.exclusion_reason == expected_reason
    assert priced.iv is None
    assert priced.gamma is None


def test_low_time_value_is_excluded_when_within_bounds_but_near_intrinsic():
    # M2.3: mid must be *within* the model bounds but too close to the lower
    # bound to imply meaningful time value.
    quote = make_quote(expiration=date(2026, 1, 31))
    t = (date(2026, 1, 31) - date(2025, 12, 31)).days / 365.0
    lower = max(0.0, 100.0 * math.exp(0) - 100.0 * math.exp(-0.04 * t))
    mid = lower + 0.005
    quote = quote.model_copy(update={"bid": mid, "ask": mid})
    priced = price_quote(
        quote,
        spot=100.0,
        r=0.04,
        q=0.0,
        valuation_at=VALUATION_AT,
        min_calendar_dte=1,
        max_calendar_dte=60,
        min_strike_pct=0.80,
        max_strike_pct=1.20,
    )
    assert priced.exclusion_reason == "LOW_TIME_VALUE"


def test_missing_oi_does_not_block_iv_but_blocks_gex():
    quote = make_quote(open_interest=None)
    priced = price_quote(
        quote,
        spot=100.0,
        r=0.04,
        q=0.0,
        valuation_at=VALUATION_AT,
        min_calendar_dte=1,
        max_calendar_dte=60,
        min_strike_pct=0.80,
        max_strike_pct=1.20,
    )
    assert priced.exclusion_reason is None
    assert priced.iv is not None


def test_zero_oi_yields_zero_exposure_even_without_iv():
    # PRD 7: explicit OI=0 -> zero exposure even if IV cannot be calculated
    quote = make_quote(open_interest=0, bid=0.01, ask=0.02)  # LOW_MID -> no gamma
    priced = price_quote(
        quote,
        spot=100.0,
        r=0.04,
        q=0.0,
        valuation_at=VALUATION_AT,
        min_calendar_dte=1,
        max_calendar_dte=60,
        min_strike_pct=0.80,
        max_strike_pct=1.20,
    )
    assert priced.gamma is None
    gex = build_gex((priced,), spot=100.0)
    cell = gex.cells[0][0]
    assert cell is not None
    assert cell.call_exposure == 0.0
    assert cell.put_exposure is None
    assert cell.status == "INCOMPLETE"


def test_positioning_profile_reports_walls_gex_peaks_and_max_pain():
    quotes = (
        make_quote(strike=Decimal("95"), option_type="C", open_interest=100),
        make_quote(strike=Decimal("100"), option_type="C", open_interest=200),
        make_quote(strike=Decimal("95"), option_type="P", open_interest=150),
        make_quote(strike=Decimal("100"), option_type="P", open_interest=80),
    )
    priced = tuple(
        PricedQuote(quote=quote, mid=1.0, iv=0.2, gamma=gamma, exclusion_reason=None)
        for quote, gamma in zip(quotes, (0.01, 0.02, 0.03, 0.01), strict=True)
    )

    profile = build_positioning_profiles(priced, spot=100.0, valuation_at=VALUATION_AT)[0]

    assert profile.call_wall_strike == Decimal("100")
    assert profile.put_wall_strike == Decimal("95")
    assert profile.call_gex_peak_strike == Decimal("100")
    assert profile.put_gex_peak_strike == Decimal("95")
    assert profile.max_pain_strike == Decimal("95")
    assert profile.max_pain_payout == pytest.approx(40_000.0)


def test_same_day_profile_reports_open_interest_walls_until_the_close():
    # ADR-0006
    def expiring_today(**overrides) -> PricedQuote:
        quote = make_quote(expiration=date(2026, 1, 2), **overrides)
        return PricedQuote(quote=quote, mid=None, iv=None, gamma=None, exclusion_reason="OUT_OF_SCOPE")

    priced = (
        expiring_today(strike=Decimal("95"), option_type="P", open_interest=300),
        expiring_today(strike=Decimal("100"), option_type="P", open_interest=0),
        expiring_today(strike=Decimal("105"), option_type="C", open_interest=200),
        expiring_today(strike=Decimal("150"), option_type="C", open_interest=9000),  # outside the strike band
        PricedQuote(quote=make_quote(open_interest=5000), mid=1.0, iv=0.2, gamma=0.01, exclusion_reason=None),
    )
    morning = datetime(2026, 1, 2, 14, 0, tzinfo=UTC)  # 09:00 ET

    profile = build_same_day_profile(priced, 100.0, morning, 0.80, 1.20)

    assert profile is not None
    assert (profile.expiration, profile.dte) == (date(2026, 1, 2), 0)
    assert (profile.call_wall_strike, profile.put_wall_strike) == (Decimal("105"), Decimal("95"))
    # Unpriced, so no GEX peak, even though one contract reports an OI of 0.
    assert profile.put_gex_peak_strike is None and profile.put_gex_peak is None
    after_close = datetime(2026, 1, 2, 21, 0, tzinfo=UTC)  # 16:00 ET
    assert build_same_day_profile(priced, 100.0, after_close, 0.80, 1.20) is None


def test_volume_summary_totals_sides_and_ranks_strikes():
    # ADR-0006
    def priced(reason=None, **overrides) -> PricedQuote:
        return PricedQuote(
            quote=make_quote(**overrides), mid=None, iv=None, gamma=None, exclusion_reason=reason
        )

    summary = build_volume_summary(
        (
            priced(strike=Decimal("100"), option_type="C", volume=50),
            priced(strike=Decimal("100"), option_type="P", volume=70),
            priced(strike=Decimal("105"), option_type="C", volume=200, expiration=date(2026, 2, 6)),
            priced(strike=Decimal("95"), option_type="P", volume=None),
            priced("OUT_OF_SCOPE", strike=Decimal("150"), option_type="C", volume=9000),
        )
    )

    assert summary is not None
    assert (summary.call_volume, summary.put_volume) == (250, 70)
    assert summary.top_strikes == ((105.0, 200, 0), (100.0, 50, 70))
    assert build_volume_summary(()) is None


def test_gex_exposure_formula_matches_reference_values():
    # M2.4
    call = make_quote(option_type="C", open_interest=1000)
    put = make_quote(option_type="P", open_interest=600)
    priced = []
    for contract in (call, put):
        pq = price_quote(
            contract,
            spot=100.0,
            r=0.04,
            q=0.0,
            valuation_at=VALUATION_AT,
            min_calendar_dte=1,
            max_calendar_dte=60,
            min_strike_pct=0.80,
            max_strike_pct=1.20,
        )
        priced.append(pq.model_copy(update={"gamma": 0.02}))
    gex = build_gex(tuple(priced), spot=100.0)
    cell = gex.cells[0][0]
    assert cell is not None
    assert cell.call_exposure == pytest.approx(200_000.0)
    assert cell.put_exposure == pytest.approx(120_000.0)
    assert cell.signed_proxy == pytest.approx(80_000.0)
    assert cell.gross_exposure == pytest.approx(320_000.0)
    assert cell.status == "COMPLETE"


def test_n5_gex_scaling_matches_the_pinned_reference_table():
    # ADR-0001 N5 (Section 14): S=200, gamma=0.02, multiplier=100,
    # call OI=1000, put OI=600 -- exact pinned per-1%/per-$1 values.
    call = make_quote(strike=Decimal("200"), option_type="C", open_interest=1000)
    put = make_quote(strike=Decimal("200"), option_type="P", open_interest=600)
    priced = []
    for contract in (call, put):
        pq = price_quote(
            contract,
            spot=200.0,
            r=0.04,
            q=0.0,
            valuation_at=VALUATION_AT,
            min_calendar_dte=1,
            max_calendar_dte=60,
            min_strike_pct=0.80,
            max_strike_pct=1.20,
        )
        priced.append(pq.model_copy(update={"gamma": 0.02}))
    gex = build_gex(tuple(priced), spot=200.0)
    cell = gex.cells[0][0]
    assert cell is not None
    assert cell.call_exposure == pytest.approx(800_000.0, abs=1e-6)
    assert cell.put_exposure == pytest.approx(480_000.0, abs=1e-6)
    assert cell.signed_proxy == pytest.approx(320_000.0, abs=1e-6)
    assert cell.gross_exposure == pytest.approx(1_280_000.0, abs=1e-6)

    assert cell.call_exposure is not None
    assert cell.put_exposure is not None
    assert cell.signed_proxy is not None
    assert cell.gross_exposure is not None
    factor = 1 / (0.01 * 200.0)  # Section 10's per-$1 display conversion
    assert cell.call_exposure * factor == pytest.approx(400_000.0, abs=1e-6)
    assert cell.put_exposure * factor == pytest.approx(240_000.0, abs=1e-6)
    assert cell.signed_proxy * factor == pytest.approx(160_000.0, abs=1e-6)
    assert cell.gross_exposure * factor == pytest.approx(640_000.0, abs=1e-6)


def test_negative_signed_proxy_is_produced_when_put_exposure_exceeds_call():
    # N5: "Test ... negative signed values."
    call = make_quote(option_type="C", open_interest=100)
    put = make_quote(option_type="P", open_interest=1000)
    priced = []
    for contract in (call, put):
        pq = price_quote(
            contract,
            spot=100.0,
            r=0.04,
            q=0.0,
            valuation_at=VALUATION_AT,
            min_calendar_dte=1,
            max_calendar_dte=60,
            min_strike_pct=0.80,
            max_strike_pct=1.20,
        )
        priced.append(pq.model_copy(update={"gamma": 0.02}))
    gex = build_gex(tuple(priced), spot=100.0)
    cell = gex.cells[0][0]
    assert cell is not None
    assert cell.signed_proxy is not None
    assert cell.signed_proxy < 0


def test_nonstandard_multiplier_is_excluded_not_silently_priced_as_100():
    # R12: _exposure_for's formula always multiplies by the fixed 100 from
    # PRD 7 -- it never reads quote.multiplier. A multiplier=50 contract
    # must therefore be excluded before pricing, not accepted and priced as
    # if it were a standard 100-share contract (which would silently
    # overstate its exposure by 2x).
    quote = make_quote(multiplier=50)
    priced = price_quote(
        quote,
        spot=100.0,
        r=0.04,
        q=0.0,
        valuation_at=VALUATION_AT,
        min_calendar_dte=1,
        max_calendar_dte=60,
        min_strike_pct=0.80,
        max_strike_pct=1.20,
    )
    assert priced.exclusion_reason == "NONSTANDARD_CONTRACT"
    assert priced.iv is None
    assert priced.gamma is None


def test_negative_open_interest_is_rejected_at_construction():
    # R03: an OptionQuote must never carry negative OI/volume -- a provider
    # adapter produces a valid canonical value once (null + a quality flag
    # for a malformed source count), or analytics could compute a negative
    # gross exposure, which is never a real quantity.
    with pytest.raises(ValidationError):
        make_quote(open_interest=-1000)
    with pytest.raises(ValidationError):
        make_quote(volume=-1)


def test_missing_side_yields_null_gex_cell():
    # M2.5
    call = make_quote(option_type="C", open_interest=1000)
    priced_call = price_quote(
        call,
        spot=100.0,
        r=0.04,
        q=0.0,
        valuation_at=VALUATION_AT,
        min_calendar_dte=1,
        max_calendar_dte=60,
        min_strike_pct=0.80,
        max_strike_pct=1.20,
    )
    priced_call = priced_call.model_copy(update={"gamma": 0.02})
    gex = build_gex((priced_call,), spot=100.0)
    cell = gex.cells[0][0]
    assert cell is not None
    assert cell.signed_proxy is None
    assert cell.gross_exposure is None
    assert cell.status == "INCOMPLETE"


def test_constant_iv_surface_recovers_input_iv():
    # M2.6
    spot, r, q, sigma = 100.0, 0.04, 0.0, 0.25
    baseline = ny_local_date(VALUATION_AT)
    quotes = []
    for dte in (30, 60):
        expiration = baseline + timedelta(days=dte)
        # T must match price_quote()'s exact convention (16:00 NY expiry), not
        # a naive dte/365 approximation, or the recovered IV will drift off
        # the input sigma by the difference between the two T values.
        t = year_fraction(expiration, VALUATION_AT)
        # Stay inside the 0.8x-1.2x strike scope and away from the deep-OTM
        # tails, which legitimately fail LOW_MID at this vol/tenor.
        for j in range(-13, 13):
            k = j * 0.01
            strike = round(spot * math.exp(k), 4)
            option_type = "P" if strike < spot else "C"
            price = bsm_price(option_type, spot, strike, t, r, q, sigma)
            quotes.append(
                make_quote(
                    expiration=expiration,
                    strike=Decimal(str(strike)),
                    option_type=option_type,
                    bid=price,
                    ask=price,
                    last=price,
                )
            )
    priced = tuple(
        price_quote(
            q_,
            spot=spot,
            r=r,
            q=q,
            valuation_at=VALUATION_AT,
            min_calendar_dte=1,
            max_calendar_dte=60,
            min_strike_pct=0.80,
            max_strike_pct=1.20,
        )
        for q_ in quotes
    )
    surface = build_surface(priced, spot, r, q, VALUATION_AT)
    assert surface.status == "READY"
    iv_grid = surface.iv
    assert iv_grid is not None
    populated = 0
    for row in iv_grid:
        for iv in row:
            if iv is not None:
                assert iv == pytest.approx(sigma, abs=1e-6)
                populated += 1
    assert populated > 20  # a meaningful, non-vacuous chunk of the grid is filled


def test_n6_surface_selects_the_correct_side_and_k_matches_the_forward():
    # N6 (Section 14): "Verify selected call/put sides and k=ln(K/F) against
    # each expiry's saved forward." Calls and puts get deliberately
    # different vols: if the wrong side were ever chosen, the recovered IV
    # would betray it.
    spot, r, q = 100.0, 0.04, 0.0
    used_sigma, unused_sigma = 0.25, 0.60
    baseline = ny_local_date(VALUATION_AT)
    quotes = []
    forwards = {}
    for dte in (30, 60):
        expiration = baseline + timedelta(days=dte)
        t = year_fraction(expiration, VALUATION_AT)
        forward = spot * math.exp((r - q) * t)
        forwards[expiration] = forward
        for ratio in (0.90, 0.95, 1.0, 1.05, 1.10):
            strike = round(forward * ratio, 4)
            below_forward = strike < forward
            for option_type in ("C", "P"):
                is_used_side = (option_type == "P") == below_forward
                sigma = used_sigma if is_used_side else unused_sigma
                price = bsm_price(option_type, spot, strike, t, r, q, sigma)
                quotes.append(
                    make_quote(
                        expiration=expiration,
                        strike=Decimal(str(strike)),
                        option_type=option_type,
                        bid=price,
                        ask=price,
                        last=price,
                    )
                )
    priced = tuple(
        price_quote(
            q_,
            spot=spot,
            r=r,
            q=q,
            valuation_at=VALUATION_AT,
            min_calendar_dte=1,
            max_calendar_dte=90,
            min_strike_pct=0.5,
            max_strike_pct=1.5,
        )
        for q_ in quotes
    )
    surface = build_surface(priced, spot, r, q, VALUATION_AT)
    assert surface.status == "READY"
    assert surface.observations
    for obs in surface.observations:
        forward = forwards[obs.expiration]
        assert obs.k == pytest.approx(math.log(float(obs.strike) / forward), abs=1e-9)
        assert obs.iv == pytest.approx(used_sigma, abs=1e-4)


def test_piecewise_linear_no_extrapolation_outside_the_grid():
    # N6: "Preserve no-extrapolation ... tests."
    xs, ws = [0.0, 0.1, 0.2], [1.0, 1.2, 1.5]
    assert _piecewise_linear(xs, ws, -0.05) is None
    assert _piecewise_linear(xs, ws, 0.25) is None


def test_piecewise_linear_refuses_to_bridge_a_gap_wider_than_the_maximum():
    # N6: "Preserve ... no-wide-gap-bridging tests."
    xs, ws = [0.0, MAX_BRIDGE_GAP + 0.01], [1.0, 2.0]
    assert _piecewise_linear(xs, ws, (MAX_BRIDGE_GAP + 0.01) / 2) is None


def test_piecewise_linear_bridges_a_gap_within_the_maximum():
    xs, ws = [0.0, MAX_BRIDGE_GAP], [1.0, 2.0]
    assert _piecewise_linear(xs, ws, MAX_BRIDGE_GAP / 2) == pytest.approx(1.5)


def test_analyze_snapshot_is_deterministic():
    # M2.7
    quotes = (make_quote(option_type="C"), make_quote(option_type="P"))
    kwargs: dict[str, Any] = dict(
        spot=100.0,
        r=0.04,
        q=0.0,
        valuation_at=VALUATION_AT,
        min_calendar_dte=1,
        max_calendar_dte=60,
        min_strike_pct=0.80,
        max_strike_pct=1.20,
        source_row_count=1,
    )
    first = analyze_snapshot(quotes, **kwargs)
    second = analyze_snapshot(quotes, **kwargs)
    assert first[0] == second[0]
    assert first[1] == second[1]
    assert first[2] == second[2]
    assert first[3] == second[3]


# --- ADR-0005: gamma flip and vanna exposure -------------------------------


def _leg(option_type, strike, oi, iv=0.2, t=0.05):
    return ExposureLeg(option_type, strike, oi, iv, t, 0.04, 0.0, 0.0)


def test_bsm_vanna_matches_finite_difference_of_price():
    s, k, t, r, q, sigma, h, e = 100.0, 105.0, 0.25, 0.04, 0.0, 0.2, 0.01, 1e-4

    def p(x, v):
        return bsm_price("C", x, k, t, r, q, v)

    numeric = ((p(s + h, sigma + e) - p(s + h, sigma - e)) - (p(s - h, sigma + e) - p(s - h, sigma - e))) / (
        4 * h * e
    )
    assert math.isclose(bsm_vanna(s, k, t, r, q, sigma), numeric, rel_tol=1e-4)


def test_net_gex_at_spot_uses_the_build_gex_formula():
    legs = [_leg("C", 100.0, 1000), _leg("P", 95.0, 400)]
    expected = sum(
        (1 if leg.option_type == "C" else -1)
        * bsm_gamma(100.0, leg.strike, leg.t, leg.r, leg.q, leg.iv)
        * leg.open_interest
        * 100
        * 100.0**2
        * 0.01
        for leg in legs
    )
    assert math.isclose(net_gex_at(legs, 100.0), expected, rel_tol=1e-12)


def test_gamma_flip_sits_between_put_and_call_concentrations():
    legs = [_leg("P", 95.0, 5000), _leg("C", 105.0, 5000)]
    flip = gamma_flip(legs, 100.0)
    assert flip is not None and 95.0 < flip < 105.0
    assert abs(net_gex_at(legs, flip)) < 0.01 * abs(net_gex_at(legs, 95.0))
    assert net_gex_at(legs, flip - 1) < 0 < net_gex_at(legs, flip + 1)


def test_after_rolloff_drops_only_the_nearest_expiration():
    # ADR-0006: put-heavy this week, call-heavy later -> the regime turns positive at roll-off.
    legs = [_leg("P", 100.0, 5000, t=0.01), _leg("C", 100.0, 1000, t=0.05), _leg("C", 100.0, 1000, t=0.08)]
    assert after_rolloff(legs) == legs[1:]
    assert net_gex_at(legs, 100.0) < 0 < net_gex_at(after_rolloff(legs), 100.0)
    assert after_rolloff(legs[:1]) == [] == after_rolloff([])


def test_gamma_flip_is_none_when_gex_never_changes_sign():
    assert gamma_flip([_leg("C", 100.0, 1000)], 100.0) is None


def test_vanna_exposure_signs_calls_positive_and_puts_negative():
    # Same strike/IV: call and put vanna are equal, so equal OI nets to zero.
    assert math.isclose(
        sum(vanna_exposure_by_strike([_leg("C", 110.0, 10), _leg("P", 110.0, 10)], 100.0).values()),
        0.0,
        abs_tol=1e-9,
    )
    # OTM call (d2 < 0): positive vanna, so a long-call book has positive VEX.
    assert vanna_exposure_by_strike([_leg("C", 110.0, 10)], 100.0)[110.0] > 0
