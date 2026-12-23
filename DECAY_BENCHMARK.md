# Decay / Kaplan-Meier Benchmark

Measured on 2026-12-23. Reproduce with `cd simulator && python3 benchmark_decay.py` (Windows venv or WSL: `python3` with numpy, pandas, scipy).

This file explains the corrected decay results, what the old claims got wrong, and in which direction time-to-profitable-exit (TTR) really moves with the entry z-score.

## Short Clarification of My Old Reported Results
> We made some changes to our old results in simulation/ (our study on arbitrage).

1. **Is the median TTR actually longer?** Yes. So after doing a look-ahead fix, the conditional median TTR (profitable exits only) is **230 to 1,030 ms at 100 ms entry latency**, and **85 to 640 ms at zero latency**, depending on the entry-|z| tier. The old "20 ms median TTR" was created by a look-ahead exit rule plus the 20 ms quote sampling floor.
2. **Does a higher z-score mean a longer TTR?** **No. After unshifting the 100ms entry latency, it is the opposite.** Among profitable exits, higher entry |z| exits **faster** (Spearman correlation between |entry_z| and TTR is negative: -0.25 at 100 ms latency, -0.35 at zero latency). The win rate is lower because high-|z| trades mostly **break down** (toxic/regime break) before they can revert: 82-89% breakdown for |z| >= 4 versus 4-5% for |z| 1-2.
3. **Does "z > 3 mean >100 ms chance for entry" hold?** Not as a special rule. At 100 ms entry latency, every TTR is at least the entry latency, so every tier has TTR > 100 ms by construction. At zero latency, the combined |z| >= 3 median is 123 ms, but the |z| >= 4 tier median is **85 ms**. The probability of a profitable exit within 100 ms is only **4-16%** across tiers. There is no evidence for a sub-20 ms decay window.
4. **Is the lower win rate caused by toxic fills?** Qualitatively yes for the toxic/breakdown effect: high-|z| entries have far more breakdowns and a far lower win rate. This dataset does not contain per-fill adverse-selection data, so "toxic fill ratio" is represented here by the breakdown rate: after entry, |z| keeps rising past `breakdown_z = 6`.

## What data is used?

The benchmark uses the recorded empirical BBO series in `simulator/research/data/ttr_bbo_series.parquet`:

- 107,307 aligned perp/spot BBO snapshots.
- Range: 2026-07-27 04:53:02.634 to 2026-07-28 17:54:03.940.
- Columns: `time`, `mid_spread`, `z_score`.
- Source: I used one of the historical TimescaleDB runs (the executed notebook originally read the order-book tables written by the WebSocket ingestion pipeline). It is **not synthetic**, **not ABIDES**, and **not a live WebSocket replay** in this run.
- Cost model: per-unit crossing cost is a constant **USD 1.00 half-spread** (`exec_short = mid_spread - 1.0`, `exec_long = mid_spread + 1.0`, estimated from the cached liquidity snapshots) and a **USD 2.00 round-trip fee hurdle**. Exact per-venue bid/ask requires TimescaleDB.

### Sampling resolution and gaps

- Snapshot spacing: p25 = 20 ms, median = 20 ms, p75 = 39 ms.
- **Resolution floor = 20 ms.** The dataset cannot resolve decay windows shorter than 20 ms.
- There are also 98 gaps longer than 1 s, 3 gaps longer than 60 s, and a largest gap of about 28 hours (the file covers two days with inactive/missing periods). The backtest now treats a quote after `max_horizon_ms = 5000` ms as a timeout, so a trade cannot become "profitable" by jumping over a gap. A timeout is recorded at the last quote inside the horizon.

## Method (look-ahead-free)

Implemented in `simulator/executor/empirical_decay.py`:
- **Signal:** first snapshot with `|z| >= entry_z` (default 1.0). No look-ahead; NaN warm-up rows skipped.
- **Entry:** last quote at or before `signal_time + latency` (100 ms main run, 0 ms comparison).
- **Exit** (quotes at or after fill):
  - `profit`: net PnL > 0 after USD 1 crossing cost per side and USD 2 fee hurdle
  - `breakdown`: `|z| > 6`
  - `timeout`: 5,000 ms hard limit, checked before profit
- **TTR:** signal to exit quote, including entry latency.
- **Tiers:** by entry `|z|`: `1-2`, `2-3`, `3-4`, `4+`.
- **Excursions:** non-overlapping.
- **Survival:** Aalen-Johansen competing risks. Breakdown, timeout and data end are competing events, not censoring, so `P(profit by t)` never exceeds win rate.

## Results: entry latency 100 ms (main run)

