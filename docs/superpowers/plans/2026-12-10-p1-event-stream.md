# P1 Read-only Event Stream Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox syntax for tracking.

**Goal:** Add a non-blocking structured event stream, chunked SSH output, health metrics and the gnd watch terminal observer while preserving P0 control and UART mirror behavior.

**Architecture:** Add an EventBus module owned by the daemon. It assigns monotonic sequences, persists JSONL asynchronously, keeps a bounded replay ring and gives each observer an independent bounded queue. Add a separate authenticated event listener beside the existing IPC and UART mirror listeners. Thread one operation ID through daemon dispatch, SSH output and UART writes and reads. Keep the existing SSH result shape and raw UART mirror unchanged.

**Tech Stack:** Python 3.11, asyncio, Pydantic v2, OpenSSH subprocesses, pytest.

**Spec:** docs/superpowers/specs/2026-12-10-p1-event-stream-design.md

## Global Constraints

- Pure offline execution. Tests use only tests/unit and tests/fake_probe fakes and mocks.
- Do not open real serial ports, enumerate physical hardware, connect to SSH, or flash hardware.
- Keep the five existing MCP tools and their input/output contracts unchanged.
- Keep port 7777 as the raw UART byte mirror.
- Bind the structured event listener to 127.0.0.1 and authenticate with the existing IPC bearer token.
- Observer queues and persistence publication must never block SSH, UART or MCP control execution.
- Public examples and new tests use placeholders and no personal absolute paths.
- P2 Web UI remains out of scope.

## Review Focus

- A slow observer must drop only its own frames and increment dropped_bytes while SSH completes on schedule.
- A reconnecting observer must receive replay frames after since without duplicate sequence numbers.
- A full stdout or stderr stream must retain the existing truncation and final response shape.
- A UART receive event arriving outside an agent operation must use a system operation ID.
- An invalid or stale observer token must be rejected without affecting the daemon.

### Task 1: Event model and non-blocking bus

**Files:**
- Create: src/gnd/daemon/events.py
- Modify: src/gnd/config.py
- Test: tests/unit/test_events.py

**Interfaces:**
- Produce Event, EventBus.emit, EventBus.subscribe, EventBus.unsubscribe and EventBus.metrics.
- EventBus.emit is synchronous and non-blocking for observer queues.
- EventBus.subscribe returns a replay list and an observer handle with an async next-event method.

- [ ] Write failing tests for schema fields, monotonic sequence, JSONL persistence, replay by cursor and observer-local dropped_bytes.
- [ ] Run the focused event tests and verify they fail because the module does not exist.
- [ ] Implement Event and EventBus with a bounded replay deque, asynchronous persistence writer and independent bounded observer queues.
- [ ] Add RuntimeConfig.event_port with a distinct default and reject collisions with http_port and mirror_port.
- [ ] Run the focused event tests and verify they pass.

### Task 2: SSH chunk streaming and operation correlation

**Files:**
- Modify: src/gnd/transport/ssh.py
- Modify: src/gnd/daemon/agent_tools.py
- Test: tests/fake_probe/test_transports.py
- Test: tests/unit/test_events.py

**Interfaces:**
- Extend run_process with an optional non-blocking chunk callback.
- Extend SshAdapter with an optional event sink and operation_id keyword while preserving existing callers.
- AgentBench passes the daemon operation ID to SSH and emits agent_request and command_completed events.

- [ ] Write failing fake-runner tests proving stdout and stderr chunks are published before process completion and final return values retain truncation behavior.
- [ ] Run the focused tests and verify the expected missing callback/event failure.
- [ ] Implement concurrent chunk readers with bounded accumulation and existing result semantics.
- [ ] Wire SSH operation, stdout, stderr, completion and transport_error events through EventBus.
- [ ] Run the focused transport and event tests and verify they pass.

### Task 3: UART events and daemon event listener

**Files:**
- Modify: src/gnd/uart/client.py
- Modify: src/gnd/daemon/agent_tools.py
- Modify: src/gnd/daemon/server.py
- Modify: src/gnd/transport/pool.py
- Test: tests/fake_probe/test_ipc.py
- Test: tests/unit/test_uart_routing.py

**Interfaces:**
- UartClient accepts an optional event sink and operation context without changing existing constructor behavior.
- AgentBench owns the EventBus and exposes a status snapshot containing event health metrics.
- server.py starts a separate authenticated read-only event listener on RuntimeConfig.event_port.

- [ ] Write failing fake UART and fake socket tests for uart_tx, uart_rx, authenticated event replay, invalid token rejection and raw mirror availability.
- [ ] Run the focused tests and verify they fail before listener and event integration exists.
- [ ] Add UART tx/rx event emission with system operation IDs for background traffic.
- [ ] Add daemon event listener with replay, live subscription, channel filtering and observer-local disconnect behavior.
- [ ] Add event health fields to pool snapshots, /status and daemon-status.json.
- [ ] Run the focused IPC, UART and pool tests and verify they pass.

### Task 4: gnd watch CLI

**Files:**
- Modify: src/gnd/cli.py
- Create: src/gnd/daemon/watch.py
- Test: tests/unit/test_watch.py

**Interfaces:**
- Add gnd watch --board BOARD_ID [--since SEQ] [--channel all|ssh|uart|agent].
- Watch connects to the event listener with the existing token, formats one timeline line per event and reconnects from the newest sequence.
- Ctrl+C ends the observer without sending a daemon control request.

- [ ] Write failing tests for timeline formatting, channel filtering and reconnect cursor handling.
- [ ] Run the focused tests and verify they fail because watch is not registered.
- [ ] Implement the read-only watch client and CLI parser branch.
- [ ] Run focused watch tests and verify they pass.

### Task 5: Release verification

**Files:**
- Modify: README.md or README_zh.md only if a concise watch usage section is needed.
- Test: full tests under tests/unit and tests/fake_probe.

- [ ] Run python -m pytest -q with the repository's configured testpaths and no hardware tests.
- [ ] Run python -m compileall -q src.
- [ ] Run git diff --check.
- [ ] Scan new and modified public files for real board IDs, private IPs, absolute personal paths and passwords.
- [ ] Record the exact test count and any pre-existing repository identifiers that were left outside the new public examples.
