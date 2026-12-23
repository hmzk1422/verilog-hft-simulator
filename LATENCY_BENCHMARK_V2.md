# Latency Benchmark: packet -> RTL -> C++

Measured on **2026-12-24** in WSL2 Ubuntu (16 logical cores, Verilator 5.032, Yosys 0.52, g++ 15.2.3). Run the benchmark from the repository root inside WSL/Linux.

```bash
sudo python3 benchmark_pipeline.py --matrix
```

This benchmark checks the full packet -> SystemVerilog -> C++ strategy path, and compares three swappable parts: the queue, CPU configuration and the way the strategy thread waits for work.

## TL;DR (What is our findings)

- **SPSC improves throughput.** At saturation, SPSC + yield processes 812,327 packets/s compared with 610,782 packets/s for mutex + yield (+33%).
- **Blocking is much slower at low packet rates.** The blocking reference records 17.8 us decision p50, while the polling configurations are between 0.7 and 1.1 us. The blocking row also uses a different queue and CPU mode, so this is a strong indication of wake-up cost, not a perfectly isolated wait-only comparison.
- **Busy-spin is not always better.** It makes the mutex result worse, but the best combined result uses SPSC + tuned CPU settings + spin.
- **Best measured result:** 957,073 packets/s, decision p50 0.3 us and p99 0.4 us. The maximum was still 1,345.3 us, so occasional large stalls remain.
- **CPU tuning looks promising for p99, but needs repeated runs.** In the mutex + spin saturation comparison, p99 falls from 1.6 us to 1.1 us. This run had CPU pinning, IRQ relocation and memory locking enabled; it did not use `SCHED_FIFO` or true `isolcpus` kernel isolation.

Raw logs are in `benchmark_output/` and `benchmark_output/matrix/`.

## What data we use

The test uses synthetic binary quote packets sent over TCP loopback. This is **not real exchange WebSocket data, not ABIDES and not actual exchange colocation traffic**.

| Part | What runs |
| --- | --- |
| Packet source | Synthetic 28-byte `QuotePacket` records, sent over TCP loopback. The low-rate test uses 200 us spacing and 20,000 packets. |
| RTL | The actual `hardware/rtl/spread_detector.sv`, compiled with Verilator (`--cc --exe --build -O3`). |
| Queue | The project's SPSC rings (`exchange/mmap_spsc_ring.h` and `exchange/spsc_ring.h`) or a mutex + condition-variable queue implemented in the benchmark harness. |
| C++ strategy | The actual `hardware/sim/strategy_core.h`: `RollingZScore` and `evaluate_risk`. |
| RTL acknowledgement | The C++ decision is fed back into Verilated RTL and `decision_ack_valid_o` is checked. |

The benchmark builds in a temporary directory and does not modify project source files. Both queue options use the same benchmark binary and Verilator build.

## What is measured

```text
TCP loopback sender thread (binary QuotePacket)
        |
        v
recv_all() returns  -> t_received
        |
        +-- rtl_feed(): 4 Verilator eval() calls -> t_rtl
        |       (packet received -> RTL output ready)
        |
        +-- push Decision into request queue
        |
        v
strategy thread: pop succeeds -> t_pop
        |       (RTL output ready -> C++ strategy receives the decision)
        +-- RollingZScore + evaluate_risk -> t_decision
        |       (C++ strategy computation)
        +-- push DecisionResponse into response queue
        |
        v
main thread: waits for response
        |
        +-- rtl_ack(): feed decision back into RTL -> t_ack
```

All timestamps use `std::chrono::steady_clock` in the same process.

The main decision latency is:

```text
decision_latency = t_decision - t_received
```

It includes:

- **Packet -> RTL ready:** decoding/bookkeeping and the four Verilator `eval()` calls.
- **RTL -> C++ handoff:** queue push, queue pop and the consumer's wait behaviour.
- **C++ compute:** rolling Z-score and risk evaluation.

`t_received` is recorded only after `recv_all()` returns. The packet is already in user-space memory at that point, so TCP transport time is excluded.

## The three swappable parts

The RTL and trading strategy code stay the same. The benchmark swaps the parts around them.

| Part | Options | What changes |
| --- | --- | --- |
| Queue (`--queue`) | `spsc`, `mutex` | `spsc` uses lock-free single-producer/single-consumer rings. `mutex` uses a fixed-size queue protected by `std::mutex`, with a condition variable for blocking waits. |
| CPU mode (`--cpu-mode`) | `baseline`, `affinity`, `isolated`, `tuned` | `baseline` uses normal scheduling. `affinity` pins the main, strategy and sender threads to CPUs 2, 3 and 4. `isolated` adds moving IRQs away from those CPUs. `tuned` adds `mlockall` to the `isolated` setup. |
| Wait (`--wait`) | `block`, `yield`, `spin` | `block` waits for notification. `yield` polls and calls `sched_yield()` when the queue is empty. `spin` keeps polling without yielding, using `cpu_relax()` / `pause`. |

**Baseline** means mutex queue + default CPU placement + yield. `fully_tuned` combines SPSC + tuned CPU mode + spin.

