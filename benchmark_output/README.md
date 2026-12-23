# Short Guide To Benchmark Output
As of 24/12/2026, benchmark output currently covers matrix test with `latency runs (V1 and V2)` and `market data engine` benchmark results which is obtained from running the live algorithm directly.
- **Matrix**: File-by-file documentation per tested parameter of swappable parts in our algorithm (Switching out between mutex to spsc, tuned or untuned, etc).
- **Latency Run**: Aggregated result for testing `LATENCY_BENCHMARK_V1` and `LATENCY_BENCHMARK_V2`.
- **market data engine**: Testing for how well the arbitrage algo performed live and its system resource utilization statistics.