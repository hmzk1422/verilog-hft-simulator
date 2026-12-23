# Latency Benchmark: packet -> RTL -> C++ (V1)

Measured on 2026-12-23 in WSL2 Ubuntu (16 logical cores, Verilator 5.032, Yosys 0.52, g++ 15.2.3, host CPU). Reproduce with `python3 benchmark_pipeline.py` from the repository root in WSL/Linux.

This file explains what the latency numbers mean, how they were measured, and why the historical `157 ns` and `62.6 us p99` claims do not mean what they seem to mean.

## Data Used

For this test, the latency benchmark used synthetic binary quote packets (streamed in binary from TCP as simulation via direct colocation). So we do not use real websocket data or ABIDES.

| Part | Description |
| --- | --- |
| Packet source | Synthesized 28-byte `QuotePacket` records, sent over TCP loopback at 200 us spacing (20,000 packets) |
| RTL | The real `hardware/rtl/spread_detector.sv`, compiled with Verilator (`--cc --exe --build -O3`) |
| Queue | The real `exchange/mmap_spsc_ring.h` (shared-memory single-producer/single-consumer ring) and `exchange/spsc_ring.h` |
| C++ decision maker | The real `hardware/sim/strategy_core.h`: rolling z-score (`RollingZScore`) and `evaluate_risk` |
| RTL acknowledgement | The Verilated RTL receives the C++ decision and checks `decision_ack_valid_o` |

The benchmark does not change any project source file. It builds in a temporary directory.

## UPDATE FOR LATENCY BENCHMARK

Previously, our results from packet->SystemVerilog->Strategy (C++) followed 157ns and 62.6us figure based on P50 measurement. However, we decided to retake our measurement because:
- It only assumes isolated Verilator `eval()` execution. In live markets, it is incorrect to only assume the time taken for the packet to reach our strategy. In this new benchmark, we made further improvements by including the `Software-only RTT` using Yosys on Verilator and our C++ runtime.

VERY IMPORTANT: For our current test the following still isn't measured.
- WebSocket / TLS / JSON decoding from an exchange.
- Kernel bypass, NIC, packet capture, or network RTT.
- Real exchange order I/O.
- FPGA place-and-route timing, FPGA clock frequency, or board latency. The design has only been simulated in Verilator and synthesized.


**New path being measured:**
```text
TCP loopback sender thread (binary QuotePacket, 200 us pacing)
        |
        v
recv_all() returns  ->  t_received
        |
        +-- rtl_feed(): 4 Verilator eval() calls, latch RTL outputs  ->  t1
        |       (packet received -> RTL output ready)
        |
        +-- write Decision into mmap SPSC ring
        |
        v
strategy thread: try_pop() succeeds  ->  t_pop
        |       (RTL output ready -> C++ strategy pop)
        +-- RollingZScore + evaluate_risk  ->  t_decision
        |       (C++ strategy compute)
        +-- push DecisionResponse into response ring
        |
        v
main thread: busy-wait pop response
        |
        +-- rtl_ack(): feed C++ decision back into RTL  ->  t_ack
```

Timestamps use `std::chrono::steady_clock` in the same process. `t_received` is recorded after `recv_all()` returns, so the measurement starts when the packet is already in user-space memory. It excludes the sender-to-receiver TCP transport time.

## Measured result (New Run)

Run arguments: `--samples 20000 --pace-us 200 --rtl-iters 200000`.

| Stage | Mean | p50 | p95 | p99 | Max | n |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Isolated RTL `eval()` (packet already in registers) | 98.0 ns | **91.0 ns** | 103.0 ns | 129.0 ns | 486,746 ns | 200,000 |
| RTL eval inside pipeline (4 `eval()` calls per quote) | 418.9 ns | **314.0 ns** | 798.0 ns | 1,002.0 ns | 50,949 ns | 20,000 |
| Packet received -> RTL output ready | 0.5 us | **0.3 us** | 0.8 us | 1.0 us | 51.0 us | 20,000 |
| RTL output ready -> C++ strategy pop (ring handoff + wake) | 22.5 us | **17.9 us** | 43.3 us | 89.2 us | 432.8 us | 20,000 |
| C++ strategy compute (z-score + risk check) | 0.1 us | **0.1 us** | 0.3 us | 0.4 us | 16.9 us | 20,000 |
| **Packet received -> RTL -> C++ decision** | 23.1 us | **18.3 us** | 44.3 us | **89.8 us** | 433.9 us | 20,000 |
| Packet received -> RTL decision acknowledgement | 23.9 us | **18.9 us** | 45.4 us | **90.6 us** | 519.4 us | 20,000 |

The number to use for **packet -> RTL -> C++ latency** is the bold row: **p50 18.3 us, p95 44.3 us, p99 89.8 us** (20,000 packets).

Stage breakdown of that 18.3 us median:

- Packet received -> RTL output ready: **0.3 us**. This includes the 4 Verilator `eval()` calls (0.31 us in the pipeline) and bookkeeping.
- RTL output ready -> C++ strategy pop: **17.9 us**. This is the dominant part. It is cross-thread wake-up and scheduling latency through the shared-memory ring, not RTL or logic time.
- C++ strategy compute: **0.1 us**.
- The three parts add up to about 18.3 us (rounding).

Other numbers from the same run:

- `decisions_accepted=117`, `decisions_rejected=19883` (the strategy logic ran for every packet).
- Yosys generic synthesis: 15,538 cells / 14,906 wires (generic gates, not device LUT/FF counts).
- Vivado post-synthesis report: `xc7a35tcpg236-1`, 465 Slice LUTs, 455 Slice Registers (no place-and-route, no Fmax, no WNS).

## Our Findings

- **The 157 ns claim** is close to the isolated Verilator `eval()` p50 on this host (91 ns here, 157 ns in the old run). It is a host-CPU measurement of one compiled RTL evaluation. It is not the packet -> RTL -> C++ latency, and it is not hardware timing.
- **The 62.6 us claim** was a p50 in the historical table. On the path measured here, the median is 18.3 us (about 3.4x lower) and the p99 is 89.8 us (about 1.4x higher than 62.6 us). So "62.6 us p99" is not supported as a p99, and "62.6 us" is not supported as the median of this reproduced path either.
- **Why the p99 is about 5x the median:** the ring handoff and thread wake-up have scheduling jitter from the OS. The RTL evaluation itself is sub-microsecond. A faster RTL clock or smaller LUT count would not remove that jitter on this host.
- **Run-to-run variation:** p50 is stable (around 18 us in repeated runs). p99 and max change with host load. One outlier in the isolated `eval()` run reached 0.49 ms (host preemption); the p99 was 129 ns.

## Reproduce

Requirements: WSL/Linux, `verilator`, `g++` (C++20), `make`, `python3`; `yosys` is optional.

```bash
# From the repository root inside WSL/Linux
python3 benchmark_pipeline.py

# Same settings as the numbers above, without Yosys
python3 benchmark_pipeline.py --samples 20000 --pace-us 200 --rtl-iters 200000 --no-yosys
```

Options: `--samples N`, `--pace-us U`, `--rtl-iters N`, `--no-yosys`, `--keep-build`.

The script prints the raw metrics and a summary, then the Yosys cell count and the Vivado report values if the report file exists.