"""Pure quote filters, BSM, IV, gamma, GEX, surface."""

import math
from bisect import bisect_left
from collections import Counter
from datetime import date, datetime, timedelta
from decimal import Decimal
from statistics import median
from typing import NamedTuple

from scipy.optimize import brentq
from scipy.special import ndtr

from models import (
    SECONDS_PER_YEAR,
    ExpiryPricingContext,
    GammaProfile,
    GexCell,
    GexData,
    OptionQuote,
    PositioningProfile,
    PricedQuote,
    QualityCounts,
    ResolvedDividend,
    SurfaceData,
    SurfaceObservation,
    VolumeSummary,
    calendar_dte,
    dividend_ex_at,
    dividend_pay_at,
    model_expiry_at_utc,
    year_fraction,
)
from provider import ProviderError

IV_LOW, IV_HIGH = 1e-4, 5.0
IV_XTOL, IV_RTOL, IV_MAXITER = 1e-8, 1e-8, 100
REPRICE_TOLERANCE = 1e-5
MIN_MID = 0.05
MAX_RELATIVE_SPREAD = 0.50
MODEL_BOUNDS_TOLERANCE = 1e-8
MIN_TIME_VALUE = 0.01
NEAR_EX_DIVIDEND_DAYS = 7
PARITY_STRIKE_BAND = 0.05  # near-ATM band for put-call parity cross-check
PARITY_MIN_TOLERANCE = 0.15  # ignore penny spread/rounding noise below $0.15
# Strike scope is not defined here: app.py owns the one MIN/MAX_STRIKE_PCT
# constant (it also reports the value as policy in ConfigResponse/
# Parameters) and passes it into price_quote/analyze_snapshot below, so the
# reported scope and the executed scope can never drift apart (R12).
SURFACE_GRID: tuple[float, ...] = tuple(round(-0.20 + 0.01 * j, 2) for j in range(41))
MAX_BRIDGE_GAP = 0.05
MIN_SLICE_STRIKES = 3
INV_SQRT_2PI = 0.3989422804014327


# --- Option pricing and implied volatility


def bsm_price(option_type: str, s: float, k: float, t: float, r: float, q: float, sigma: float) -> float:
    d1 = (math.log(s / k) + (r - q + 0.5 * sigma * sigma) * t) / (sigma * math.sqrt(t))
    d2 = d1 - sigma * math.sqrt(t)
    if option_type == "C":
        return s * math.exp(-q * t) * ndtr(d1) - k * math.exp(-r * t) * ndtr(d2)
    return k * math.exp(-r * t) * ndtr(-d2) - s * math.exp(-q * t) * ndtr(-d1)


def bsm_gamma(s: float, k: float, t: float, r: float, q: float, sigma: float) -> float:
    d1 = (math.log(s / k) + (r - q + 0.5 * sigma * sigma) * t) / (sigma * math.sqrt(t))
    return math.exp(-q * t) * fast_pdf(d1) / (s * sigma * math.sqrt(t))


def fast_pdf(x: float) -> float:
    return INV_SQRT_2PI * math.exp(-0.5 * x * x)


def _price_bounds(option_type: str, s: float, k: float, t: float, r: float, q: float) -> tuple[float, float]:
    disc_s = s * math.exp(-q * t)
    disc_k = k * math.exp(-r * t)
    if option_type == "C":
        return max(0.0, disc_s - disc_k), disc_s
    return max(0.0, disc_k - disc_s), disc_k


def solve_iv(
    option_type: str, s: float, k: float, t: float, r: float, q: float, mid: float
) -> tuple[float | None, str | None]:
    def f(sigma: float) -> float:
        return bsm_price(option_type, s, k, t, r, q, sigma) - mid

    f_lo, f_hi = f(IV_LOW), f(IV_HIGH)
    if abs(f_lo) <= 1e-8:
        sigma = IV_LOW
    elif abs(f_hi) <= 1e-8:
        sigma = IV_HIGH
    elif f_lo * f_hi > 0:
        return None, "IV_NOT_BRACKETED"
    else:
        try:
            sigma = brentq(f, IV_LOW, IV_HIGH, xtol=IV_XTOL, rtol=IV_RTOL, maxiter=IV_MAXITER)
        except (RuntimeError, ValueError):
            return None, "IV_SOLVER_FAILED"

    if abs(bsm_price(option_type, s, k, t, r, q, sigma) - mid) > REPRICE_TOLERANCE:
        return None, "IV_SOLVER_FAILED"
    return sigma, None


