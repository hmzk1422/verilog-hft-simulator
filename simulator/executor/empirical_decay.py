"""
empirical_decay.py
==================
Empirical decay rate analysis for cross-exchange arbitrage opportunities.

This module implements the economic Time-to-Profitable-Exit (TTR) analysis
that measures how long arbitrage opportunities last before decaying below
profitability thresholds.

Key Concepts:
--------------
- **TTR (Time-to-Profitable-Exit)**: Time from the signal (threshold
  crossing) until the spread has moved far enough that the position can be
  closed at a net profit after fees and crossing costs.

- **Kaplan-Meier / Cumulative Incidence**: Trades that end without a
  profitable exit (breakdown, timeout, data end) are *competing events*
  that end the trade. The cumulative-incidence estimator (Aalen-Johansen,
  the competing-risks generalization of Kaplan-Meier) counts them as
  competing events instead of dropping them or treating them as independent
  censoring. This avoids the upward bias of plain KM when breakdowns are
  informative.

- **Z-Score Tiers**: Compare decay rates at different *entry-time* signal
  strengths (the |z| observed when the signal fires, which is known at
  decision time). We do NOT tier on the future peak z, because that would
  use information unavailable when the trade is entered.

- **Exit Reasons**:
  - profit: spread converged enough to close at a net profit
  - breakdown: spread diverged past `breakdown_z` (toxic / regime break)
  - timeout: `max_horizon_ms` elapsed without a profitable exit

No-lookahead contract of `run_economic_backtest`:
-----------------------------------------------
1. Signals are taken at the first timestamp where |z| >= entry_z. The
   threshold crossing is observable in real time (the rolling median/MAD in
   `preprocessing.prepare_signals` uses only past and current data).
2. The entry fills at the *last quote at or before*
   `signal_time + entry_latency_ms` (a conservative backward as-of lookup).
   The model never picks a future quote when filling.
3. The exit loop starts only at a quote at or after the entry fill. A trade
   can never be reported as profitable before the capital is deployed, and
   TTR is measured from the signal timestamp to the exit timestamp
   (so it includes the entry latency).
4. Z tiers use `entry_z` (known at signal time), not the future peak z.

Non-profitable outcomes are kept in the dataset (event=False) and handled
as competing events by the cumulative-incidence estimator, not dropped.

Usage:
------
    from executor.empirical_decay import run_economic_backtest, kaplan_meier

    df_events = run_economic_backtest(
        df_signals,
        entry_z=1.0,
        entry_latency_ms=100,
        fee_hurdle_usd=2.0,
        max_horizon_ms=5000,
        breakdown_z=6.0,
    )
    km = kaplan_meier(df_events['ttr_ms'].values,
                      df_events['event_observed'].values)

References:
-----------
- Kaplan, E. L., & Meier, P. (1958). Nonparametric estimation from
  incomplete observations. Journal of the American Statistical
  Association.
"""

from typing import Dict

import numpy as np
import pandas as pd

# Z-tier edges used by generate_economic_report (absolute entry z).
Z_TIER_BINS = [1.0, 2.0, 3.0, 4.0, np.inf]
Z_TIER_LABELS = ['1.0 - 2.0', '2.0 - 3.0', '3.0 - 4.0', '4.0+']


