---
name: hil-routing-guard
description: Use when sending UART commands, batching fixed HIL sequences, or diagnosing a live board.
---

# HIL routing

Start with `inspect_bench(board_id)`. Use its resolved UART, SWD and board facts.

Use `gnd run-script steps.yaml` for fixed UART sequences. Specify `send`, `expect_regex`, `timeout_s`, `delay_ms`, and `on_fail` as needed.

Batch deterministic SWD mailbox writes in `interact_and_watch.steps`.

Use single-step `interact_and_watch` with `wait_pattern` for decisions that depend on the fresh reply. Check `start_cursor`, `cursor` and `matched`.

Use the daemon for all UART and SWD. Direct pyserial, pyOCD live sessions and STM32_Programmer_CLI are prohibited.

Use the bound probe and serial fingerprint. Stop and report unresolved facts or ambiguous device bindings.