`SCHED_FIFO` is a separate optional `--rt-priority` setting. It is not included in the tables because it caused the benchmark to stop at saturation in this environment.

## What WSL2 allowed

The capability line is important because it tells us which settings were actually applied. For the root matrix runs, the logs reported CPU pinning, IRQ relocation and memory locking as successful. `SCHED_FIFO` was not enabled.

| Setting | Result in this benchmark |
| --- | --- |
| CPU affinity | Applied. The main, strategy and sender threads were pinned to CPUs 2, 3 and 4. |
| IRQ affinity | Applied when run as root. The harness moved 21 IRQs away from the pinned CPUs and restored them after the run. |
| `mlockall` | Applied when run as root. |
| `SCHED_FIFO` | Not used in the result tables. The optional real-time mode was unsafe at saturation because the benchmark could stop making progress. |
| `isolcpus` kernel isolation | Not available. `/sys/devices/system/cpu/isolated` was empty and `cores_isolated=0`. |

So, in this report, **`isolated` means CPU affinity + IRQ relocation**. It does not mean the CPUs were removed from normal Linux scheduler load balancing. **`tuned` means IRQ relocation + affinity + locked memory**. It does not include `isolcpus` or `SCHED_FIFO`.

Run the matrix as root to apply IRQ relocation and `mlockall`. As a normal user, those operations may be denied; check the `caps` line in each log rather than assuming a requested setting worked.

## Table 1: low-rate test

Run: 20,000 packets at 200 us spacing (about 4,970 packets/s), with 200,000 isolated RTL iterations. The incoming packet rate is paced, so this table is mainly useful for comparing decision latency under a light workload, not maximum throughput.

| Config | Queue | CPU mode | Wait | Rate | Packet -> RTL p50 | Handoff p50 | Compute p50 | **Decision p50** | p95 | p99 | Max |
| --- | --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| baseline | mutex | baseline | yield | 4,970/s | 0.4 us | 0.5 us | 0.0 us | **0.9 us** | 2.2 us | 8.8 us | 247.6 us |
| spsc | spsc | baseline | yield | 4,970/s | 0.4 us | 0.4 us | 0.0 us | **0.8 us** | 2.0 us | 8.1 us | 4,026.0 us |
| affinity | mutex | affinity | yield | 4,971/s | 0.3 us | 0.4 us | 0.0 us | **0.8 us** | 2.1 us | 7.9 us | 1,280.6 us |
| isolated | mutex | isolated | yield | 4,970/s | 0.3 us | 0.4 us | 0.0 us | **0.8 us** | 2.9 us | 12.1 us | 464.7 us |
| tuned | mutex | tuned | yield | 4,972/s | 0.4 us | 0.5 us | 0.0 us | **1.0 us** | 2.5 us | 11.4 us | 3,245.5 us |
| spin | mutex | baseline | spin | 4,970/s | 0.4 us | 0.7 us | 0.0 us | **1.1 us** | 3.2 us | 11.5 us | 1,254.2 us |
| fully_tuned | spsc | tuned | spin | 4,975/s | 0.3 us | 0.3 us | 0.0 us | **0.7 us** | 2.1 us | 7.7 us | 1,329.7 us |
| sleeping_reference | spsc | affinity | block | 4,970/s | 0.3 us | 17.3 us | 0.1 us | **17.8 us** | 47.9 us | 99.3 us | 448.8 us |

What stands out:

- The blocking reference has a 17.8 us decision p50, mostly from the 17.3 us handoff. The yield/spin rows are around 0.7-1.1 us. This strongly points to the sleep/wake-up path as the main cost, although the blocking row also uses a different queue and CPU mode, so it is not a perfectly isolated wait-only comparison.
- At this low packet rate, the queue is usually empty when a packet arrives. That is why the SPSC vs mutex handoff difference is small here (about 0.1 us at p50).
- The CPU-mode medians are close together. The p99 and maximum values move around, so this table does not show a consistent improvement from pinning or the additional tuning.
- `0.0 us` in the compute column is a display-rounding result. It does not mean the C++ calculation literally takes zero time.

## Table 2: saturation test

Run: 200,000 packets with `--pace-us 0` (sender runs as fast as the socket accepts). This table is the better one for comparing throughput.

| Config | Queue | CPU mode | Wait | Rate | Packet -> RTL p50 | Handoff p50 | Compute p50 | **Decision p50** | p95 | p99 | Max |
| --- | --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| baseline_saturated | mutex | baseline | yield | 610,782/s | 0.1 us | 0.3 us | 0.0 us | **0.4 us** | 0.8 us | 1.4 us | 152.9 us |
| spsc_saturated | spsc | baseline | yield | 812,327/s | 0.1 us | 0.3 us | 0.0 us | **0.4 us** | 0.5 us | 0.8 us | 234.8 us |
| spin_saturated | mutex | baseline | spin | 574,388/s | 0.1 us | 0.3 us | 0.0 us | **0.5 us** | 0.9 us | 1.6 us | 249.9 us |
| tuned_saturated | mutex | tuned | spin | 588,796/s | 0.1 us | 0.3 us | 0.0 us | **0.5 us** | 0.9 us | 1.1 us | 237.2 us |
| fully_tuned_saturated | spsc | tuned | spin | 957,073/s | 0.2 us | 0.1 us | 0.0 us | **0.3 us** | 0.4 us | 0.4 us | 1,345.3 us |