# =====================================================================
# 1. ECONOMIC TTR ENGINE (LOOKAHEAD-FREE)
# =====================================================================
def run_economic_backtest(
    df,
    entry_z=1.0,
    entry_latency_ms=0.0,
    fee_hurdle_usd=20.0,
    max_horizon_ms=5000,
    breakdown_z=6.0,
):
    """Backtest the TTR of each z-score excursion without lookahead.

    Parameters
    ----------
    df : DataFrame
        Must contain `time` (sorted, increasing), `z_score`,
        `exec_short_spread` (sell perp / buy spot, crossing the spread)
        and `exec_long_spread` (buy perp / sell spot, crossing the spread).
        Rows with non-finite `z_score` are ignored (warm-up period).
    entry_z : float
        Absolute z-score threshold that defines a signal.
    entry_latency_ms : float
        Signal-to-fill latency in milliseconds. The fill uses the last
        quote at or before `signal_time + entry_latency_ms`.
    fee_hurdle_usd : float
        Round-trip fee/cost hurdle in quote currency per 1 unit of the asset.
    max_horizon_ms : float
        Maximum holding horizon. A quote past the horizon resolves the trade
        as `timeout` (a competing event); it cannot become a profit later.
    breakdown_z : float
        If |z| exceeds this after the fill, the trade is a `breakdown`
        (competing event; the spread relationship is broken/toxic).

    Returns
    -------
    DataFrame with one row per excursion:
        entry_z, peak_z_score (diagnostic only), excursion_type,
        entry_time, fill_time_ms, ttr_ms, net_pnl_usd, exit_reason,
        event_observed (True only for `profit`).
    """
    required = {'time', 'z_score', 'exec_short_spread', 'exec_long_spread'}
    missing = required.difference(df.columns)
    if missing:
        raise ValueError(
            f"run_economic_backtest missing columns: {sorted(missing)}"
        )
    if len(df) == 0:
        return pd.DataFrame(columns=[
            'entry_z', 'peak_z_score', 'excursion_type', 'entry_time',
            'fill_time_ms', 'ttr_ms', 'net_pnl_usd', 'exit_reason',
            'event_observed',
        ])

    df = df.sort_values('time') if not df['time'].is_monotonic_increasing else df
    timestamps = df['time'].values
    z = df['z_score'].values.astype(float)
    exec_short = df['exec_short_spread'].values.astype(float)
    exec_long = df['exec_long_spread'].values.astype(float)
    latency_delta = np.timedelta64(
        int(round(float(entry_latency_ms) * 1_000_000)), 'ns'
    )
    n = len(df)
    events = []
    i = 0
    while i < n:
        # NaN/Inf z is warm-up or stale feed: it is not a signal.
        if not np.isfinite(z[i]) or abs(z[i]) < entry_z:
            i += 1
            continue

        signal_time = timestamps[i]
        excursion_type = 1 if z[i] >= entry_z else -1  # 1: short perp/long spot

        # Conservative fill: the last quote observable at or before arrival.
        # `side='right' - 1` avoids selecting a future quote.
        target_time = signal_time + latency_delta
        fill_idx = int(np.searchsorted(timestamps, target_time, side='right') - 1)
        fill_idx = max(fill_idx, i)  # a fill cannot happen before the signal
        if not np.isfinite(z[fill_idx]):
            i += 1
            continue
        entry_fill = (
            exec_short[fill_idx] if excursion_type == 1 else exec_long[fill_idx]
        )
        if not np.isfinite(entry_fill):
            i += 1
            continue

        entry_z_val = float(z[i])
        peak_z = abs(entry_z_val)
        # Exit can only be evaluated on quotes at or after the fill.
        j = max(fill_idx, i + 1)
        outcome = None  # (reason, exit_idx, net_pnl, next_scan_idx)

        def exit_pnl(idx):
            exit_pay = (
                exec_long[idx] if excursion_type == 1 else exec_short[idx]
            )
            if not np.isfinite(exit_pay):
                return np.nan
            if excursion_type == 1:
                return entry_fill - exit_pay - fee_hurdle_usd
            return exit_pay - entry_fill - fee_hurdle_usd

        while j < n:
            elapsed_ms = (timestamps[j] - signal_time) / np.timedelta64(1, 'ms')

            # Hard horizon rule: once the quote is past max_horizon_ms, the
            # trade is a timeout. It cannot become a profit on a later quote
            # (for example after a multi-hour gap in the data). Resolve the
            # timeout at the last quote inside the horizon.
            if elapsed_ms > max_horizon_ms:
                k = max(j - 1, fill_idx)
                outcome = ('timeout', k, exit_pnl(k), j)
                break

            if np.isfinite(z[j]):
                peak_z = max(peak_z, abs(z[j]))
            net_pnl = exit_pnl(j)

            if np.isfinite(net_pnl) and net_pnl > 0:
                outcome = ('profit', j, net_pnl, j + 1)
                break
            if np.isfinite(z[j]) and abs(z[j]) > breakdown_z:
                outcome = ('breakdown', j, net_pnl, j + 1)
                break
            j += 1

        if outcome is None:
            # Data ran out before resolution: timeout (competing event),
            # do not drop silently.
            k = n - 1
            outcome = ('timeout', k, exit_pnl(k), n)

        reason, exit_idx, net_pnl, next_idx = outcome
        ttr_ms = (
            (timestamps[exit_idx] - signal_time) / np.timedelta64(1, 'ms')
        )
        fill_time_ms = (
            (timestamps[fill_idx] - signal_time) / np.timedelta64(1, 'ms')
        )

        events.append({
            'entry_z': entry_z_val,
            'peak_z_score': float(peak_z),   # diagnostic only, not a tier key
            'excursion_type': excursion_type,
            'entry_time': signal_time,
            'fill_time_ms': float(fill_time_ms),
            'ttr_ms': float(ttr_ms),
            'net_pnl_usd': float(net_pnl) if np.isfinite(net_pnl) else np.nan,
            'exit_reason': reason,
            'event_observed': reason == 'profit',  # False => competing event
        })

        # Non-overlapping excursions: continue after the exit (or after the
        # first quote past the horizon for a timeout across a data gap).
        i = next_idx

    return pd.DataFrame(events)