def _price_and_scope_gate(
    quote: OptionQuote,
    *,
    pricing_spot: float,
    actual_spot: float,
    r: float,
    q: float,
    t: float,
    dte: int,
    min_calendar_dte: int,
    max_calendar_dte: int,
    min_strike_pct: float,
    max_strike_pct: float,
    invalid_model_reason: str | None = None,
) -> PricedQuote:
    """Shared quote-quality gate and BSM pricing (PRD 6.2 / ADR-0001 9.3),
    parameterized by which spot the pricing model actually uses versus the
    actual spot used for scope filtering -- Section 9.2 requires these two
    to never be conflated, even though the legacy path uses the same value
    for both. invalid_model_reason lets a caller with an unusable pricing
    context (e.g. INVALID_DIVIDEND_ADJUSTED_SPOT) still get the scope check
    for free, without a second copy of it."""
    strike = float(quote.strike)
    in_scope = (
        min_calendar_dte <= dte <= max_calendar_dte
        and min_strike_pct * actual_spot <= strike <= max_strike_pct * actual_spot
        and t > 0
    )
    if not in_scope:
        return PricedQuote(quote=quote, mid=None, iv=None, gamma=None, exclusion_reason="OUT_OF_SCOPE")
    if invalid_model_reason is not None:
        return PricedQuote(quote=quote, mid=None, iv=None, gamma=None, exclusion_reason=invalid_model_reason)

    # R12: _exposure_for below always multiplies by the fixed 100 in PRD 7's
    # formula -- it does not read quote.multiplier. A canonical record with
    # any other multiplier must not reach that formula silently; exclude by
    # the actual value, not only by whether a provider remembered to also
    # set the flag (the two could otherwise drift apart).
    if quote.multiplier != 100 or "NONSTANDARD_CONTRACT" in quote.flags:
        return PricedQuote(
            quote=quote, mid=None, iv=None, gamma=None, exclusion_reason="NONSTANDARD_CONTRACT"
        )

    bid, ask = quote.bid, quote.ask
    if (
        bid is None
        or ask is None
        or not math.isfinite(bid)
        or not math.isfinite(ask)
        or bid <= 0
        or ask < bid
    ):
        return PricedQuote(quote=quote, mid=None, iv=None, gamma=None, exclusion_reason="INVALID_BID_ASK")

    mid = (bid + ask) / 2
    if mid < MIN_MID:
        return PricedQuote(quote=quote, mid=mid, iv=None, gamma=None, exclusion_reason="LOW_MID")

    if (ask - bid) / mid > MAX_RELATIVE_SPREAD:
        return PricedQuote(quote=quote, mid=mid, iv=None, gamma=None, exclusion_reason="WIDE_SPREAD")

    lower, upper = _price_bounds(quote.option_type, pricing_spot, strike, t, r, q)
    if not (lower - MODEL_BOUNDS_TOLERANCE <= mid <= upper + MODEL_BOUNDS_TOLERANCE):
        return PricedQuote(quote=quote, mid=mid, iv=None, gamma=None, exclusion_reason="MODEL_PRICE_BOUNDS")

    if mid - lower <= MIN_TIME_VALUE:
        return PricedQuote(quote=quote, mid=mid, iv=None, gamma=None, exclusion_reason="LOW_TIME_VALUE")

    iv, error = solve_iv(quote.option_type, pricing_spot, strike, t, r, q, mid)
    if iv is None:
        return PricedQuote(quote=quote, mid=mid, iv=None, gamma=None, exclusion_reason=error)

    gamma = bsm_gamma(pricing_spot, strike, t, r, q, iv)
    return PricedQuote(quote=quote, mid=mid, iv=iv, gamma=gamma, exclusion_reason=None)


def price_quote(
    quote: OptionQuote,
    *,
    spot: float,
    r: float,
    q: float,
    valuation_at: datetime,
    min_calendar_dte: int,
    max_calendar_dte: int,
    min_strike_pct: float,
    max_strike_pct: float,
) -> PricedQuote:
    """Legacy continuous-yield BSM path (PRD 6.2), retained only for
    reproducing/comparing pre-ADR-0001 snapshots (ADR-0001 Section 2
    decision 6). New snapshots use price_quote_v2."""
    dte = calendar_dte(quote.expiration, valuation_at)
    t = year_fraction(quote.expiration, valuation_at)
    return _price_and_scope_gate(
        quote,
        pricing_spot=spot,
        actual_spot=spot,
        r=r,
        q=q,
        t=t,
        dte=dte,
        min_calendar_dte=min_calendar_dte,
        max_calendar_dte=max_calendar_dte,
        min_strike_pct=min_strike_pct,
        max_strike_pct=max_strike_pct,
    )


# --- Price timing and expiry inputs