What stands out:

- **SPSC improves throughput.** With yield and baseline CPU mode, SPSC reaches 812,327/s vs 610,782/s for mutex (+33%).
- **Spin + mutex is worse than yield + mutex.** Throughput falls from 610,782/s to 574,388/s, and p99 goes from 1.4 us to 1.6 us. A likely reason is extra contention while both sides keep polling the mutex-protected queue.
- **The tuned mutex + spin run improves p99 modestly.** Compared with baseline mutex + spin, p99 falls from 1.6 us to 1.1 us and throughput rises from 574,388/s to 588,796/s. This is one run, and `tuned` changes more than one thing (IRQ placement and memory locking on top of affinity), so it does not tell us which setting caused the difference.
- **The best measured combination is SPSC + tuned + spin:** 957,073/s, p50 0.3 us and p99 0.4 us. Compared with mutex + tuned + spin, this is about 63% more throughput. The maximum is still 1,345.3 us, so rare stalls have not disappeared.

The fully tuned result is a combined configuration. It does not prove that spin alone caused the improvement, or that each CPU-tuning step helped on its own.

## Main Takeaway for our Findings

The clearest results are:

1. **Avoid blocking on the latency-sensitive consumer path.** In the low-rate test, the blocking reference spends about 17.3 us in the handoff, compared with sub-microsecond handoff p50 values in the polling configurations.
2. **Use SPSC when the queue really is single-producer/single-consumer.** It gives a clear throughput improvement under saturation.
3. **Busy-spin is not automatically better.** It hurts the mutex result but is part of the best SPSC result. The queue and wait strategy need to be tested together.
4. **CPU tuning may help the tail, but its hard to say since current evidence is still limited.** The tuned mutex + spin result has a lower p99 than baseline mutex + spin, but repeated runs are needed before treating that as a reliable improvement.
5. **Rare long stalls remain.** The best result has a 0.4 us p99 but a 1,345.3 us maximum. Do not hide or discard those outliers.

The low-rate table and saturation table measure different workloads, so don't compare their latency rows as if the only thing that changed was the configuration. Also, percentiles from separate stages do not necessarily add up to the end-to-end percentile.

## Historical numbers and what is not measured

- The old **157 ns** figure was the p50 of one isolated Verilator `eval()` on the host CPU. It was not packet -> RTL -> C++ latency and was not an FPGA clock period.
- The old **62.6 us** figure was labelled incorrectly as a p99. In the historical table it was a p50 for a different stage. It should not be presented as a p99 for this pipeline.
- This benchmark still does **not** measure real exchange WebSocket/TLS/JSON decoding, NIC or network RTT, kernel-bypass networking, real order submission/acknowledgement at an exchange, or FPGA place-and-route/Fmax/board latency.
- `t_received` is after `recv_all()`, so TCP transport time is excluded.

## FPGA synthesis numbers

These are utilization numbers only, not latency or clock speed:

- Yosys generic synthesis: 15,538 cells / 14,906 wires.
- Vivado post-synthesis (`xc7a35tcpg236-1`): 465 Slice LUTs (2.24%) and 455 Slice Registers (1.09%).

There is no FPGA place-and-route result, Fmax or WNS for this design, so no FPGA hardware latency can be quoted.

## Reproduce

Requirements: WSL/Linux, Verilator, g++ (C++20), `make` and Python 3. Yosys is optional. Run as root if you want the harness to attempt IRQ relocation and `mlockall`.

```bash
# Full matrix: low-rate and saturation configurations
sudo python3 benchmark_pipeline.py --matrix

# Default run
python3 benchmark_pipeline.py --samples 20000 --pace-us 200 --rtl-iters 200000

# Same default run without Yosys
python3 benchmark_pipeline.py --samples 20000 --pace-us 200 --rtl-iters 200000 --no-yosys
```

Useful options:

| Flag | Values | Meaning |
| --- | --- | --- |
| `--queue` | `spsc`, `mutex` | Request/response queue implementation |
| `--wait` | `block`, `yield`, `spin` | How the strategy thread waits for work |
| `--cpu-mode` | `baseline`, `affinity`, `isolated`, `tuned` | CPU placement and tuning configuration |
| `--cores` | e.g. `2,3,4` or `none` | CPUs assigned to main, strategy and sender threads |
| `--samples` | integer | Number of packets |
| `--pace-us` | integer; `0` = unpaced | Delay between packets from sender |
| `--rtl-iters` | integer | Number of isolated RTL evaluation iterations |
| `--matrix` | flag | Run the comparison matrix and write logs/table |
| `--no-yosys` | flag | Skip the Yosys summary |
| `--keep-build` | flag | Keep the temporary build directory |

The script writes the matrix table and per-configuration logs under `benchmark_output/matrix/`. Keep the raw logs unchanged; use them as the source for any numbers quoted in the README or report.
