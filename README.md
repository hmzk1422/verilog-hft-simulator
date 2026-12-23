# Market Microstructure Ingestion Engine
Author      : hmzk1422  
Version     : v1.0.0

## Why this repo exists

A low-latency cross-venue market-data ingestion and spread-detection engine. It pairs Bybit and Binance best-bid/offer quotes through a SystemVerilog spread detector (Verilated), routes candidates through a lock-free SPSC ring, and applies a rolling z-score gate in C++ before paper execution. Built to sharpen OS-internals skills (CPU affinity, IRQ isolation, wait strategies, lock-free queues) for SODOM, my intraday-momentum-composite trading system, and to validate cross-venue arbitrage signal logic.

## Design boundary (what is and is not in this repo)

| Component | Implemented | Not represented here |
|---|---|---|
| Market data | Public Bybit and Binance best bid/ask streams; ABIDES and deterministic synthetic sources | Raw Ethernet ingress, synchronized venue clocks |
| RTL | Synthesizable fixed-point cross-venue fee/spread detector, exercised through Verilator | A deployed FPGA, physical clock rate, place-and-route timing closure |
| C++ strategy | Recomputes net spread from copied prices, applies per-symbol z-score gate, returns simulate execute/reject decisions | Exchange order submission, guaranteed real fills, queue position |
| Transport | Named shared-memory ring plus bounded lock-free SPSC response queues | PCIe, device DMA, kernel bypass |
| Telemetry | Async TimescaleDB writer; p50/p95/p99/max latency histograms; queue-overflow counters | One-way latency without clock synchronization |

All latency figures below are from software simulation in WSL, not bare-metal hardware. They are reproducible from the raw logs in `benchmark_output/` and trace to specific `--cpu-mode`, `--queue`, and `--wait` configurations.

## Verification and Benchmark results (Dec 2026)

These files explain the design, methods, data and numbers:

- **[INTRODUCTION/PLANNING](./INTRODUCTION.md)** Future planning and brief overview on how the system works.
- **[LATENCY_BENCHMARK_V1.md](./LATENCY_BENCHMARK_V1.md)** - packet -> RTL -> C++ latency (synthetic binary packets over TCP loopback through the real Verilated `spread_detector.sv` and C++ strategy). Raw run log: [`benchmark_output/latency_run.txt`](./benchmark_output/latency_run.txt). **Explained more thoroughly here.**
- **[LATENCY_BENCHMARK_V2.md](./LATENCY_BENCHMARK_V2.md)** - Continuation of LATENCY_BENCHMARK_V1.md, going from about 18 us (V1 median) to about 1 us or lower in polling configurations. We comprehensively discussed the use of CPU isolation, CPU affinity, IRQ, Lock Free Buffer (SPSC), Mutex, Busy-spin, Yield and Blocking problem.
- **[DECAY_BENCHMARK.md](./DECAY_BENCHMARK.md)** - decay / Kaplan-Meier benchmark (recorded empirical BBO series using historical-queried websocket data, not ABIDES). **Explained more thoroughly here.**

## Reproduce the latency logs (IF YOU WISH TO REPRODUCE IT).

Run these from the repository root in WSL/Linux. You need `verilator`, `g++` (C++20), `make` and `python3`. Each command builds the harness in a temporary directory and writes its own raw log.

```bash
# Default run -> benchmark_output/latency_run.txt
python3 benchmark_pipeline.py --samples 20000 --pace-us 200 --rtl-iters 200000 \
    --queue spsc --wait block --cpu-mode affinity \
    --log benchmark_output/latency_run.txt

# High rate, 20 us pacing -> benchmark_output/latency_run_50kpps.txt
python3 benchmark_pipeline.py --samples 20000 --pace-us 20 --rtl-iters 200000 \
    --queue spsc --wait spin --cpu-mode affinity \
    --log benchmark_output/latency_run_50kpps.txt

# Saturation, no pacing -> benchmark_output/latency_run_saturated.txt
python3 benchmark_pipeline.py --samples 200000 --pace-us 0 --rtl-iters 200000 \
    --queue spsc --wait spin --cpu-mode affinity \
    --log benchmark_output/latency_run_saturated.txt

# Full comparison -> benchmark_output/matrix/ (one log per configuration, plus table.md)
sudo python3 benchmark_pipeline.py --matrix
```

`--log PATH` also writes the full run output to PATH, so the quoted numbers can be traced to a raw file. Root is needed only for the CPU steps that move IRQs off the pinned cores (`--cpu-mode isolated` or `tuned`); without root those rows report `irqs_moved=0`. Add `--no-yosys` to skip the synthesis summary.

## TLDR (Result from Benchmark V1 and V2)
**Wait strategy determines tail latency**

The pipeline is fast when it polls. Benchmark V2 shows the system reaches about **1 us or lower** with polling (`--wait spin`) configurations, versus about **18 us** with blocking (`--wait block`).

The tail latency risk is not algorithmic — it is the wait strategy. Blocking on the ring yields the CPU and incurs context-switch wakeup latency. Busy polling (spin) keeps the strategy thread on-core and eliminates that risk.

Use `--wait spin` (busy poll) for low-latency runs. Avoid `--wait block` in latency-sensitive paths.

> NOTE: ABIDES imports and the Kernel could start with it, but as of now, no ABIDES result was produced in this environment. **We are still more focused on managing the pipelines and improving latency.**