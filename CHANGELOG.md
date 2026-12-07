# Changelog

## v1.0.0 · 2026-12-07

- Added resident UART reading with a 150 ms quiet-period flush, cursor-scoped matching, asynchronous MCP forwarding, deadline-bound board FIFO leases and a daemon-run script channel.
- Added SWD memory-mailbox batching and four locally verified diagnostic skills.
- Completed the true-hardware DMA A/B comparison with a separate deadline-snapshot score for the Raw CLI arm.
- Published bilingual onboarding, architecture and benchmark documentation, reproducible figures and a sanitized configuration template.

## v2.0 development milestone

- Added board-aware topology discovery, the Fact Gate and recipe-specific runtime prerequisites.
- Added silent-boot SWD probing, Cortex-M exception diagnostics, ELF and linker-map analysis, and Linux SSH and JTAG transport scaffolding.
- Hardened board protection and recovery rules and added isolated evidence exports.

## Phase 1

- Replaced the one-shot lifecycle with a resident daemon that owns UART and SWD, an authenticated local IPC surface and a read-only UART mirror.
- Added a PC13 task scaffold, clean verification builds, physical SWD measurements and Harbor/ATIF exports.

## Single-task prototype

- Established commanded PC13 frequency changes and independent GPIO readback on STM32H743VGT6.
- Measured the original six-point sweep and its inter-point gaps.
