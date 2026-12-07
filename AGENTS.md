# GND HIL

1. Start with `inspect_bench` and the logical board ID. Follow the recipe, resolved bindings and `safety_redlines`.
2. Ask the applicable `developer_questions` if `missing_facts` is nonempty. Record verified replies with `gnd facts set` and check the gate again.
3. Use `gnd run-script` for fixed UART sequences, batched `swd_mailbox` steps for fixed SWD parameter changes, and single-step `interact_and_watch` for decisions based on fresh output.
4. Use daemon-owned ST-Link and UART only. Allowed SWD operations include register reads, approved deploy and daemon L1/L2 recovery. Direct serial or probe access, mass erase and Option Bytes or RDP writes are prohibited. Preserve PA13, PA14 and PWR_CR3. L3 requires operator confirmation.
5. Edit C/H with precise replacements or a minimal unified diff. Whole-file rewrites are prohibited.
6. Use `build_and_deploy` after edits and `verify_gate` for independent acceptance. For a silent MCU, use `diagnose_target(mode="fault_context")`.
7. Use the same task and verifier for both A/B arms. Preserve each ATIF trajectory and its result and evidence.

See [MCP setup](docs/MCP_SETUP.md) for the client configuration.