def check_price_time_alignment(
    *,
    chain_asof: datetime | None,
    spot_asof: datetime | None,
    spot_asof_date: date | None,
    valuation_at: datetime,
    ex_at: datetime,
) -> str | None:
    """ADR-0001 Section 7.5: whether the chain's observed spot can safely
    be paired with one dividend event's ex_at for cash-PV adjustment.

    Returns "DIVIDEND_ALIGNMENT_UNVERIFIED" when source precision cannot
    determine which side of the event the spot was observed on, or None
    when it is unambiguously on one side. Raises ProviderError on a known
    cross-ex mismatch -- never silently fixed by guessing a timestamp,
    fetching a separate spot, or subtracting the dividend twice.
    """
    if chain_asof is not None and spot_asof is not None:
        if (chain_asof < ex_at) != (spot_asof < ex_at):
            raise ProviderError(
                "DIVIDEND_PRICE_TIME_MISMATCH",
                "Chain and spot timestamps disagree about which side of the ex-event they fall on",
            )
        return None

    if spot_asof_date is not None:
        if spot_asof_date < ex_at.date():
            if valuation_at > ex_at:
                raise ProviderError(
                    "DIVIDEND_PRICE_TIME_MISMATCH",
                    "A cum-dividend date-only spot cannot be paired with a post-ex-date valuation",
                )
            return None  # spot and valuation are both consistent with being pre-ex
        if spot_asof_date > ex_at.date():
            return None  # spot was observed after the ex-date: unambiguously ex-dividend

    return "DIVIDEND_ALIGNMENT_UNVERIFIED"


def build_expiry_pricing_context(
    expiration: date,
    valuation_at: datetime,
    actual_spot: float,
    r_cc: float,
    dividend_events: tuple[ResolvedDividend, ...],
    *,
    chain_asof: datetime | None = None,
    spot_asof: datetime | None = None,
    spot_asof_date: date | None = None,
) -> ExpiryPricingContext:
    """ADR-0001 Section 9.1: one cash-PV pricing context per in-scope
    expiration. An event is eligible only when valuation_at < ex_at <=
    expiry_at (Section 7.4); its cash amount is discounted to its payment
    instant when known, else to ex_at with a warning."""
    expiry_at = model_expiry_at_utc(expiration)
    t = year_fraction(expiration, valuation_at)

    warnings: list[str] = []
    used_event_ids: list[str] = []
    pv = 0.0
    for event in dividend_events:
        ex_at = dividend_ex_at(event.ex_date)

        # Alignment must be checked for every known event, not only the ones
        # still eligible for this expiry's PV sum -- an event already ex at
        # valuation_at is exactly the case that needs checking (Section 7.5:
        # a cum-dividend spot cannot be paired with a post-ex valuation), and
        # skipping it here would let that mismatch through undetected.
        alignment_warning = check_price_time_alignment(
            chain_asof=chain_asof,
            spot_asof=spot_asof,
            spot_asof_date=spot_asof_date,
            valuation_at=valuation_at,
            ex_at=ex_at,
        )
        if alignment_warning is not None and alignment_warning not in warnings:
            warnings.append(alignment_warning)

        if not (valuation_at < ex_at <= expiry_at):
            continue

        # Section 9.5: a modeling caution, not a trade/exercise signal.
        if (
            ex_at - valuation_at <= timedelta(days=NEAR_EX_DIVIDEND_DAYS)
            and "NEAR_EX_DIVIDEND" not in warnings
        ):
            warnings.append("NEAR_EX_DIVIDEND")

        payment_date = event.payment_date
        if payment_date is not None:
            discount_at = dividend_pay_at(payment_date)
        else:
            discount_at = ex_at
            if "DIVIDEND_PAYMENT_TIME_ASSUMED_AT_EX" not in warnings:
                warnings.append("DIVIDEND_PAYMENT_TIME_ASSUMED_AT_EX")

        tau = (discount_at - valuation_at).total_seconds() / SECONDS_PER_YEAR
        pv += float(event.amount) * math.exp(-r_cc * tau)
        used_event_ids.append(event.event_id)

    model_spot = actual_spot - pv
    status = "OK" if model_spot > 0 else "INVALID_DIVIDEND_ADJUSTED_SPOT"
    forward = model_spot * math.exp(r_cc * t)

    return ExpiryPricingContext(
        expiration=expiration,
        valuation_at=valuation_at,
        expiry_at=expiry_at,
        T=t,
        actual_spot=actual_spot,
        model_spot=model_spot,
        r_cc=r_cc,
        q_continuous=0.0,
        pv_dividends=pv,
        forward=forward,
        used_event_ids=tuple(used_event_ids),
        warnings=tuple(warnings),
        status=status,
    )


# --- Dividend parity diagnostics


