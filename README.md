# GND HIL

[中文](README_zh.md) · [Architecture](docs/ARCHITECTURE.md) · [MCP setup](docs/MCP_SETUP.md)

The `main` branch provides the hardware runtime, CLI and MCP server. Use the
[harbor branch](https://github.com/TodayisShy/gnd-hil/tree/harbor) for dataset
production and its versioned evaluation procedures. Use separate bench
configurations and run only one daemon per physical board.

Install with Python 3.11+ and `python -m pip install -e ".[mcp,test]"`.
Initialize a bench, review the generated board facts and replace placeholders
before starting the daemon. Set `GND_CONFIG` in every client environment.

## Quick Linux bench setup

Generate an external, placeholder-only bench directory before connecting a target.

```powershell
gnd init --profile linux-soc-ssh --output .\bench --board-id linux-board-01
gnd --config .\bench\config.yaml daemon start
gnd --config .\bench\config.yaml watch --board linux-board-01
```

Use `gnd --config .\bench\config.yaml facts check` for offline checks. Repeating
`init` refuses to replace either configuration file unless you pass `--force`.
Omit `serial` for SSH-only operation. Set `ssh.host` for direct connections
(the host overrides any alias and bypasses SSH config), or use only `ssh.alias`
to resolve the destination through local OpenSSH settings. Check `effective_target`
after discovery or execution. Restart the daemon after changing the configuration.

```powershell
$env:GND_CONFIG = ".\bench\config.yaml"
gnd push .\model.bin models/model.bin --board linux-board-01 --timeout-s 300
gnd pull results/report.csv .\report.csv --board linux-board-01
```

Relative remote paths use `ssh.remote_root` for SCP or the host mount
`ssh.nfs_root` for `ssh.transfer_mode: nfs`. Both directions stage the file beside
its destination before replacing it. The default operation ceiling is 600 seconds
(`runtime.max_operation_timeout_s`), with 10 seconds of IPC margin (`runtime.ipc_margin_s`).

`gnd daemon status` shows each board's link, lease and health separately.
Verification becomes stale after 60 seconds. Polling status performs no hardware
operations. The daemon checks for snapshot changes every 100 ms. If IPC fails,
a cached snapshot is marked `cached` and cannot confirm a running daemon.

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
- `stm32` initializes a Cortex-M bench for externally built firmware. No fixed
  UART handshake is required. `verify_gate` with `kind: memory-crc32` reads
  the live target within a declared memory region, without deploying firmware.
  Specify `address`, `length` and `expected_crc32` as integers.

## Policy plugins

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
