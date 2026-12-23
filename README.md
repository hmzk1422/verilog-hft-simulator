# Market Microstructure Ingestion Engine PoW
Author      : hmzk1422  
Version     : v1.0.0

## Why this repo exists

This is my experiment ground. I use it to play with OS internals (queues, CPU affinity, IRQs, wait strategies) so I can further refine SODOM, another trading algo of mine. It is also where I learn how arbitrage algorithms work.

> **Current scope:** This repository is a Verilator based paper trading and market data prototype. Latency figures in the linked files are from specific past runs and are not a current performance guarantee. It does not send exchange orders or use a physical FPGA, DMA device, kernel bypass network stack, or fiber link.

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


> NOTE: ABIDES imports and the Kernel could start with it, but as of now, no ABIDES result was produced in this environment. **We are still more focused on managing the pipelines and improving latency.**