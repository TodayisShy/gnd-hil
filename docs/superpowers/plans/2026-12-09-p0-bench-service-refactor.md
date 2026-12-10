# P0 Bench Service Refactor Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:executing-plans to implement this plan task-by-task.

**Goal:** Separate program, bench configuration and runtime state, add graded Fact Gate and Linux UART fallback, and make daemon startup, recovery and UART ownership repeatable.

**Architecture:** Keep the existing MCU session and five MCP tools compatible while making `load_config` resolve an explicit path or `GND_CONFIG`. Put runtime files below the config directory. Add schema-validated bench templates, mode-aware Fact Gate results and a daemon service controller. Extend the existing transport adapters without introducing P1 UI or event-stream APIs.

**Tech Stack:** Python 3.11, Pydantic v2, PyYAML, asyncio, pyserial, pyocd, OpenSSH.

**Spec:** User P0 architecture refactor request in the active conversation.

## Global Constraints

- Preserve STM32 core behavior, five MCP tool names and `.git` deny-read isolation.
- Public templates use only placeholders such as `linux-board-01`, `192.0.2.10`, `COM6` and `/dev/ttyUSB0`.
- P1 Web UI and event streams remain out of scope.
- Every daemon action has a bounded deadline and startup rejects invalid schema before opening hardware.

## Review Focus

- Explicit external config and `GND_CONFIG` resolve `.gnd` beside the config rather than beside source code.
- USB identity matching prefers VID/PID/serial and falls back to physical location or configured port.
- Readonly Linux diagnostics work without architecture, deploy or cross-compiler facts.
- UART-only Linux boards work without SSH or cross-compiler configuration.
- Service commands and MCP self-healing cannot create two daemons or steal an active UART lease.

### Task 1: Config and bench layout

Modify `src/gnd/config.py`, `src/gnd/cli.py`, `src/gnd/mcp.py`, `src/gnd/daemon/server.py`. Add `config.example.yaml`, `boards/_template/linux_soc_ssh.yaml`, `boards/_template/linux_soc_uart.yaml`, `requirements.lock`, and config tests. Implement `load_config(path=None)` with `GND_CONFIG`, explicit config path, and a compatibility fallback only for existing legacy tests. Add `Config.root`, `Config.config_path`, `schema_version`, and strict board binding fields.

### Task 2: Discovery, Fact Gate and Linux routes

Modify `src/gnd/discovery.py`, `src/gnd/board/fact_gate.py`, `src/gnd/recipes/__init__.py`, `src/gnd/daemon/agent_tools.py`, `src/gnd/transport/ssh.py`. Add VID/PID matching, mode-aware Fact Gate (`readonly`, `runtime`, `build`), `linux-soc-uart`, state-sensitive UART command allowlists, proxy bypass and per-board known-host files. Add tests for binding fallback, readonly/build gates and SSH-unreachable UART recovery.

### Task 3: Daemon service lifecycle and UART ownership

Modify `src/gnd/cli.py`, `src/gnd/daemon/server.py`, `src/gnd/daemon/ipc.py`, `src/gnd/uart/client.py`, `src/gnd/mcp.py`. Add `daemon start|stop|restart|status|logs`, structured status persisted under bench `.gnd`, `release_uart` and `acquire_uart`, and MCP startup recovery with a three-second readiness wait. Preserve current `gnd daemon` and `gnd daemon --stop` compatibility. Add fake-daemon tests for token recovery and UART lease cycles.

### Task 4: Steps documentation and release verification

Update MCP descriptions and docs to state batch `steps` first and the UART/SSH division. Add all P0 tests, a public schema-error snippet, and run the full suite. Verify the repo has no P1 UI/event-stream files and no real machine identifiers in public templates.

### Task 5: Acceptance

Run `pytest tests/unit tests/fake_probe`, then the complete suite. Run a config-only daemon status/start/stop smoke test with an external temporary bench directory. Record the exact commit and remaining hardware prerequisites.
