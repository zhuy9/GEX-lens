# How to Read the GEX Heatmap

A plain-English reference for both **people** and **AI agents (Muse)** writing the daily summary.

## Quick Reference

- **Rows:** Strike prices (with approximate `SPX`/`NDX` equivalents on `SPY`/`QQQ`).
- **Columns:** Expiration dates from left (nearest) to right (`1–30` DTE).
- **Colors:** Green = positive/call gamma (damping); red = negative/put gamma (amplifying); darker = larger dollar exposure.
- **Markers:** Dashed lines for `spot` (blue), `gamma flip` (orange), and the `call wall` (green) and `put wall` (red) of today's expiration, or of the nearest priced expiration when none expires today. Out-of-window levels appear as `↑` / `↓` edge labels with `%` distance from spot.
- **Core rule:** GEX describes **expected move size/character (calm vs. fast)**, **never price direction**.

---

## 1. What Each Cell Measures

```text
GEX = gamma × open interest × 100 shares × spot² × 1%
```

- **Not trading volume:** Each cell is the estimated stock dollars that option dealers must buy or sell per `1%` spot move to stay delta-hedged.
- **Example:** A `$500M` cell means roughly `$500M` of hedging flow per `1%` move from that strike and expiration.
- **Sign convention:** Calls are counted `+` (green) and puts `-` (red). **Gross** mode in the web app sums absolute magnitudes without signs.

---

## 2. The Positioning Assumption

GEX signs depend on **who holds the other side of open interest**. Following the SqueezeMetrics convention:

- **Calls:** Assumed investors **sell** calls → market makers are **long** calls (`+` gamma).
- **Puts:** Assumed investors **buy** puts → market makers are **short** puts (`-` gamma).

Open interest alone does not prove who is long or short. This assumption works reasonably well on index ETFs (`SPY`, `QQQ`) most of the time, but can break down (e.g. heavy retail call-buying). Treat every interpretation below as conditional on this assumption holding.

---

## 3. Reading Levels & Colors

| Pattern | Typical Interpretation (if assumption holds) |
|---|---|
| Large **green** strike | Dealers are long gamma: they sell rallies and buy dips, damping moves. Above spot, often acts like resistance/a ceiling. |
| Large **red** strike | Dealers are short gamma: they buy rallies and sell dips, amplifying moves. Below spot, support that can accelerate quickly if broken. |
| Spot surrounded by **green** (net GEX > 0) | Mean-reverting, range-bound tape is more likely. |
| Spot surrounded by **red** (net GEX < 0) | Larger, trend-like moves in either direction are more likely. |
| **Call wall / Put wall** | Highest call / put **open interest** strike in one expiration (raw OI, not GEX). The daily summary lists today's expiration first when the chain has one ([ADR-0006](ADR-0006-daily-summary-additions.md)), then the nearest priced expiration. Commonly watched as magnet/resistance or support. |
| **Max pain** | Strike where total option payout at expiry is minimized. An accounting point, not a market force. |

---

## 4. Time Decay: Near Dates vs. Far Dates

At-the-money gamma scales roughly as `1 / sqrt(days left)`:

- **Near expirations dominate today:** The same open interest carries **~5× more gamma at 1 DTE than at 25 DTE**, concentrated tightly around spot.
- **Far-date clusters are latent:** A large cell weeks out signals heavy open interest whose hedging impact is small today but **grows as expiration approaches** (if spot stays near it).
- **Monthly/quarterly expirations (3rd Friday):** Often hold the largest columns. Price may "pin" near big strikes before expiry, then move more freely once that gamma rolls off.
- **Expiring levels:** A big strike expiring tomorrow disappears at tomorrow's close. Today's-expiration walls are gone after today's close and are never part of the GEX cells, gamma flip, or VEX (`1–30` DTE).

---

## 5. Gamma Flip & Vanna Exposure (VEX)

Both are computed across `1–30` DTE contracts ([ADR-0005](ADR-0005-gamma-flip-and-vanna.md)):

