# ADR-0007: Market Calendar and Daily History for the Daily Run

**Status:** Accepted (2026-12-03)

## Problem

- **Holidays:** The agent runs `scripts/daily_heatmap.py` every weekday ([ADR-0004](ADR-0004-daily-heatmap-for-agents.md)). On a market holiday it fetches the chains anyway and reports the prior session as if it were today's.
- **No realized volatility:** The summary quotes implied volatility ([ADR-0006](ADR-0006-daily-summary-additions.md)) with nothing to compare it against.

## Decision

- **Two more Nasdaq endpoints, used by `scripts/daily_heatmap.py` only** (contract: [docs/calendar-and-history-source-contract.md](calendar-and-history-source-contract.md)):
  - `GET /api/market-info`: one request per run, before the chains.
  - `GET /api/quote/{symbol}/historical`: one request per symbol, for daily closes.
- **Holiday guard:** If Nasdaq's calendar shows no session today, the script writes a one-line `MARKET_CLOSED` notice to `exports/heatmap.md` and stops before any chain request.
- **Realized volatility:** Annualized close-to-close volatility over the last `20` completed sessions, printed on the volatility line with the farthest ATM IV minus realized.
- **Fail soft:** One attempt each, no retry. If either endpoint fails or its payload looks wrong, the run continues as before without the guard or the realized-volatility figure.
- **Backend and web app unchanged:** No backend module calls these endpoints. `--fixture` runs still make zero network requests.

## PRD / ADR Overrides

- **PRD Section 1** (*"additional live data providers"*): Allows these two endpoints on the same host for the daily script.
- **PRD Section 5.2** (*"Do not call a separate quote endpoint"*): Daily closes feed realized volatility only. Spot still comes from the option-chain payload and nothing else.
- **ADR-0004** (*"~4 Nasdaq requests"*): The daily run now makes about `7` (one calendar, two history, about four chain pages).

## Limits

- **Access:** Same unofficial host and the same personal-risk judgment as the chain endpoint ([docs/source-contract.md](source-contract.md)); the owner approved the extra requests on 2026-12-03. Technical verification is not permission.
- **Calendar evidence:** Verified on trading days only. The holiday and weekend responses have not been observed yet, so the guard uses the two session dates and proceeds when in doubt.
- **Realized volatility:** Uses unadjusted closes, so an ex-dividend day adds a small artificial move. It looks backward `20` sessions while IV looks forward; the difference is a rough comparison, not a tradable spread.
