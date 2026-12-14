# GND HIL

[简体中文](README_zh.md) · [Architecture](docs/ARCHITECTURE.md) · [Benchmarks](docs/BENCHMARKS.md) · [Changelog](CHANGELOG.md)

GND takes its name from electrical ground and physical grounding for language models. It is a resident hardware-in-the-loop debugging microkernel and independent physical acceptance layer for coding agents such as Claude Code, Codex and Cursor.

## What it addresses

| Failure mode | GND mechanism |
|---|---|
| Cold probe startups and contested serial handles | The daemon retains per-board transports and serializes operations with deadline-bound leases. |
| Dropped UART commands, prompts without newlines and noisy logs | Fixed scripts and cursor-scoped interaction share a persistent UART. A silent partial line flushes after 150 ms. Responses are bounded. |
| Guesswork after silent crashes or memory-domain faults | SWD captures registers and fault frames. ELF and linker-map diagnostics tie observations to source and memory regions. |
| Rewards that firmware can report for itself | A separate verifier rebuilds and flashes submitted source, measures physical state and writes a hashed evidence receipt. |

## Architecture

![Coding agents and scripts reach a resident daemon through MCP and loopback IPC. The daemon owns hardware sessions and routes evidence to an independent verifier.](docs/assets/gnd_architecture.png)

The transport pool keeps hardware ownership in the daemon. Five high-level MCP tools cover discovery, deployment, interaction, diagnosis and verification. Fixed UART sequences run through the script endpoint. Board recipes and independent acceptance gates define the available operations and evidence. [Architecture](docs/ARCHITECTURE.md)

## Measured on STM32H743VGT6

| Measure | Result |
|---|---:|
| DMA hardware reward, Raw CLI / GND MCP + Skills | **0 / 1** |
| Observed calls and tool-response volume | **25 / 14** and **72,278 / 29,971 B** |
| GND MCP completed run | **486.402 s**, including 7 GND MCP calls |
| Back-to-back UART script | **50/50** acknowledgements in **1.534 s**, zero disconnects |
| Complete-line wake latency | **0.234 ms** median, **1.163 ms** maximum |
| Six UART calls / one SWD mailbox batch | **164.454 / 79.390 ms** |
| PC13 total inter-point gap, prototype / persistent session | **15.465 / 1.339 s** |

The DMA comparison used one run per arm. The Raw CLI arm reached 540 s and its saved snapshot was independently scored. Tool-response bytes measure captured payloads. The measurements, acceptance criteria and timing definitions are documented in the benchmark report. [Benchmarks](docs/BENCHMARKS.md)

## Five-minute quickstart

The validated bench uses Windows, Python 3.11, an STM32H743VGT6, ST-Link and a USB UART. Install Arm GNU Toolchain and the CMSIS device pack matching the target. Connect SWD and ground, and wire USART1 on PA9/PA10 with a common ground. The supplied profile uses a 64 MHz reset clock and PC13 output.

~~~powershell
conda create -n hil_stm32 python=3.11 cmake ninja -y
conda activate hil_stm32
python -m pip install -e ".[mcp,test]"
Copy-Item ./config.example.yaml ./config.yaml
~~~

Set the actual COM port, probe UID and executable paths in the local config. Use the probe label or `python -m pyocd list --probes` before the daemon starts. Confirm the binding with `gnd scan`. Keep the local config and raw run records private. [Example config](config.example.yaml)

~~~powershell
gnd scan
gnd doctor --recipe mcu-cortex-m
python -m pytest tests/unit tests/fake_probe
gnd daemon
~~~

In a second terminal with the same environment, register GND with the client you use.

~~~powershell
claude mcp add --transport stdio gnd -- (Get-Command python).Source -m gnd.mcp
codex mcp add gnd -- (Get-Command python).Source -m gnd.mcp
~~~

Start an agent session with `inspect_bench` using board ID `stm32h743vgt6`. Cursor can use the same Python stdio entry point through its MCP configuration. Stop the daemon with `gnd daemon --stop` when the bench is idle. [MCP and script setup](docs/MCP_SETUP.md)
## Quick Linux bench setup

Generate an external, placeholder-only bench directory before connecting a target.

```powershell
gnd init --profile linux-soc-ssh --output .\bench --board-id linux-board-01
gnd --config .\bench\config.yaml daemon start
gnd --config .\bench\config.yaml watch --board linux-board-01
```

Linux SSH boards can use `transfer_mode: scp` or `transfer_mode: nfs`. NFS pushes
copy to a temporary file and atomically replace the destination. The SCP path
uses the configured SSH host key file and long operation timeout.

## External MCU firmware and policy plugins

Create a bench outside this repository. Replace serial, target, probe UID and
clock placeholders before starting the daemon. Only `init` creates files offline.

```powershell
gnd init --profile generic-elf-uart --output ..\bench --board-id mcu-01
$env:GND_CONFIG = "..\bench\config.yaml"
gnd daemon start
gnd flash-elf .\build\firmware.elf --board mcu-01 --verify --sector-erase
gnd uart release --board mcu-01
gnd peek 0x20000000 16 --format u32 --board mcu-01
gnd reset --mode auto --board mcu-01
gnd uart acquire --board mcu-01
gnd peek 0x20000000 16 --format hex --config ..\bench\config.yaml
```

- All five operations use authenticated daemon IPC and the selected board lease.
  `peek` length is in bytes (1–65536). `u32` decodes little-endian words.
  `raw` writes bytes directly to stdout. Some peripheral registers have read
  side effects. Read only addresses safe to sample.
- `generic-elf-uart` accepts external 32-bit ARM executable ELF files with loadable
  segments, including hard-float builds. Check the target and linker layout.
  MCP `build_and_deploy` accepts the ELF path in `source_dir`. Optional board
  `boot_regex` matches bytes after the UART cursor. Without it, `UNOBSERVED`
  means no boot assertion was requested. The byte mirror defaults to 7777.
  Reacquire the UART before flashing.
- `clock_hz` overrides the board core clock. `probe.frequency_hz` sets SWD speed.
  Set `nrst_wired` in board facts or configuration. An explicit false wins,
  and unknown wiring uses SYSRESETREQ. `--mode nrst` requires confirmed wiring.
  `probe.chip_erase` defaults to `sector`. `auto` or `chip` requires
  `safety.mass_erase_allowed: true` in board facts. `--sector-erase` always wins.
  Verification is enabled by default. A read-back mismatch leaves the core halted.
- `stm32` and `stm32-pc13-bench` generate the legacy profile. Its build flags,
  path checks, mandatory verification and acceptance protocol live in
  `gnd.recipes.bench_build` and `gnd.recipes.bench`.

Implement `gnd.recipes.policy.McuPolicy` or extend `ExternalElfPolicy`.
Register a zero-argument factory in the plugin's `pyproject.toml` and install
it into the daemon environment.

```toml
[project.entry-points."gnd.policies"]
custom = "example_plugin:Policy"
```

Select `recipe: generic-elf-uart` and `policy: custom` in the trusted board
configuration. Restart the daemon after changing policy. Missing or duplicate
registrations fail closed. Plugins run in-process with daemon privileges.
Use `validate` for direct IPC artifacts, `deploy` for MCP deployment, and
`verify_gate` for acceptance. The backend enforces physical erase and reset
constraints independently of the built-in policies.
