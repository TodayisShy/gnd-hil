@AGENTS.md

Start with `inspect_bench` and use its resolved bindings. Apply focused edits or minimal unified diffs to C/H files.

Use `gnd run-script` for fixed UART steps and `interact_and_watch` for an interactive step. Batch fixed SWD parameter changes. Keep the daemon in charge of SWD and UART.

Preserve PA13, PA14 and PWR_CR3. Mass erase, Option Bytes and RDP writes are prohibited. Use the independent verifier for acceptance. See [MCP setup](docs/MCP_SETUP.md).
