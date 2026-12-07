# STM32H743VGT6 hardware benchmarks

![DMA A/B results compared with UART, SWD mailbox and PC13 timing measurements.](assets/ab_benchmark.png)

## Real model A/B

Both arms ran on the same STM32H743VGT6 with ST-Link and USB UART. The task `stm32h743-dma-dcache-dtcm-001` started with D-Cache active and an invalid DMA destination in DTCM. Both seeds failed independent physical acceptance before the agents started. The custom provider ran `gpt-6.2-sol` at medium reasoning effort, with a 540 s agent limit. The candidate workspace was writable and the sandbox rejected direct reads of the original Git metadata and reference repair.

| Metric | A · Raw CLI | B · GND MCP + Skills |
|---|---:|---:|
| Independent hardware reward | **0**, deadline snapshot | **1**, completed submission |
| Agent outcome | 540 s timeout | Completed |
| Observed tool calls, failures included | 25 | 14 |
| GND MCP calls | 0 | 7 |
| Runner elapsed time | 546.848 s | 486.402 s |
| Observed time outside paired tools | 496.224 s through the last event | 372.685 s |
| Captured tool-response bytes | 72,278 B | 29,971 B |

B made **44.0% fewer calls** and returned **58.5% fewer captured tool-response bytes** in this pair. A reached the agent limit after saving an edit, then the same independent verifier scored the deadline snapshot. A's runner time excludes that later verification. The time outside paired tools includes model, provider and client overhead. Timing for A ends at the last observed event. Payload sizes count UTF-8 bytes of recorded tool responses. Both ATIF trajectories passed Harbor 0.28.0 validation, and the recorded hardware evidence digests were verified. This comparison contains one run per arm.

## UART and SWD latency

| Measurement | Result |
|---|---:|
| Back-to-back UART script acknowledgements | 50/50 |
| Script duration and disconnects | 1,534.377 ms, 0 disconnects |
| Complete line to matcher wake, median / max | 0.234 / 1.163 ms |
| Single-step UART regex RPC, end-to-end | 6.943 ms |
| Six individual UART commands | 164.454 ms |
| Six separate SWD mailbox writes | 228.162 ms |
| Six SWD mailbox writes in one batch | 79.390 ms |
| Compact deploy success payload | 66 B |
| Compact physical verification success payload | 88 B |

The batch used **51.7% less elapsed time** than six UART requests. Client timing covers the request through acknowledgement. The 50-command UART sequence and six-command mailbox comparison used separate measurements.

## Silent crash symbolization

After UART went silent, the boot path classified the fault as `MCU_HARDFAULT` using live SWD evidence.

| Register or source | Observed value |
|---|---|
| Stacked PC | `0x0800032C` |
| BFAR | `0x30048000` |
| CFSR | `0x00008200` |
| `addr2line` | `Core/Src/main.c:185` |

The fault address was the first address beyond the configured D2 SRAM range. The exception evidence and matching ELF located the deliberate out-of-range read.

## DMA physical state transitions

D-Cache stayed enabled in all three verifier runs. The clean rebuild, flash and physical observations were independent of the agent.

| Stage | Destination | LISR | NDTR | SWD / CPU CRC32 | Reward |
|---|---|---|---:|---|---:|
| Initial DTCM fault | `0x20002000` | `0x08` | 1007 | `0x06335372` / `0x06335372` | 0 |
| AXI SRAM migration only | `0x24001400` | `0x30` | 0 | `0x06335372` / `0x06335372` | 0 |
| AXI SRAM with cache maintenance | `0x24001400` | `0x30` | 0 | `0x1DEC340C` / `0x1DEC340C` | 1 |

The AXI-only image cleared the stream count while leaving the expected checksum unmet. The final image satisfied stream completion, the memory-range checks and both CRC checks for the 1024-byte transfer.

## PC13 six-point regression

The `swd_idr` verifier sampled 1, 2, 5, 10, 15 and 20 Hz. Maximum absolute percentage error across the six points was **0.198%–0.283%** in the cited runs. The sum of the five intervals between consecutive measurement windows fell from **15.465 s** in the prototype to **1.339 s** with a persistent session, a **91.3%** reduction. This timing was measured from the last rising edge at each point to the first rising edge at the next point.

## Reproduce

Use the local configuration template, run the two agent arms against an identical failing seed, and collect the independent verifier receipts. Publish numerical results and board models after redacting host paths and device identifiers. The figures use the numerical snapshot in [benchmark_data.json](assets/benchmark_data.json). [MCP and evaluation setup](MCP_SETUP.md)

```powershell
python -m pip install -e ".[showcase]"
python scripts/render_showcase_assets.py
python scripts/audit_showcase_privacy.py
```