def implied_dividend_pv(
    priced_quotes: tuple[PricedQuote, ...],
    context: ExpiryPricingContext,
) -> tuple[float, float] | None:
    """Estimate (median_implied_pv, tolerance) for one expiry from near-ATM
    put-call parity: PV_implied(K) = S - K * exp(-r*T) - (C_mid - P_mid).

    Returns None when fewer than MIN_SLICE_STRIKES liquid near-ATM call/put
    pairs exist for that expiry.
    """
    if context.status != "OK" or context.T <= 0 or context.actual_spot <= 0:
        return None
    pairs: dict[float, dict[str, PricedQuote]] = {}
    for pq in priced_quotes:
        if pq.quote.expiration != context.expiration or pq.exclusion_reason is not None or pq.mid is None:
            continue
        strike = float(pq.quote.strike)
        if abs(strike / context.actual_spot - 1.0) > PARITY_STRIKE_BAND:
            continue
        pairs.setdefault(strike, {})[pq.quote.option_type] = pq

    pvs: list[float] = []
    half_spreads: list[float] = []
    disc_factor = math.exp(-context.r_cc * context.T)
    for strike, legs in pairs.items():
        call, put = legs.get("C"), legs.get("P")
        if call is None or put is None or call.mid is None or put.mid is None:
            continue
        if call.quote.bid is None or call.quote.ask is None or put.quote.bid is None or put.quote.ask is None:
            continue
        pvs.append(context.actual_spot - strike * disc_factor - (call.mid - put.mid))
        half_spreads.append(0.5 * ((call.quote.ask - call.quote.bid) + (put.quote.ask - put.quote.bid)))

    if len(pvs) < MIN_SLICE_STRIKES:
        return None
    return median(pvs), max(PARITY_MIN_TOLERANCE, median(half_spreads))


def parity_dividend_warnings(
    priced_quotes: tuple[PricedQuote, ...],
    contexts: dict[date, ExpiryPricingContext],
) -> tuple[str, ...]:
    """Emit DIVIDEND_PARITY_DIVERGENCE if any expiry's scheduled pv_dividends
    disagrees with near-ATM put-call parity beyond bid-ask/rounding tolerance."""
    for ctx in contexts.values():
        estimate = implied_dividend_pv(priced_quotes, ctx)
        if estimate is not None:
            implied_pv, tolerance = estimate
            if abs(implied_pv - ctx.pv_dividends) > tolerance:
                return ("DIVIDEND_PARITY_DIVERGENCE",)
    return ()


# --- Cash-dividend quote pricing


def price_quote_v2(
    quote: OptionQuote,
    *,
    context: ExpiryPricingContext,
    min_calendar_dte: int,
    max_calendar_dte: int,
    min_strike_pct: float,
    max_strike_pct: float,
) -> PricedQuote:
    """ADR-0001 Section 9's cash-PV BSM approximation. Strike-scope
    filtering uses the actual spot (Section 9.2); pricing uses the shared
    per-expiry context's model spot and resolved continuous rate, q=0."""
    dte = calendar_dte(quote.expiration, context.valuation_at)
    invalid_model_reason = "INVALID_DIVIDEND_ADJUSTED_SPOT" if context.status != "OK" else None
    return _price_and_scope_gate(
        quote,
        pricing_spot=context.model_spot,
        actual_spot=context.actual_spot,
        r=context.r_cc,
        q=context.q_continuous,
        t=context.T,
        dte=dte,
        min_calendar_dte=min_calendar_dte,
        max_calendar_dte=max_calendar_dte,
        min_strike_pct=min_strike_pct,
        max_strike_pct=max_strike_pct,
        invalid_model_reason=invalid_model_reason,
    )


# --- GEX, positioning and volume


def _exposure_for(pq: PricedQuote | None, spot: float) -> float | None:
    if pq is None:
        return None
    oi, gamma = pq.quote.open_interest, pq.gamma
    if oi == 0:
        return 0.0
    if oi is not None and gamma is not None:
        return gamma * oi * 100 * spot * spot * 0.01
    return None


def build_gex(priced_quotes: tuple[PricedQuote, ...], spot: float) -> GexData:
    in_scope = [pq for pq in priced_quotes if pq.exclusion_reason != "OUT_OF_SCOPE"]
    strikes = sorted({pq.quote.strike for pq in in_scope})
    expirations = sorted({pq.quote.expiration for pq in in_scope})

    # Group the already-typed PricedQuote by side instead of extracting its
    # oi/gamma into a loose dict and rebuilding a typed GexCell from that.
    grid: dict[tuple[date, Decimal], dict[str, PricedQuote]] = {}
    for pq in in_scope:
        key = (pq.quote.expiration, pq.quote.strike)
        grid.setdefault(key, {})[pq.quote.option_type] = pq

    cells: list[list[GexCell | None]] = []
    for expiration in expirations:
        row: list[GexCell | None] = []
        for strike in strikes:
            sides = grid.get((expiration, strike))
            if sides is None:
                row.append(None)
                continue
            call_pq, put_pq = sides.get("C"), sides.get("P")
            call_exposure = _exposure_for(call_pq, spot)
            put_exposure = _exposure_for(put_pq, spot)
            if call_exposure is not None and put_exposure is not None:
                signed_proxy: float | None = call_exposure - put_exposure
                gross_exposure: float | None = call_exposure + put_exposure
                status = "COMPLETE"
            else:
                signed_proxy = None
                gross_exposure = None
                status = "INCOMPLETE"
            row.append(
                GexCell(
                    call_oi=call_pq.quote.open_interest if call_pq else None,
                    put_oi=put_pq.quote.open_interest if put_pq else None,
                    call_gamma=call_pq.gamma if call_pq else None,
                    put_gamma=put_pq.gamma if put_pq else None,
                    call_exposure=call_exposure,
                    put_exposure=put_exposure,
                    signed_proxy=signed_proxy,
                    gross_exposure=gross_exposure,
                    status=status,
                )
            )
        cells.append(row)

    return GexData(
        strikes=tuple(strikes), expirations=tuple(expirations), cells=tuple(tuple(r) for r in cells)
    )


