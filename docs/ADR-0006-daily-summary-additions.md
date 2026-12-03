# ADR-0006: Daily Summary Additions (Same-Day Walls, Volatility, Roll-Off, Volume)

**Status:** Proposed (2026-12-03; owner to confirm)

## Problem

The owner reads GEX Lens mainly through the agent's daily run ([ADR-0004](ADR-0004-daily-heatmap-for-agents.md)). That summary leaves out four facts the fetched chain already holds:

- **Today's expiration:** On the morning run the walls describe the next expiration (`1` DTE), while the contracts expiring today are excluded.
- **Volatility:** The IV surface is computed, but the summary quotes no IV number.
- **Roll-off:** Nothing shows how the gamma regime changes once the nearest expiration expires.
- **Volume:** Per-contract volume is stored and never read.

## Decision

- **No new inputs:** Every addition uses the snapshot already collected. No new endpoints, requests, or dependencies.
- **Same-day walls (`build_same_day_profile` in `backend/analytics.py`):**
  - For the expiration dated today (calendar DTE `0`) that has not yet reached `16:00 ET`, report the call wall, put wall, and max pain from raw open interest inside the usual `0.80x–1.20x` strike band.
  - Saved as optional `same_day_positioning` on `DashboardResponseV2`. These contracts stay unpriced: no IV, gamma, GEX cell, gamma flip, or VEX.
  - `scripts/daily_heatmap.py` prints the same-day walls and draws them as the wall markers when present; otherwise it uses the nearest in-scope expiration as before.
- **Volatility line (`scripts/daily_heatmap.py`, read from the saved surface):** At-the-money IV for the nearest and farthest surface expirations, their difference (slope), the one-sigma expected move to the nearest (`spot × IV × sqrt(T)`), and a `±5%` log-moneyness skew on the farthest.
- **Roll-off (`build_gamma_profile`):** Net GEX at spot and the gamma flip recomputed without the nearest priced expiration, saved as optional fields on `gamma_profile` ([ADR-0005](ADR-0005-gamma-flip-and-vanna.md)).
- **Volume (`backend/analytics.py`):** Call and put volume totals, their ratio, and the busiest strikes across the in-scope chain, saved as an optional field on the dashboard.
- **Web app:** Unchanged for now. The new fields are optional, so older snapshots and the current frontend stay valid.

## PRD Overrides

- **PRD Section 3** (*"Exclude 0DTE"*): Allowed for open-interest walls and max pain only. The priced scope (IV, GEX, flip, VEX, surface) stays `1–30` DTE.
- **PRD Section 7** (*"Do not infer support/resistance levels"*): Same-day walls fall under the wall override already approved in ADR-0004.
- **PRD Section 1** (*"exactly two analytical views"*): Adds summary facts only; no new chart.

## Limits

- **Open interest timing:** Open interest updates overnight, so same-day walls show positions held into today, not today's trading.
- **Expected move:** A one-sigma BSM figure from one ATM IV. It is a size estimate, not a forecast or a range guarantee.
- **Roll-off:** Assumes nothing else changes: same spot, IV, and open interest. New positions opened before expiry are not known.
- **Volume:** The chain gives no volume timestamp. Before the `09:30 ET` open the figure is normally the prior session's.
- **Research only:** None of these is a trading signal.
