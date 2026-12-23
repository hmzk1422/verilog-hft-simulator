| Config | Queue | CPU mode | Wait | Rate | Packet->RTL p50 | Handoff p50 | Compute p50 | Decision p50 | p95 | p99 | Max |
| --- | --- | --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| baseline | mutex | baseline | yield | 4,970/s | 0.4 us | 0.5 us | 0.0 us | **0.9 us** | 2.2 us | 8.8 us | 247.6 us |
| spsc | spsc | baseline | yield | 4,970/s | 0.4 us | 0.4 us | 0.0 us | **0.8 us** | 2.0 us | 8.1 us | 4026.0 us |
| affinity | mutex | affinity | yield | 4,971/s | 0.3 us | 0.4 us | 0.0 us | **0.8 us** | 2.1 us | 7.9 us | 1280.6 us |
| isolated | mutex | isolated | yield | 4,970/s | 0.3 us | 0.4 us | 0.0 us | **0.8 us** | 2.9 us | 12.1 us | 464.7 us |
| tuned | mutex | tuned | yield | 4,972/s | 0.4 us | 0.5 us | 0.0 us | **1.0 us** | 2.5 us | 11.4 us | 3245.5 us |
| spin | mutex | baseline | spin | 4,970/s | 0.4 us | 0.7 us | 0.0 us | **1.1 us** | 3.2 us | 11.5 us | 1254.2 us |
| fully_tuned | spsc | tuned | spin | 4,975/s | 0.3 us | 0.3 us | 0.0 us | **0.7 us** | 2.1 us | 7.7 us | 1329.7 us |
| sleeping_reference | spsc | affinity | block | 4,970/s | 0.3 us | 17.3 us | 0.1 us | **17.8 us** | 47.9 us | 99.3 us | 448.8 us |
| baseline_saturated | mutex | baseline | yield | 610,782/s | 0.1 us | 0.3 us | 0.0 us | **0.4 us** | 0.8 us | 1.4 us | 152.9 us |
| spsc_saturated | spsc | baseline | yield | 812,327/s | 0.1 us | 0.3 us | 0.0 us | **0.4 us** | 0.5 us | 0.8 us | 234.8 us |
| spin_saturated | mutex | baseline | spin | 574,388/s | 0.1 us | 0.3 us | 0.0 us | **0.5 us** | 0.9 us | 1.6 us | 249.9 us |
| tuned_saturated | mutex | tuned | spin | 588,796/s | 0.1 us | 0.3 us | 0.0 us | **0.5 us** | 0.9 us | 1.1 us | 237.2 us |
| fully_tuned_saturated | spsc | tuned | spin | 957,073/s | 0.2 us | 0.1 us | 0.0 us | **0.3 us** | 0.4 us | 0.4 us | 1345.3 us |
