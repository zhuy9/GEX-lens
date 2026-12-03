# Nasdaq Market Calendar and Daily History Source Contract (ADR-0007)

## Current Status (as of 2026-12-03)

**Technical verification: PASS for the fields listed below, on trading days only.** This document records only what was directly observed in real samples.

**Access authorization: a personal risk judgment, not a granted permission.** Same host and URL family as the option-chain endpoint ([source-contract.md](source-contract.md)), with the same headers (`User-Agent`, `Accept`) and no authentication. The owner approved these extra requests for the daily script on 2026-12-03. That is a risk decision the owner made for themself, not a claim that Nasdaq permits it.

Raw samples are stored under `docs/samples/` (git-ignored, never committed or redistributed).

Only `scripts/daily_heatmap.py` calls these endpoints: one attempt each, no retry, and any failure leaves the run as it was before ADR-0007.

## 1. Market Calendar

```
GET https://api.nasdaq.com/api/market-info
```

No query parameters. Samples: `market-info-2026-12-03.json` (Thursday `00:26 ET`, a trading day, before the pre-market session) and a second read at `01:15 ET` with the same values.

| Path | Observed value | Used |
|---|---|---|
| `status.rCode` | `200` | Yes: any other value means no guard |
| `data.trade_Date` | `"2026-12-02T00:00:00"` (the last session, Wednesday) | Yes |
| `data.nextTradeDate` | `"Dec 3, 2026"` (text, no ISO twin in the payload) | Yes |
| `data.clndr_dt` | `"2026-12-03T00:00:00"` (the calendar date of the request) | No |
| `data.isBusinessDay` | `true` | No: which date it describes is not established |
| `data.previousTradeDate` / `data.prevTrdDTRaw` | `"Dec 1, 2026"` / `"2026-12-01T00:00:00"` | No |
| `data.marketIndicator`, `data.mrktStatus` | `"Market Closed"`, `"Closed"` | No |
| `data.marketOpeningTime`, `data.marketClosingTime` and the pre/after-hours times | Still dated `Dec 2, 2026` at `01:15 ET` on Dec 3 | No |

**Guard rule:** today (New York date) has a session when it equals `trade_Date` or `nextTradeDate`. In the overnight sample, today matched `nextTradeDate`. Once the session fields roll forward, today is expected to match `trade_Date`; the rule holds either way.

**Not yet observed:**

- The payload during the pre-market, the regular session, and after the close, including when `trade_Date` rolls to today.
- The payload on a market holiday or a weekend. The rule assumes neither date equals a non-trading day; if that assumption is wrong the guard never fires and the run behaves as before.
- Any failure envelope.

If either date is missing or does not parse, the script treats the day as a session and proceeds.

## 2. Daily History

```
GET https://api.nasdaq.com/api/quote/{symbol}/historical?assetclass=etf&fromdate=YYYY-MM-DD&todate=YYYY-MM-DD&limit=40
```

Samples: `spy-historical-2026-12-03.json` and `qqq-historical-2026-12-03.json` (both fetched Dec 3 before the open).

| Path | Observed value |
|---|---|
| `status.rCode` | `200` |
| `data.totalRecords` | `31` (SPY, `fromdate=2026-10-20`), `32` (QQQ, `fromdate=2026-10-19`); equal to the row count both times |
| `data.tradesTable.rows[]` | One row per session, **newest first** |
| `rows[].date` | `"12/02/2026"` (`MM/DD/YYYY`) |
| `rows[].close` | `"738.86"`, `"666.26"`: plain decimal strings for both ETFs, no `$` |
| `rows[].open`, `high`, `low` | Decimal strings, up to four decimals (`"736.7525"`) |
| `rows[].volume` | `"34,491,070"` (comma-separated) |
| `data.tradesTable.asOf` | `null` |

- **`fromdate` / `todate` are honored:** the oldest row matched `fromdate` in both samples.
- **`limit=40`** did not truncate a 45-day window (`31`–`32` rows).
- **Used:** `date` and `close` only. The script drops any row dated today, since a same-day close is not final, and needs `21` earlier closes for `20` returns.

**Not yet observed:**

- A row for the current session while the market is open.
- Stock symbols (`assetclass=stocks`); only `SPY` and `QQQ` were sampled, and the script requests only those two.
- Whether closes are adjusted for dividends. They are treated as unadjusted.
- Any failure envelope.