def build_positioning_profiles(
    priced_quotes: tuple[PricedQuote, ...], spot: float, valuation_at: datetime
) -> tuple[PositioningProfile, ...]:
    """Build transparent expiry-specific OI/GEX/max-pain reference levels.

    OI walls use every in-scope quote with known OI. GEX peaks require a
    priced gamma. Max pain uses the standard expiration intrinsic payout and
    chooses the lowest strike when several strikes tie.
    """
    by_expiration: dict[date, list[PricedQuote]] = {}
    for pq in priced_quotes:
        if pq.exclusion_reason != "OUT_OF_SCOPE":
            by_expiration.setdefault(pq.quote.expiration, []).append(pq)

    profiles: list[PositioningProfile] = []
    for expiration in sorted(by_expiration):
        quotes = by_expiration[expiration]
        calls = [pq for pq in quotes if pq.quote.option_type == "C"]
        puts = [pq for pq in quotes if pq.quote.option_type == "P"]

        def wall(rows: list[PricedQuote]) -> tuple[Decimal | None, int | None]:
            usable = [pq for pq in rows if pq.quote.open_interest is not None]
            if not usable:
                return None, None
            chosen = min(usable, key=lambda pq: (-(pq.quote.open_interest or 0), pq.quote.strike))
            return chosen.quote.strike, chosen.quote.open_interest

        def gex_peak(rows: list[PricedQuote]) -> tuple[Decimal | None, float | None]:
            usable = [(pq, _exposure_for(pq, spot)) for pq in rows]
            usable = [(pq, value) for pq, value in usable if value is not None]
            if not usable:
                return None, None
            chosen = min(usable, key=lambda item: (-item[1], item[0].quote.strike))
            return chosen[0].quote.strike, chosen[1]

        call_wall_strike, call_wall_oi = wall(calls)
        put_wall_strike, put_wall_oi = wall(puts)
        call_gex_peak_strike, call_gex_peak_value = gex_peak(calls)
        put_gex_peak_strike, put_gex_peak_value = gex_peak(puts)

        strikes = sorted({pq.quote.strike for pq in quotes})
        max_pain_strike: Decimal | None = None
        max_pain_payout: float | None = None
        if strikes and all(pq.quote.open_interest is not None for pq in quotes):
            payouts = {
                strike: sum(
                    max(float(strike - k if pq.quote.option_type == "C" else k - strike), 0.0)
                    * (pq.quote.open_interest or 0)
                    * 100
                    for pq in quotes
                    if (k := pq.quote.strike) is not None
                )
                for strike in strikes
            }
            max_pain_strike = min(payouts, key=lambda strike: (payouts[strike], strike))
            max_pain_payout = payouts[max_pain_strike]

        profiles.append(
            PositioningProfile(
                expiration=expiration,
                dte=calendar_dte(expiration, valuation_at),
                call_wall_strike=call_wall_strike,
                call_wall_oi=call_wall_oi,
                put_wall_strike=put_wall_strike,
                put_wall_oi=put_wall_oi,
                call_gex_peak_strike=call_gex_peak_strike,
                call_gex_peak=call_gex_peak_value,
                put_gex_peak_strike=put_gex_peak_strike,
                put_gex_peak=put_gex_peak_value,
                max_pain_strike=max_pain_strike,
                max_pain_payout=max_pain_payout,
            )
        )
    return tuple(profiles)


def build_same_day_profile(
    priced_quotes: tuple[PricedQuote, ...],
    spot: float,
    valuation_at: datetime,
    min_strike_pct: float,
    max_strike_pct: float,
) -> PositioningProfile | None:
    """ADR-0006: open-interest walls and max pain for the expiration dated
    today, while it has not yet expired. Those contracts are outside the
    priced scope (0 DTE), so the profile carries no GEX peaks."""
    today = tuple(
        pq.model_copy(update={"exclusion_reason": None})  # in scope for open-interest levels only
        for pq in priced_quotes
        if calendar_dte(pq.quote.expiration, valuation_at) == 0
        and year_fraction(pq.quote.expiration, valuation_at) > 0
        and min_strike_pct * spot <= float(pq.quote.strike) <= max_strike_pct * spot
    )
    profiles = build_positioning_profiles(today, spot, valuation_at)
    if not profiles:
        return None
    # A reported OI of 0 counts as zero exposure even unpriced, which would
    # otherwise surface here as a meaningless 0.0 "peak".
    return profiles[0].model_copy(
        update=dict.fromkeys(("call_gex_peak_strike", "call_gex_peak", "put_gex_peak_strike", "put_gex_peak"))
    )


