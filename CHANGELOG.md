# Changelog

## Unreleased

- Split the hardware runtime from evaluation and dataset production.
- Support external ELF deployment, UART handoff, AP reads and trusted policy plugins.

## v1.0.0 · 2026-12-07

- Added resident UART reading with a 150 ms quiet-period flush, cursor-scoped matching, asynchronous MCP forwarding, deadline-bound board FIFO leases and a daemon-run script channel.
- Added SWD memory-mailbox batching and four locally verified diagnostic skills.

## v2.0 development milestone

- Added board-aware topology discovery, the Fact Gate and recipe-specific runtime prerequisites.
- Added silent-boot SWD probing, Cortex-M exception diagnostics, ELF and linker-map analysis, and Linux SSH and JTAG transport scaffolding.
- Hardened board protection and recovery rules.

## Phase 1

- Replaced the one-shot lifecycle with a resident daemon that owns UART and SWD, an authenticated local IPC surface and a read-only UART mirror.