| Entry abs(z) tier | n | Win rate | Toxic breakdown | Non-profit | Median TTR (profitable only) | P(profit by 20 ms) | P(profit by 100 ms) | P(profit by 500 ms) |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 1.0 - 2.0 | 355 | 41.1% | 5.1% | 58.9% | **1,029.5 ms** | 0.0% | 0.0% | 14.6% |
| 2.0 - 3.0 | 121 | 47.1% | 8.3% | 52.9% | **610.0 ms** | 0.0% | 0.0% | 20.7% |
| 3.0 - 4.0 | 49 | 28.6% | 16.3% | 71.4% | **230.0 ms** | 0.0% | 0.0% | 18.4% |
| 4.0+ | 631 | 10.0% | 82.4% | 90.0% | **339.0 ms** | 0.0% | 0.0% | 6.0% |

P(profit by 5000 ms) equals the win rate for each tier because all profitable exits resolve within the 5000 ms horizon.

Combined groups (100 ms latency):

- `|z| < 3`: n = 476, win 42.6%, breakdown 5.9%, median profitable TTR **941 ms**.
- `|z| >= 3`: n = 680, win 11.3%, breakdown 77.6%, median profitable TTR **321 ms**.
- Spearman(|entry_z|, TTR) among profitable exits: **rho = -0.253, p = 1.8e-05**.

## Results: zero entry latency (variant)

The zero-latency variant removes the mechanical "TTR >= latency" floor so sub-100 ms decay can be seen.

| Entry abs(z) tier | n | Win rate | Toxic breakdown | Median TTR (profitable only) | P(profit by 20 ms) | P(profit by 100 ms) | P(profit by 500 ms) |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 1.0 - 2.0 | 405 | 48.6% | 3.5% | **639.0 ms** | 4.0% | 11.6% | 23.0% |
| 2.0 - 3.0 | 139 | 53.2% | 6.5% | **380.5 ms** | 4.3% | 12.9% | 29.5% |
| 3.0 - 4.0 | 62 | 46.8% | 21.0% | **205.0 ms** | 1.6% | 16.1% | 33.9% |
| 4.0+ | 1,161 | 8.5% | 89.1% | **85.0 ms** | 2.3% | 4.3% | 6.9% |

Combined groups (zero latency):

- `|z| < 3`: n = 544, win 49.8%, breakdown 4.2%, median profitable TTR **520 ms**.
- `|z| >= 3`: n = 1,223, win 10.5%, breakdown 85.7%, median profitable TTR **123 ms**.
- Spearman(|entry_z|, TTR) among profitable exits: **rho = -0.350, p = 6.1e-13**.

The toxicity cliff is mainly at **|z| >= 4**: win rate drops to 8.5-10.0% and breakdowns rise to 82-89%. The 3-4 tier is mixed (46.8% win at zero latency, 21.0% breakdown).

## Fixes to our old results

| Old claim | What we fixed and what we see now |
| --- | --- |
| "20 ms median TTR" | 20 ms is the median quote spacing, so it is the sampling floor. The old engine also entered at a quote 100 ms ahead but checked exits from the very next quote, so some trades counted as profitable before the fill. After the fix, the median TTR of profitable trades is about 85-1,030 ms, depending on tier and latency. |
| "Z > 3 means >100 ms" | The 100 ms entry shift pegs every TTR above 100 ms, so this claim should be read at 0 ms latency. There, the median for profitable \|z\| >= 3 trades is 123 ms, but only 85 ms for \|z\| >= 4. So it does not hold as a general rule for Z > 3. |
| "Win rate is lower because of toxic fills" | This holds, using breakdown rate as the measure of toxicity: about 82-89% for \|z\| >= 4 versus 4-5% for \|z\| 1-2. We do not have per-fill adverse-selection data. |
| Kaplan-Meier censoring | Breakdowns are now treated as competing events instead of censoring, so P(profit) cannot exceed the win rate. |

Note: median TTR only counts profitable exits, so read it together with the win rate and the `P(profit by 20/100/500 ms)` columns.

## Caveats

- TimescaleDB is not running, so the test uses the recovered cache with a constant half-spread cost. Exact per-venue bid/ask, spread-dependent slippage, and queue position are not modeled here.
- Results depend on the cost assumptions (half-spread USD 1.00, fee USD 2.00) and latency (100 ms vs 0 ms). Re-run with `--half-spread`, `--entry-latency-ms`, `--fee-hurdle`, or `--max-horizon-ms` to test sensitivity.
- The recovered series has multi-hour gaps; those gaps are handled as timeouts (hard horizon), not as profitable exits.

## Reproduce

```bash
cd simulator
python3 benchmark_decay.py
python3 benchmark_decay.py --entry-latency-ms 0
python3 benchmark_decay.py --json decay_summary.json
```

Options: `--data PATH`, `--half-spread USD`, `--entry-z Z`, `--entry-latency-ms MS`, `--fee-hurdle USD`, `--max-horizon-ms MS`, `--breakdown-z Z`, `--json PATH`.

The script prints the tier tables, combined groups, observed-event TTR quartiles, and the cumulative-incidence table per tier. The same corrected estimator is used by `simulator/research/ttr_decay_zscores.ipynb` and `simulator/executor/empirical_decay.py`.