def build_volume_summary(priced_quotes: tuple[PricedQuote, ...]) -> VolumeSummary | None:
    """ADR-0006: call and put volume over the in-scope contracts and the
    three busiest strikes; None when the chain reports no volume at all."""
    by_strike: dict[Decimal, list[int]] = {}  # strike -> [call volume, put volume]
    for pq in priced_quotes:
        if pq.exclusion_reason != "OUT_OF_SCOPE" and pq.quote.volume is not None:
            side = 0 if pq.quote.option_type == "C" else 1
            by_strike.setdefault(pq.quote.strike, [0, 0])[side] += pq.quote.volume
    if not by_strike:
        return None
    busiest = sorted(by_strike.items(), key=lambda kv: (-sum(kv[1]), kv[0]))[:3]
    return VolumeSummary(
        call_volume=sum(v[0] for v in by_strike.values()),
        put_volume=sum(v[1] for v in by_strike.values()),
        top_strikes=tuple((float(strike), calls, puts) for strike, (calls, puts) in busiest),
    )


# --- IV surface construction


def _piecewise_linear(xs: list[float], ws: list[float], x: float) -> float | None:
    if x < xs[0] or x > xs[-1]:
        return None
    j = bisect_left(xs, x)  # xs: one point per strike, strictly increasing
    if xs[j] == x:
        return ws[j]
    if xs[j] - xs[j - 1] > MAX_BRIDGE_GAP:
        return None
    frac = (x - xs[j - 1]) / (xs[j] - xs[j - 1])
    return ws[j - 1] + frac * (ws[j] - ws[j - 1])


def _has_adjacent_block(grid_iv: list[list[float | None]]) -> bool:
    for row_index in range(len(grid_iv) - 1):
        row_a, row_b = grid_iv[row_index], grid_iv[row_index + 1]
        for col in range(len(row_a) - 1):
            if (
                row_a[col] is not None
                and row_a[col + 1] is not None
                and row_b[col] is not None
                and row_b[col + 1] is not None
            ):
                return True
    return False


_EMPTY_SURFACE = SurfaceData(
    status="INSUFFICIENT_DATA", k=SURFACE_GRID, expirations=(), dte=(), iv=None, observations=()
)


class _Slice(NamedTuple):
    """One expiration's usable (k, w, strike) points plus its fractional T."""

    t: float
    points: list[tuple[float, float, Decimal]]


def _build_surface_from_forwards(
    priced_quotes: tuple[PricedQuote, ...], time_and_forward: dict[date, tuple[float, float]]
) -> SurfaceData:
    """Shared surface-interpolation core (ADR-0001 9.4): the (T, forward)
    per expiry is the only thing that differs between the legacy
    continuous-yield path and the cash-PV path -- both must not recompute
    a forward independently here."""
    valid = [pq for pq in priced_quotes if pq.iv is not None]
    by_expiration: dict[date, list[PricedQuote]] = {}
    for pq in valid:
        by_expiration.setdefault(pq.quote.expiration, []).append(pq)

    slices: dict[date, _Slice] = {}
    for expiration, pqs in by_expiration.items():
        if expiration not in time_and_forward:
            continue
        t, f = time_and_forward[expiration]
        by_strike: dict[Decimal, dict[str, PricedQuote]] = {}
        for pq in pqs:
            by_strike.setdefault(pq.quote.strike, {})[pq.quote.option_type] = pq

        points: list[tuple[float, float, Decimal]] = []
        for strike, sides in by_strike.items():
            k_float = float(strike)
            side = "P" if k_float < f else "C"
            chosen = sides.get(side)
            if chosen is None or chosen.iv is None:
                continue
            k = math.log(k_float / f)
            points.append((k, chosen.iv * chosen.iv * t, strike))

        if len({s for _, _, s in points}) < MIN_SLICE_STRIKES:
            continue
        points.sort(key=lambda item: item[0])
        slices[expiration] = _Slice(t=t, points=points)

    usable_expirations = sorted(slices.keys())
    if len(usable_expirations) < 2:
        return _EMPTY_SURFACE

    grid_iv: list[list[float | None]] = []
    for expiration in usable_expirations:
        points = slices[expiration].points
        t = slices[expiration].t
        xs = [p[0] for p in points]
        ws = [p[1] for p in points]
        row = []
        for k_j in SURFACE_GRID:
            w = _piecewise_linear(xs, ws, k_j)
            row.append(math.sqrt(w / t) if w is not None else None)
        grid_iv.append(row)

    if not _has_adjacent_block(grid_iv):
        return _EMPTY_SURFACE

    observations = tuple(
        SurfaceObservation(
            expiration=expiration,
            strike=strike,
            k=k,
            dte=slices[expiration].t * 365,
            iv=math.sqrt(w / slices[expiration].t),
        )
        for expiration in usable_expirations
        for k, w, strike in slices[expiration].points
    )

    return SurfaceData(
        status="READY",
        k=SURFACE_GRID,
        expirations=tuple(usable_expirations),
        dte=tuple(slices[e].t * 365 for e in usable_expirations),
        iv=tuple(tuple(row) for row in grid_iv),
        observations=observations,
    )


