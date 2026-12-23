# Architectural Design

```mermaid
flowchart LR
    B[Bybit WebSocket reader] --> QB[Bybit bounded SPSC ring]
    X[Binance WebSocket reader] --> QX[Binance bounded SPSC ring]
    QB --> P[Quote pairing and freshness check]
    QX --> P
    P --> RTL[SystemVerilog spread detector in Verilator]
    RTL --> D[Bounded C++ decision ring]
    D --> S[Rolling net-spread z-score and paper position manager]
    P -->|fixed-size records| T[Low-priority Timescale writer]
    S -->|decision records| T
    T --> DB[(TimescaleDB)]
```

The default ABIDES input is a single simulated book mirrored to both venue
inputs. Use the deterministic `synthetic` source for repeatable positive and
negative spread scenarios across many symbols. WebSocket mode consumes public
quotes. All three modes feed the same Verilated RTL and C++ paper strategy.

| Component | Implemented behavior | Not represented by this repository |
|---|---|---|
| Market data | Public Bybit and Binance best bid/ask streams; ABIDES and deterministic synthetic sources | Raw Ethernet ingress, synchronized venue clocks |
| RTL | Synthesizable fixed-point cross-venue fee/spread candidate detector and decision acknowledgement, exercised through Verilator | A deployed FPGA, physical clock rate, place-and-route timing |
| C++ strategy | Recomputes net spread from copied prices, applies a per-symbol 50-sample z-score gate, and returns simulated execute/quantity decisions to RTL | Exchange order submission, guaranteed real fills, queue position |
| Transport | Named OS shared-memory ring for copied quote/RTL records plus bounded lock-free response queues | PCIe, device DMA, kernel bypass |
| Telemetry | Asynchronous TimescaleDB price, decision, resource, latency, trade-count, and realized-PnL records | One-way network latency without clock synchronization |

### Planned extensions

A physical FPGA can replace the Verilator boundary when a board and device
interface are available. The named shared-memory ring is a mapped-memory
software surrogate; it does not claim PCIe or hardware DMA. Real order
execution requires venue-specific order-entry, acknowledgement, partial-fill,
cancel, risk-limit, and reconciliation handling. The app can pin its market and
strategy threads; kernel CPU isolation remains a host configuration task.
# Run in WSL (ABIDES or exchange WebSockets)

The source-selectable application is `hardware/build/market_data_engine`. It
uses the SystemVerilog spread detector through Verilator. Sources are `abides`,
`websocket`, and deterministic `synthetic`.

## Build

**Use WSL/Debian Ubuntu.**
Run these commands from WSL in the repository root. WSL needs CMake, a C++20
compiler, Verilator, Boost.Beast headers, nlohmann-json, OpenSSL development
libraries, and PostgreSQL client development headers/libraries. The container
build installs these dependencies.

```bash
cmake -S hardware -B hardware/build -DCMAKE_BUILD_TYPE=Release
cmake --build hardware/build --parallel 2
ctest --test-dir hardware/build --output-on-failure
```

## ABIDES source (default)

Use two WSL terminals, both in the repository root. Start the simulator first:

```bash
python3 -u exchange/abides/exchange_simulator.py \
  --socket /tmp/market_simulator.sock --symbols BTCUSDT ETHUSDT
```

Then run the application in the second terminal:

```bash
./hardware/build/market_data_engine --source abides --symbols BTCUSDT,ETHUSDT
```
## Public Bybit and Binance WebSockets

No simulator process needed. From the repository root:

```bash
./hardware/build/market_data_engine \
  --source websocket --symbols BTCUSDT,ETHUSDT
```

- Subscribes to Bybit linear ticker and Binance book-ticker streams per symbol. `Ctrl+C` stops.
- Terminal output is written to `market_data_engine.txt` in the current directory: first ten RTL inputs, periodic status, paper entries/exits.
- `--verbose` prints every processed RTL input and Verilator arbitrage alert.
- Paper trades only; no orders are sent.

### Signal logic
- A symbol reaches RTL only when both venues have a fresh, complete quote.
- RTL screens both executable buy/sell directions after configured fees and emits profitable candidates.
- C++ computes a rolling z-score of the same net cross-venue spread. It enters only after 50 prior observations and when `--zscore-threshold` (default `2.0`) is met.
- Other gates: `--min-profit`, `--max-quote-age-ms`.
- Fees default to zero (gross signals); set `--bybit-fee-bps` and `--binance-fee-bps` for net.
- `--paper-slippage-bps` affects paper PnL only. RTL does not estimate slippage or available quantity.
- ABIDES supplies one simulated book, mirrored to both RTL venue inputs to exercise the pipeline. It is not two venues and does not demonstrate arbitrage.

### Data flow
1. WebSocket readers
2. Bounded per-venue lock-free rings of fixed-size quote records
3. Verilated RTL spread/fee screen
4. Named mapped-memory ring (prices + RTL candidate; software DMA stand-in, not really a device interface)
5. C++ recomputation and z-score
6. Bounded response ring
7. Verilated RTL execution acknowledgement and quantity

Strategy handoffs and telemetry records are preallocated. JSON decoding and network I/O stay on feed threads. On queue overflow, the incoming item is dropped and counted.