- **Environment & Gamma Flip:**
  - Re-sums total net GEX across a `-10%` to `+10%` spot scan (holding each contract's IV fixed).
  - **Positive gamma** (`net GEX at spot > 0`): hedging damps volatility; **negative gamma** (`< 0`): hedging amplifies moves.
  - **Gamma flip:** Nearest spot level where net GEX crosses zero (orange dashed line / edge label).
  - **Flip within `~0.5%` of spot:** Regime is fragile — a small move can flip hedging behavior.
  - **No flip within `±10%`:** Regime is unlikely to change during normal sessions.
  - **Roll-off line** (*"after <date> expires, all else equal"*, [ADR-0006](ADR-0006-daily-summary-additions.md)): The same two numbers recomputed without the nearest priced expiration. If the sign or the flip moves a lot, much of today's regime sits in contracts about to expire. It assumes spot, IV, and open interest stay as they are, so read it as *what is left*, not as a forecast.
- **Vanna Exposure (VEX):**
  - Measures delta-hedging dollars triggered per `+1` IV point change (call-positive, put-negative).
  - **VEX > 0:** Falling IV (post-event crush, calm drift up) **buys** stock; rising IV (sell-off) **sells** stock.
  - **VEX < 0:** Opposite flows.
  - Most relevant around scheduled catalysts (FOMC, CPI, earnings) and large expirations.
- **Limits:** Sticky-strike IV understates flip shifts during sharp sell-offs (when IV spikes), and `1–30` DTE totals will differ from full-chain vendor numbers.

---

## 6. What the Research Supports

| Claim | Evidence Strength |
|---|---|
| Short-gamma hedging trades with the move and adds intraday momentum | **Strong** — Baltussen, Da, Lammers, Martens (*JFE*, 2021): gamma hedging predicts last-30-min returns across 60+ futures markets. |
| Negative gamma correlates with momentum; positive with mean reversion | **Good** — Barbon & Buraschi, *"Gamma Fragility"* (2020–2021). |
| Stocks pin near high-OI strikes on expiration day | **Good** — Ni, Pearson, Poteshman (*JFE*, 2005): statistically above chance, though not guaranteed. |
| 0DTE options destabilize the broader market | **Weak** — Dim, Eraker, Vilkov (2024) found little evidence. *(This app excludes 0DTE.)* |
| Exact call/put wall levels hold as hard barriers | **Weak** — Popular trader heuristic, little formal support. |
| Exact zero-gamma flip, vanna, and charm pinpoints | **Practitioner rule of thumb** — Underlying positive/negative regime is supported; exact flip/VEX levels are mostly vendor commentary. |

---

## 7. Common Mistakes to Avoid

- Reading levels before the regime. Positive or negative gamma, and how fragile it is, says more about how the day is likely to trade than any single strike; start there.
- Expecting the largest green strike to pull price toward it. A big positive strike damps moves near it; that is not the same as attracting price from a distance.
- Reading a single stock (`AAPL`) with the same confidence as `SPY` or `QQQ`. Single-stock moves are driven mostly by company news and the index, and the positioning assumption (Section 2) breaks more often.
- Treating GEX as trading volume or directional order flow.
- Treating call/put walls or gamma flip as exact, guaranteed turning points.
- Ignoring expiration dates (tomorrow's big level vanishes after tomorrow's close).
- Forgetting pre-open timing (before 09:30 ET, prices are prior close; OI is overnight).
- Calling any GEX reading a buy/sell signal.

---

## 8. Daily Summary Recipe (for Muse)

- **Source of truth:** Read `exports/heatmap.md` (written by `scripts/daily_heatmap.py`). Always quote its exact numbers — never read numbers off the PNGs.
- **Before summarizing or attaching images**, apply the [current-run checks](../README.md#for-ai-agents-muse-daily-spy--qqq-heatmap). Never reuse old exports.
- **Synthetic check:** If `exports/heatmap.md` says `SYNTHETIC FIXTURE DATA`, state clearly that it is test data and do not present it as live market data.

Omit unavailable metrics, strikes and index equivalents. Never infer missing numbers.

**Checklist for each symbol (`SPY`, then `QQQ`):**

1. **Regime:** State `POSITIVE` or `NEGATIVE` gamma and quote the reported flip (`$`, `~SPX`/`~NDX`, `%` from spot). If the report says “no gamma flip within ±10% of spot”, repeat that instead of giving a level. Flag as *fragile* only if a reported flip is within `~0.5%` of spot. If the roll-off line shows the opposite sign, add that the regime changes once that expiration is gone.
2. **VEX:** One line on whether falling/rising IV triggers hedging buys or sells.
3. **Volatility:** Quote the nearest ATM IV, realized vol, and the one-sigma move (Section 9); skip what is absent. Leave slope, skew, and the volume line (Section 10) out of the summary unless the user asks.
4. **Key strikes & walls:** Name the largest positive strike above spot, largest negative strike below spot (with index equivalents), and the call/put walls of today's expiration when `exports/heatmap.md` lists one (otherwise the nearest priced expiration).
5. **Expirations:** Name the largest expiration by gross GEX; note if it expires this week or grows as it nears.
6. **Caveat:** One short line noting the positioning assumption and that it is research only.

**Template (target `< 150` words):**

```text
GEX daily, <date> (data: <data line>)

SPY $<spot> (~SPX <level>): <POSITIVE / NEGATIVE> gamma, <reported flip with available equivalents and distance, fragile if close | no gamma flip within ±10% of spot>.
VEX <value>: if IV falls, hedging <buys / sells>; if IV rises, the opposite.
IV <near>% (realized <rv>%); one-sigma ±$<move> by <date>.
Ceiling to watch $<strike> (~SPX <level>); fast-break support $<strike> (~SPX <level>).
Walls (<today's / nearest> expiration): call $<strike>, put $<strike>.
Biggest date: <expiration> (<n>d) <value> - <grows as it nears / expires this week>.

QQQ $<spot> (~NDX <level>): <same lines>

Assumes the usual market-maker positioning. Research only. Not financial advice.
```

---

## 9. Volatility Line

Read from the same IV surface the app draws ([ADR-0006](ADR-0006-daily-summary-additions.md)); absent when the surface has too little data.

- **ATM IV:** At-the-money implied volatility (annualized) for the nearest and the farthest expiration on the surface. A positive **slope** (far above near) is the usual calm shape; a negative slope means the market prices more movement right now than later.
- **One-sigma move:** `spot × ATM IV × sqrt(time to the nearest expiration)`. Roughly two times in three the option market expects spot to stay inside this band by that date. It is a size estimate from one IV, not a forecast.
- **Reading it with the levels:** A wall or flip well inside the one-sigma move is in play; one several moves away is unlikely to matter before that expiration.
- **Skew:** IV `5%` below the forward minus IV `5%` above, on the farthest expiration. Positive is normal for index ETFs (downside protection costs more); a rising value means more demand for puts.
- **Realized vol:** How much the ETF actually moved, annualized, over the last `20` completed sessions ([ADR-0007](ADR-0007-calendar-and-history-for-the-daily-run.md)); absent when that request failed. **IV minus realized** well above zero means options price more movement than the recent past delivered; near or below zero means the market has been moving at least as much as options imply. It compares a backward window with a forward one, so it is context, not a signal.
- **Pre-open caveat:** Before `09:30 ET` these IVs come from the prior close's option prices.

---

## 10. Volume Line

Contract volume as the chain reports it, summed over the same `1–30` DTE, `0.80x–1.20x` strike scope as the heatmap ([ADR-0006](ADR-0006-daily-summary-additions.md)).

- **What it is:** Contracts traded, not positions held. Open interest (and so GEX) only changes overnight; volume shows where trading happened.
- **Timing:** The source gives no volume timestamp. On a run before the `09:30 ET` open it is normally the **prior session's** volume; say so when quoting it.
- **Put/call ratio:** Put volume divided by call volume. It says which side traded more, not who bought or sold, so it is not a direction signal.
- **Busiest strikes:** Heavy volume at a strike that is not yet a big GEX strike can show up in the next day's open interest, or vanish if the trades were closed the same day.

---

## Sources

- SqueezeMetrics, *"Gamma Exposure"* white paper: [PDF](https://squeezemetrics.com/monitor/download/pdf/white_paper.pdf)
- Baltussen, Da, Lammers, Martens, *"Hedging Demand and Market Intraday Momentum"*, *Journal of Financial Economics* 142 (2021): [PDF](https://www3.nd.edu/~zda/intramom.pdf)
- Barbon & Buraschi, *"Gamma Fragility"*: [paper page](https://abarbon.com/papers/gamma-fragility)
- Ni, Pearson, Poteshman, *"Stock Price Clustering on Option Expiration Dates"*, *JFE* (2005): [summary](https://scholars.hkbu.edu.hk/en/publications/stock-price-clustering-on-option-expiration-dates-3/)
- Avellaneda, Kasyan, Lipkin, stock pinning model: [slides](https://math.nyu.edu/inmemoriam/avellaneda/PinningSlides.pdf)
- Dim, Eraker, Vilkov, *"0DTEs: Trading, Gamma Risk and Volatility Propagation"* (2024): [review](https://harbourfrontquant.substack.com/p/the-rise-of-0dte-options-cause-for)
