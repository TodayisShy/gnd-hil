---
name: swd-probe-recovery
description: Use when a board is silent after reset or SWD register evidence is needed.
---

# SWD recovery

Use `inspect_bench` and the bound ST-Link. Use `diagnose_target` with `regs_decode` or `fault_context` for daemon-owned readback.

For L1 SYSRESETREQ, call authenticated daemon route `recover` with `board_id` and `level=1`. For L2 connect-under-reset, use `level=2`. Compare the returned UART cursor, probe generation and boot state before continuing.

Use the Python IPC client for these routes while the daemon owns SWD.

```python
from gnd.config import load_config
from gnd.daemon.ipc import request
cfg = load_config()
receipt = request(cfg, "recover", board_id=cfg.board, level=1)
```
The offline pyOCD metadata checks below are safe with the daemon stopped.

```text
python -m pyocd list --targets --name stm32h743 --no-config
python -m pyocd pack show
```
Use operator-confirmed L3 only via the configured power-control backend. Mass erase, Option Bytes and RDP writes are prohibited. Preserve PA13, PA14 and PWR_CR3.
