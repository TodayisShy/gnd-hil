# GND HIL architecture

![Three layers connect the resident daemon, the agent tool surface and independent board verification.](assets/gnd_architecture.png)

## Resident daemon and transport ownership

One daemon holds each board's serial and debug transports. The per-board FIFO uses request deadlines, and the hardware lease serializes operations that would conflict with deployment or readback. The serial worker keeps the handle open with hardware and software flow control disabled. It reads short blocks into a cursor-indexed ring and wakes matchers on completed lines. After 150 ms without new bytes, a pending partial line becomes matchable.

The daemon accepts authenticated HTTP on loopback port 18765. Its read-only UART mirror on loopback port 7777 preserves wire bytes. The Windows verification host restricts agent access to the candidate workspace and deployable build output. The daemon retains ownership of protected evidence.

## Topology and the Fact Gate

`gnd scan` enumerates serial ports, debug probes and installed tools. Optional probe and SSH checks enrich discovery. With the daemon running, scans can include lease ownership and live SWD verification. The serial resolver can use a configured USB fingerprint to survive port reassignment, and ambiguous bindings are treated as missing prerequisites.

`inspect_bench` applies the selected recipe to discovery, configured runtime bindings and `boards/<board_id>/board_facts.yaml`. It returns `missing_facts`, corresponding `developer_questions` and hardware safety limits. An agent asks the operator to verify missing facts and records confirmed values with `gnd facts set <board_id> <key> <value>` before retrying. It uses confirmed values for memory boundaries and hardware access.

| Recipe | Transport and status |
|---|---|
| `mcu-cortex-m` | SWD and UART with Arm GNU Toolchain, CMake and Ninja. STM32H743VGT6 is the validated board. |
| `linux-soc-ssh` | SSH and UART with configured SSH host and cross-compiler. The adapter supports deployment and bounded health diagnostics. |
| `jtag-generic` | The Fact Gate checks JTAG and an available OpenOCD or probe-rs tool. Adapter support and acceptance coverage depend on the target. |

## Agent tools and UART routing

| MCP tool | Responsibility |
|---|---|
| `inspect_bench` | Resolve a board, verify readiness and surface operator questions. |
| `build_and_deploy` | Stage source, build, deploy and observe the boot state. |
| `interact_and_watch` | Run one cursor-scoped step or a batch, including SWD mailbox steps. |
| `diagnose_target` | Read fault context, decode registers, inspect DMA and cache, or summarize a map. |
| `verify_gate` | Independently rebuild and apply the selected physical acceptance criteria. |

FastMCP forwards tool requests to the daemon through async HTTP. When a command needs a model decision, `interact_and_watch` marks a starting cursor and waits for a regex match against new data. The server condenses responses to keep logs from dominating context. Fixed, repeatable UART sequences go through `gnd run-script` and `POST /api/v1/uart/script`. A script can send, wait for a pattern, delay and abort or continue after failure. SWD mailbox batches write arguments and use sequence-matched acknowledgements without reopening the probe.

## Silent boot and Cortex-M fault evidence

When a deployment produces no UART boot marker, the MCU boot path uses SWD to inspect the program counter and exception state. It can classify a configured fault exception, a corroborated self-branch, or a silent timeout. `read_fault_context` reads the fault status and valid address registers, checks the exception return and stack layout against valid RAM, then extracts the stacked PC and LR when available.

The build checks effective flags including `-g`, `-funwind-tables` and `-fno-omit-frame-pointer`. The verifier checks the ARM ELF and its required debug and unwind sections. Symbolization sends validated instruction addresses to `arm-none-eabi-addr2line` against the matching ELF. The source location depends on valid exception evidence and a matching image. See the measured BusFault example in the benchmark report. [Benchmarks](BENCHMARKS.md)

## Independent physical acceptance

`verify_gate` creates a fresh build from the submitted source and the verifier's startup and linker configuration. It deploys the image, checks board-specific preconditions and measures through independent SWD readback. The PC13 task measures rising edges in GPIO input data. The DMA task checks buffer regions, stream status and destination CRC along with the CPU witness. The verifier writes its result and a SHA-256 evidence receipt.

Windows A/B trials use a Git-free staging workspace and deny-read ACLs for private source, the original Git history and evidence. Both arms start with an independently verified failing seed. The evaluation preserves ATIF traces and records a separate snapshot score when a timed-out arm needs follow-up measurement.

## Verified local skills

- `hil-routing-guard` chooses the script or interactive route and addresses transport ownership.
- `arm-elf-forensics` covers ELF inspection, symbolization and linker layout.
- `swd-probe-recovery` covers safe readback and bounded reset recovery.
- `stm32h7-memory-dma` covers DMA memory domains, cache-line alignment and maintenance.

Skill cards are available through both agent discovery paths. The offline suite executes the five documented binutils and pyOCD command examples against the local environment and a synthetic ELF fixture. [Skill cards](../skills/)