# =====================================================================
# 2. KAPLAN-MEIER ESTIMATOR
# =====================================================================
def kaplan_meier(durations, event_observed):
    """Cumulative incidence of a profitable exit by time t.

    Kaplan-Meier / Aalen-Johansen estimator for one cause in the presence
    of competing events. An observation with ``event_observed=True`` is a
    profitable exit at its duration. An observation with
    ``event_observed=False`` is a competing event at its duration
    (breakdown, timeout, or end of data): it ends the trade, so it is
    removed from the risk set but is NOT treated as independent
    right-censoring. A breakdown is informative (a toxic regime stops the
    trade), and treating it as ordinary censoring would overstate
    P(profitable exit) whenever censoring is heavy.

    At each distinct time t:
        at_risk  = number of trades still unresolved just before t
        CIF(t)  += S(t-) * n_profit(t) / at_risk
        S(t)     = S(t-) * (1 - (n_profit(t) + n_competing(t)) / at_risk)

    ``p_profitable_by_t`` is this cumulative incidence; it cannot exceed
    the observed win rate. ``survival_prob`` is ``1 - p_profitable_by_t``
    (probability that a profitable exit has not happened yet).
    """
    durations = np.asarray(durations, dtype=float)
    event_observed = np.asarray(event_observed, dtype=bool)
    if durations.size == 0:
        return pd.DataFrame({
            't_ms': [0.0],
            'survival_prob': [1.0],
            'p_profitable_by_t': [0.0],
            'at_risk': [0],
            'n_profit': [0],
            'n_competing': [0],
        })
    order = np.argsort(durations, kind='mergesort')
    t_all = durations[order]
    e_all = event_observed[order]
    n = len(t_all)
    survival = 1.0
    cif = 0.0
    rows = [(0.0, 1.0, 0.0, n, 0, 0)]
    i = 0
    while i < n:
        t = t_all[i]
        j = i + 1
        while j < n and t_all[j] == t:
            j += 1
        at_risk = n - i
        profit = int(e_all[i:j].sum())
        competing = (j - i) - profit
        if at_risk > 0:
            cif += survival * (profit / at_risk)
            survival *= 1.0 - ((j - i) / at_risk)
        rows.append((
            float(t), float(1.0 - cif), float(cif),
            int(at_risk), int(profit), int(competing),
        ))
        i = j
    return pd.DataFrame(
        rows,
        columns=['t_ms', 'survival_prob', 'p_profitable_by_t',
                 'at_risk', 'n_profit', 'n_competing'],
    )


# =====================================================================
# 3. REPORTING (TIERS BY ENTRY-TIME Z)
# =====================================================================
def add_z_tier(df_events):
    """Add a z-tier column using the entry-time |z| (known at decision)."""
    out = df_events.copy()
    out['z_tier'] = pd.cut(
        out['entry_z'].abs(),
        bins=Z_TIER_BINS,
        labels=Z_TIER_LABELS,
        right=False,
    )
    return out