def build_surface(
    priced_quotes: tuple[PricedQuote, ...], spot: float, r: float, q: float, valuation_at: datetime
) -> SurfaceData:
    """Legacy continuous-yield surface (retained for old-snapshot reproduction)."""
    expirations = {pq.quote.expiration for pq in priced_quotes if pq.iv is not None}
    time_and_forward = {}
    for expiration in expirations:
        t = year_fraction(expiration, valuation_at)
        time_and_forward[expiration] = (t, spot * math.exp((r - q) * t))
    return _build_surface_from_forwards(priced_quotes, time_and_forward)


def build_surface_v2(
    priced_quotes: tuple[PricedQuote, ...], contexts: dict[date, ExpiryPricingContext]
) -> SurfaceData:
    """ADR-0001 Section 9.4: use each expiry's own context forward, never
    recomputed independently here."""
    time_and_forward = {
        expiration: (context.T, context.forward)
        for expiration, context in contexts.items()
        if context.status == "OK"
    }
    return _build_surface_from_forwards(priced_quotes, time_and_forward)


# --- ADR-0005: gamma flip and vanna exposure

FLIP_GRID: tuple[float, ...] = tuple(round(-0.10 + 0.0025 * i, 4) for i in range(81))  # spot -10%..+10%


class ExposureLeg(NamedTuple):
    """One priced contract plus its expiry's pricing inputs: enough to
    re-price gamma or vanna at another spot with the same model."""

    option_type: str
    strike: float
    open_interest: int
    iv: float
    t: float
    r: float
    q: float
    pv_dividends: float


def bsm_vanna(s: float, k: float, t: float, r: float, q: float, sigma: float) -> float:
    """dDelta/dSigma per share, per 1.00 of volatility (same for calls and puts)."""
    sqrt_t = math.sqrt(t)
    d1 = (math.log(s / k) + (r - q + 0.5 * sigma * sigma) * t) / (sigma * sqrt_t)
    return -math.exp(-q * t) * fast_pdf(d1) * (d1 - sigma * sqrt_t) / sigma


def _leg_sign(leg: ExposureLeg) -> int:
    return 1 if leg.option_type == "C" else -1  # same call-minus-put convention as signed_proxy


def net_gex_at(legs: list[ExposureLeg], spot: float) -> float:
    """Signed GEX per 1% move if the underlying were at `spot`, each
    contract's IV held fixed (sticky strike). At the snapshot spot this is
    the same per-contract formula build_gex uses."""
    total = 0.0
    for leg in legs:
        model_spot = spot - leg.pv_dividends
        if model_spot > 0:
            gamma = bsm_gamma(model_spot, leg.strike, leg.t, leg.r, leg.q, leg.iv)
            total += _leg_sign(leg) * gamma * leg.open_interest * 100 * spot * spot * 0.01
    return total


def gamma_flip(legs: list[ExposureLeg], spot: float) -> float | None:
    """The spot level nearest `spot` where net GEX changes sign, searched
    over FLIP_GRID and linearly interpolated; None if it never changes sign."""
    # ponytail: pure-Python loop, ~1s for 9k contracts x 81 levels; vectorize with numpy if it grows.
    levels = [spot * (1 + m) for m in FLIP_GRID]
    values = [net_gex_at(legs, x) for x in levels]
    crossings: list[float] = []
    for i in range(len(levels) - 1):
        lo, hi, v_lo, v_hi = levels[i], levels[i + 1], values[i], values[i + 1]
        if v_lo == 0:
            crossings.append(lo)
        elif v_lo * v_hi < 0:
            crossings.append(lo + (hi - lo) * v_lo / (v_lo - v_hi))
    return min((abs(x - spot), x) for x in crossings)[1] if crossings else None


def after_rolloff(legs: list[ExposureLeg]) -> list[ExposureLeg]:
    """ADR-0006: the legs left once the nearest expiration (smallest t) expires."""
    nearest = min((leg.t for leg in legs), default=0.0)
    return [leg for leg in legs if leg.t > nearest]