### Telemetry
- An async, lower-priority TimescaleDB writer takes fixed-size in-memory records; the market loop makes no database calls.
- Tables/samples: `market_prices`, per-message `latency_samples`, `strategy_decisions`, 1 s `runtime_metrics`.
- Metrics: process and system CPU/RAM; p50/p95/p99/max RTL→C++→RTL ack latency; modeled route p50/p99 by firm location; WebSocket interarrival-jitter proxy; paper trade count; cumulative realized paper PnL.
- Price rows store exchange event time and event age. Event age is not one-way latency, as exchange and local clocks can differ.
- Queue overflows and DB write failures are counted; unavailable samples are NULL.
- Percentile histogram: 1 us buckets below 1 ms, 1 ms buckets below 1 s.

Configure with `TIMESCALE_CONN`. For local WSL with the bundled database:

```bash
docker compose up -d timescaledb
export TIMESCALE_CONN='host=localhost port=5433 dbname=market_data user=market password=market'
```

### Performance options
- `--latency-every-message`: prints each paired quote's software round trip and three modeled route totals. It adds load, so use it for inspecting transactions and the histogram for performance runs.
- `[SYSTEM]` prints CPU, RAM and latency summaries every second.
- `--market-cpu N`, `--strategy-cpu N`: pin threads where the OS allows. `isolcpus` remains a host boot setting.

### Load test
Up to 65,534 symbol IDs are supported (an interface bound, not tested throughput at hundreds of assets). Deterministic 512-symbol run, no exchange or database:

```bash
symbols=$(python3 -c 'print(",".join(f"ASSET{i:04d}" for i in range(512)))')
./hardware/build/market_data_engine --source synthetic --symbols "$symbols" \
  --duration-sec 3 --synthetic-tick-ms 10 --no-telemetry
```

It alternates narrow and wide positive spreads and measures the software pipeline, not venue performance or profitability.

### Colocation and network scenario
We made a hypothetical scenario where we compare firms in Singapore, Tokyo and their geographic midpoint. So we arbitrage prices of the same futures asset from two different exchanges. In this simulation, we used the following to simulate fiber-latency.

- **Propagation:** city coordinates, fiber refractive index 1.468, assumed route stretch 1.35.
- **Noise:** mean-reverting OU-style process (mean 50 us, per-event reversion 0.08) plus rare positive Pareto spikes (probability 0.001, shape 2.5, scale ≥ 50 us).
- **OU scale:** EWMA absolute deviation of WebSocket interarrival times; shock sigma is 25% of this. It is a jitter proxy, not one-way latency.
- **Total:** software round trip + slower exchange-leg RTT. No delays are injected into the measured round trip.
- `--network-seed` makes runs reproducible.

```bash
./hardware/build/market_data_engine --source synthetic --symbols BTCUSDT \
  --duration-sec 1 --synthetic-tick-ms 100 --no-telemetry \
  --latency-every-message --network-seed 42
```

Endpoint coordinates are assumptions until verified by measured routes or provider disclosures. Bybit's help material places its API servers in AWS Singapore ([connection guidance](https://www.bybit.com/en/help-center/article/How-to-Optimize-Trading-Experience?category=0ba248783af2b745a6)). The Tokyo Binance endpoint is a scenario assumption: a Tokyo office does not show where an API gateway or matching engine runs. The simulation compares geographic propagation only, not order-book competition, liquidity or market-maker response.
## RTL interface and verification

### Interface
- **Clock/reset:** inputs sampled on rising `clk`; `rst_n` is asynchronous active-low. `input_ready` is always high.
- **Valid input:** `input_valid` and `quotes_valid`, nonzero prices, fees ≤ 10,000 bps.
- **Widths:** prices u32 (×10,000); fees u16 bps; `min_profit_i` u49 (price × 10,000 units).
- **Outputs** (registered, one rising-edge latency): `candidate_valid_o`, direction (2-bit), net profit (s49), symbol ID (16-bit), transaction ID (32-bit).
- **Candidate:** only if net profit is positive and strictly greater than `min_profit_i`. Invalid inputs clear it.
- **Acknowledgement:** C++ evaluates the copied quote record and returns execute/reject, quantity and transaction ID; RTL acknowledges on the next rising edge.

### Round-trip latency
Timed from just before C++ handoff to the matching RTL acknowledgement. Includes C++ queueing, strategy, response queueing and Verilator handshake; excludes WebSocket transport and exchange order I/O.

### Tests
- **Suite:** RTL reference model and decision ack; strategy warm-up, zero variance, rolling eviction; risk gate; mmap ring ordering; deterministic 512-symbol histories; network-model route/noise.
- **RTL test:** reset, both directions, threshold equality, arithmetic limits (valid-range boundaries), invalid inputs (including bad fees, zero prices), consecutive inputs, execute/reject/quantity return.

    ctest --test-dir hardware/build --output-on-failure

With Verilator installed, the RTL test writes `hardware/build/spread_detector.vcd` (clock, reset, input, candidate, C++ decision ack). Also, `hardware/rtl/synth.ys` is a generic Yosys flow. The repo has no verified device-specific utilization, place-and-route timing closure or bitstream. Generic Yosys cell counts are not FPGA resources.

# Summary and Results
> NOTE: This system is instrumented for functional verification and architectural demonstration via Verilator in a virtualized WSL environment. Absolute latency metrics reflect software simulation and OS virtualization overhead, not bare-metal hardware performance.
# Citations
```
@article{berti2025trades,
  title={TRADES: Generating Realistic Market Simulations with Diffusion Models},
  author={Berti, Leonardo and Prenkaj, Bardh and Velardi, Paola},
  journal={arXiv preprint arXiv:2502.07071},
  year={2025}
}
```