def generate_economic_report(df_events):
    if len(df_events) == 0:
        print("No excursions identified.")
        return

    df_events = add_z_tier(df_events)

    print("\n" + "=" * 70)
    print("=== EVENT OUTCOME BREAKDOWN BY ENTRY-TIME Z-TIER ===")
    print("=" * 70)
    print("Tiers use |z| at the signal (known at decision time), not the future peak.")
    outcome_tbl = (
        df_events.groupby(['z_tier', 'exit_reason'], observed=False)
        .size()
        .unstack(fill_value=0)
    )
    # Add win rate and censoring rate per tier.
    summary = outcome_tbl.copy()
    total = summary.sum(axis=1)
    summary['win_rate'] = summary.get('profit', 0) / total.replace(0, np.nan)
    summary['breakdown_rate'] = (
        summary.get('breakdown', 0) / total.replace(0, np.nan)
    )
    summary['censored_rate'] = 1.0 - summary['win_rate']
    print(summary.round(3).to_string())

    print("\n" + "=" * 70)
    print("=== TIME-TO-PROFITABLE-EXIT (ms) — OBSERVED EVENTS ONLY ===")
    print("=" * 70)
    profitable = df_events[df_events['event_observed']]
    ttr_stats = (
        profitable.groupby('z_tier', observed=False)['ttr_ms']
        .agg(
            Count='count',
            p25=lambda x: np.percentile(x, 25) if len(x) else np.nan,
            Median='median',
            p75=lambda x: np.percentile(x, 75) if len(x) else np.nan,
        )
        .reset_index()
    )
    print(ttr_stats.to_string(index=False))
    print("\nNote: this table alone survivorship-biases toward trades that")
    print("worked. Use the cumulative-incidence table below for the full")
    print("picture, including tiers dominated by breakdown/timeout.")

    print("\n" + "=" * 70)
    print("=== KAPLAN-MEIER / CUMULATIVE INCIDENCE: P(profitable exit by time t) ===")
    print("=" * 70)
    print("Competing-risks estimator (Aalen-Johansen): breakdown and timeout end")
    print("the trade and are competing events, so P(profitable) cannot exceed the")
    print("win rate. Also reports P(profitable) by 20/100/500/5000 ms.")
    for tier in Z_TIER_LABELS:
        sub = df_events[df_events['z_tier'] == tier]
        if len(sub) == 0:
            continue
        km = kaplan_meier(sub['ttr_ms'].values, sub['event_observed'].values)
        censor_rate = 1 - sub['event_observed'].mean()
        breakdown_rate = (sub['exit_reason'] == 'breakdown').mean()
        horizon_bits = []
        for horizon in (20.0, 100.0, 500.0, 5000.0):
            up_to = km[km['t_ms'] <= horizon]
            p = up_to['p_profitable_by_t'].max() if len(up_to) else 0.0
            horizon_bits.append(f"P(<={horizon:.0f}ms)={p:.3f}")
        print(
            f"\nz_tier {tier}  (n={len(sub)}, win={sub['event_observed'].mean():.1%}, "
            f"non-profit={censor_rate:.1%}, breakdown={breakdown_rate:.1%})"
        )
        print("  " + ", ".join(horizon_bits))
        print(km[['t_ms', 'p_profitable_by_t']].iloc[::max(1, len(km) // 8)].to_string(index=False))


# =====================================================================
# 4. CONVENIENCE ENTRY POINT
# =====================================================================
def analyze_empirical_decay(
    df_signals: pd.DataFrame,
    entry_z: float = 1.0,
    entry_latency_ms: float = 100.0,
    fee_hurdle_usd: float = 2.0,
    max_horizon_ms: float = 5000.0,
    breakdown_z: float = 6.0,
    output_dir: str = "simulator/research/output",
) -> Dict:
    """Run the corrected empirical decay analysis and save a JSON report."""
    from pathlib import Path
    import json
    from datetime import datetime

    print("\n" + "=" * 70)
    print("EMPIRICAL DECAY ANALYSIS")
    print("=" * 70)
    print(f"Entry z-score: {entry_z}")
    print(f"Entry latency: {entry_latency_ms} ms (fill uses last quote <= arrival)")
    print(f"Fee hurdle: ${fee_hurdle_usd:.2f}")
    print(f"Max horizon: {max_horizon_ms:.0f} ms")
    print(f"Breakdown z: {breakdown_z:.1f}")

    df_events = run_economic_backtest(
        df_signals,
        entry_z=entry_z,
        entry_latency_ms=entry_latency_ms,
        fee_hurdle_usd=fee_hurdle_usd,
        max_horizon_ms=max_horizon_ms,
        breakdown_z=breakdown_z,
    )

    if len(df_events) == 0:
        return {'error': 'No excursions found'}

    generate_economic_report(df_events)

    n_total = len(df_events)
    n_profitable = int(df_events['event_observed'].sum())
    n_breakdown = int((df_events['exit_reason'] == 'breakdown').sum())

    results = {
        'n_total_excursions': int(n_total),
        'n_profitable': n_profitable,
        'n_censored': int(n_total - n_profitable),
        'n_breakdown': n_breakdown,
        'profitable_rate': float(n_profitable / n_total),
        'breakdown_rate': float(n_breakdown / n_total),
        'events': df_events.to_dict('records'),
    }

    output_path = Path(output_dir)
    output_path.mkdir(parents=True, exist_ok=True)
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    report_file = output_path / f"empirical_decay_report_{timestamp}.json"

    def convert_types(obj):
        if isinstance(obj, dict):
            return {k: convert_types(v) for k, v in obj.items()}
        if isinstance(obj, list):
            return [convert_types(item) for item in obj]
        if isinstance(obj, (np.integer, np.floating)):
            return float(obj)
        if isinstance(obj, np.bool_):
            return bool(obj)
        return obj

    with open(report_file, 'w') as f:
        json.dump(convert_types(results), f, indent=2, default=str)

    print(f"\n[EmpiricalDecay] Report saved: {report_file}")
    print("=" * 70)

    return results