def vanna_exposure_by_strike(legs: list[ExposureLeg], spot: float) -> dict[float, float]:
    """Signed vanna exposure (VEX): dollars of hedge (delta notional) change
    per +1 volatility point, calls positive and puts negative, by strike."""
    by_strike: dict[float, float] = {}
    for leg in legs:
        model_spot = spot - leg.pv_dividends
        if model_spot > 0:
            vanna = bsm_vanna(model_spot, leg.strike, leg.t, leg.r, leg.q, leg.iv)
            value = _leg_sign(leg) * vanna * leg.open_interest * 100 * spot * 0.01
            by_strike[leg.strike] = by_strike.get(leg.strike, 0.0) + value
    return by_strike


def build_gamma_profile(
    priced_quotes: tuple[PricedQuote, ...], contexts: dict[date, ExpiryPricingContext], spot: float
) -> GammaProfile:
    """ADR-0005 summary over every priced contract with IV and open interest."""
    legs = []
    expirations = set()
    for pq in priced_quotes:
        if pq.exclusion_reason is None and pq.iv is not None and pq.quote.open_interest is not None:
            c = contexts[pq.quote.expiration]
            expirations.add(pq.quote.expiration)
            legs.append(
                ExposureLeg(
                    pq.quote.option_type,
                    float(pq.quote.strike),
                    pq.quote.open_interest,
                    pq.iv,
                    c.T,
                    c.r_cc,
                    c.q_continuous,
                    c.pv_dividends,
                )
            )
    vex = vanna_exposure_by_strike(legs, spot)
    rest = after_rolloff(legs)
    return GammaProfile(
        rolloff_expiration=min(expirations) if rest else None,
        net_gex_after_rolloff=net_gex_at(rest, spot) if rest else None,
        gamma_flip_after_rolloff=gamma_flip(rest, spot) if rest else None,
        net_gex_at_spot=net_gex_at(legs, spot),
        gamma_flip=gamma_flip(legs, spot),
        vanna_exposure=sum(vex.values()),
        top_vanna_strikes=tuple(sorted(vex.items(), key=lambda kv: -abs(kv[1]))[:3]),
    )


# --- Quality counts and snapshot analysis


def build_quality_counts(
    priced_quotes: tuple[PricedQuote, ...], gex: GexData, source_row_count: int
) -> QualityCounts:
    in_scope = [pq for pq in priced_quotes if pq.exclusion_reason != "OUT_OF_SCOPE"]
    exclusion_counts = dict(Counter(pq.exclusion_reason for pq in priced_quotes if pq.exclusion_reason))
    return QualityCounts(
        source_rows=source_row_count,
        normalized_contracts=len(priced_quotes),
        in_scope_contracts=len(in_scope),
        valid_ivs=sum(1 for pq in priced_quotes if pq.iv is not None),
        known_oi_contracts=sum(1 for pq in in_scope if pq.quote.open_interest is not None),
        complete_gex_cells=sum(
            1 for row in gex.cells for cell in row if cell is not None and cell.status == "COMPLETE"
        ),
        exclusion_counts=exclusion_counts,
    )


def analyze_snapshot(
    contracts: tuple[OptionQuote, ...],
    *,
    spot: float,
    r: float,
    q: float,
    valuation_at: datetime,
    min_calendar_dte: int,
    max_calendar_dte: int,
    min_strike_pct: float,
    max_strike_pct: float,
    source_row_count: int,
) -> tuple[tuple[PricedQuote, ...], GexData, SurfaceData, QualityCounts]:
    priced = tuple(
        price_quote(
            c,
            spot=spot,
            r=r,
            q=q,
            valuation_at=valuation_at,
            min_calendar_dte=min_calendar_dte,
            max_calendar_dte=max_calendar_dte,
            min_strike_pct=min_strike_pct,
            max_strike_pct=max_strike_pct,
        )
        for c in contracts
    )
    gex = build_gex(priced, spot)
    surface = build_surface(priced, spot, r, q, valuation_at)
    quality = build_quality_counts(priced, gex, source_row_count)
    return priced, gex, surface, quality


def analyze_snapshot_v2(
    contracts: tuple[OptionQuote, ...],
    *,
    actual_spot: float,
    contexts: dict[date, ExpiryPricingContext],
    min_calendar_dte: int,
    max_calendar_dte: int,
    min_strike_pct: float,
    max_strike_pct: float,
    source_row_count: int,
) -> tuple[tuple[PricedQuote, ...], GexData, SurfaceData, QualityCounts]:
    """ADR-0001 Section 9: cash-PV BSM path. One context per expiry
    (M3.2) -- callers build `contexts` with build_expiry_pricing_context,
    one entry per expiration actually present in `contracts`."""
    priced = tuple(
        price_quote_v2(
            c,
            context=contexts[c.expiration],
            min_calendar_dte=min_calendar_dte,
            max_calendar_dte=max_calendar_dte,
            min_strike_pct=min_strike_pct,
            max_strike_pct=max_strike_pct,
        )
        for c in contracts
    )
    gex = build_gex(priced, actual_spot)
    surface = build_surface_v2(priced, contexts)
    quality = build_quality_counts(priced, gex, source_row_count)
    return priced, gex, surface, quality
