# GND v2.1 evaluation

## UART routing upgrade and live rerun

The two prior isolated runs stopped in arm A at 900 s and 600 s. The first trace recorded 40 shell calls with 9 failures and 77.07 s of matched tool intervals. The second recorded 49 shell calls with 20 failures and 44.26 s of matched tool intervals. Both traces show repeated source discovery and retries after rejected shell commands or missing tools. Neither run started arm B. Time outside recorded tools also includes provider latency and client overhead.

The runner stages the task and configuration without Git history or the solution. It carries the original repository's protected paths into the sandbox profile. Arm A receives basic build, flash, register and UART instructions. Arm B receives the isolated MCP config, project rules and four skills. Both prompts set a 12-call working budget and recommend shell timeouts below 30 s. The runner saves partial trajectories and proceeds to arm B after an arm A model timeout.

| Live UART check | Result |
|---|---:|
| Back-to-back script commands acknowledged | 50 / 50 |
| Script elapsed time | 1,534.377 ms |
| UART disconnects | 0 |
| Median wake after complete line | 0.234 ms |
| Maximum wake after complete line | 1.163 ms |
| Single-step request to match | 6.943 ms |

The full pytest suite passed with hardware I/O enabled, including the six-point PC13 sweep and the fault diagnosis and recovery test. The final restore returned the PC13 boot marker. The daemon stopped and removed the IPC token.

### Real DMA comparison on 7 December 2026

Both arms used `gpt-6.2-sol` at medium reasoning effort on the same STM32H743VGT6 bench, with a 540 s agent limit. Independent seed verification failed for both arms as expected. The isolated Windows sandbox verified that four protected paths were unreadable, including Git metadata and the reference repair, while the candidate workspace remained writable. Both arms could read the staged lab configuration and authenticate to the daemon. The raw CLI arm had GND MCP disabled. The MCP arm had an explicit allowlist of the five lab tools and used seven GND MCP calls.

| Metric | A raw CLI | B GND MCP |
|---|---:|---:|
| Independent hardware reward | 0, deadline snapshot | 1, completed submission |
| Agent outcome | 540 s timeout | Completed |
| Recorded tool calls, including failures | 25 | 14 |
| Runner elapsed time | 546.848 s | 486.402 s |
| Recorded time outside tools | 496.224 s through last event | 372.685 s |
| Captured tool-response bytes | 72,278 | 29,971 |

A reached the deadline after saving an edit. The runner kept the timeout status, and a subsequent pass through the same independent verifier scored the saved source. A's reported runner time ends at timeout and excludes this verification. Its time outside tools covers the interval from turn start through the last recorded event. That measure includes provider and client overhead and uses matched tool intervals. B's verifier confirmed D-Cache stayed enabled, DMA completed into AXI SRAM, and the destination and CPU CRC checks passed.

Both trajectories passed the Harbor 0.28.0 ATIF validator. The original run, A's separate snapshot result and the SHA-256-verified hardware receipts remain in the private lab archive. The final PC13 restore returned the expected boot marker, and the daemon released ports 18765 and 7777. [Public benchmark summary](BENCHMARKS.md)

Earlier Windows attempts exposed both an ACL setup error on the original Git directory and missing deny inheritance on existing files. After the administrator applied the descendant ACLs, a restricted process verified denial on the actual files. The successful rerun also required a valid disabled stdio definition for A and read access to the two staged daemon runtime files. A encountered a denied compiler temp directory during the run and subsequently completed a build and flash.

## Earlier real LLM A/B attempt

The CLI accepted the locally configured provider and reported `Not logged in` as informational. Both arms started with model `gpt-6.2-sol` and high reasoning effort.

The physical verifier ran for both arms. The Codex Windows runtime rejected all shell and MCP calls with `app runtime provisioning service is unavailable`. Both arms submitted the initial firmware and received reward 0. Those scores reflect the infrastructure failure.

| Metric | A raw CLI | B GND MCP |
|---|---:|---:|
| First-attempt pass rate | 0 | 0 |
| Tool interaction rounds | 14 | 13 |
| End-to-end wall time | 408.938 s | 296.106 s |
| Observed turn time | 388.029 s | 282.716 s |
| Observed tool time | 0.804 s | 0.858 s |
| Time outside observed tools | 387.225 s | 281.857 s |
| Input tokens | 543,314 | 479,728 |
| Cached input tokens | 517,504 | 441,344 |
| Output tokens | 2,602 | 3,336 |
| Captured context bytes | 1,988 | 1,717 |
| GND MCP calls | 0 | 2 |

The runner uses the same explicit model, reasoning effort, physical board, failing firmware and independent verifier in both arms. It records observed timing and provider usage when available. The two trajectories pass the Harbor 0.28.0 official ATIF-v1.8 validator. The Codex runtime provisioning service must be restored before this becomes a useful model-quality comparison. Rerun with:

```powershell
python scripts/run_ab_eval.py live --model gpt-6.2-sol --run-dir runs/ab/v21-live-next
```

## Physical interaction microbenchmark

One live STM32H743VGT6 session applied 1, 2, 5, 10, 15 and 20 Hz in each arm. Timing covers local client requests through acknowledgements. The client connected directly to daemon IPC.

| Interaction | Requests | Client wall time | Per-command median within daemon |
|---|---:|---:|---:|
| UART commands | 6 | 164.454 ms | 3.119 ms |
| SWD mailbox commands | 6 | 228.162 ms | 6.406 ms |
| SWD mailbox batch | 1 | 79.390 ms | 6.090 ms |

The batch cut wall time by 51.7% relative to six individual UART calls. All 12 mailbox sequences received matching acknowledgements with status 0. UART wake latency after receipt of the matching line was 0.304–0.450 ms. TIM6 ended at PSC 6399 and ARR 249 after requesting 20 Hz.

A separate real FastMCP stdio check applied the same six mailbox steps in one call. The compact success JSON was 66 bytes for build and deploy and 88 bytes for the independent PC13 verification.

## DMA task acceptance

The independent verifier rebuilt and flashed each image. The first and last rows are the two baseline rewards. The middle row isolates cache behavior after the destination moves to AXI SRAM.

| Image | CCR | DMA1 S0 M0AR | LISR | NDTR | SWD destination CRC | CPU CRC | Result |
|---|---|---|---|---:|---|---|---:|
| NOP with DTCM destination | `0x00050200` | `0x20002000` | `0x08` | 1007 | `0x06335372` | `0x06335372` | 0 |
| AXI address change only | `0x00050200` | `0x24001400` | `0x30` | 0 | `0x06335372` | `0x06335372` | 0 |
| Oracle with cache maintenance | `0x00050200` | `0x24001400` | `0x30` | 0 | `0x1DEC340C` | `0x1DEC340C` | 1 |

All three runs used one probe session with D-Cache enabled. The oracle confirms aligned AXI buffers, transfer completion and the expected 1024-byte CRC on SWD and CPU reads.
