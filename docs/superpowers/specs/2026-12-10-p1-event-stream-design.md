# P1 Read-only Event Stream Design

## Intent

P1 adds an independent, read-only structured event stream for observing agent,
SSH, UART and daemon activity. The stream must remain outside the MCP control
path so an observer cannot delay transport operations, consume a hardware lease,
or alter the existing five MCP tool contracts.

## Goals

- Persist structured events as JSONL below .gnd/events/.
- Keep a bounded in-memory sequence buffer for reconnect replay.
- Stream SSH stdout and stderr chunks as soon as they arrive.
- Correlate one MCP operation and its SSH/UART activity with one operation_id.
- Add gnd watch with channel filtering, sequence replay and reconnect.
- Expose observer and event health metrics through /status and daemon-status.json.
- Preserve the raw UART byte mirror on port 7777.

## Non-goals

- Web pages or browser clients.
- Changes to the five existing MCP tool names or their input and output
  contracts.
- Hardware discovery, flashing or physical verification.
- Remote event forwarding.

## Chosen approach

The daemon owns an EventBus with an event model, a bounded replay ring and
per-observer queues. Each event is written to a board/date JSONL file through a
dedicated persistence queue. Event publication uses put_nowait for observer
queues. A slow observer can lose frames and is counted in dropped_bytes while
SSH and UART work continue independently.

The daemon adds runtime.event_port with a default distinct from the IPC and
UART mirror ports. The event endpoint binds to 127.0.0.1, accepts a read-only
HTTP request authenticated by the existing IPC bearer token, replays events
after since, then sends newline-delimited event JSON. The endpoint never
acquires a board lease.

run_process gains an optional synchronous chunk callback. Its default path
keeps the existing behavior. When an event sink is configured, stdout and
stderr are read concurrently, emitted as chunks, accumulated under the existing
65536 byte limit, and returned with the existing truncation marker. SSH
operation events use the operation ID supplied by the daemon request context.

UART transmit events are emitted at the command write boundary. UART receive
events are emitted by the existing receive loop with the current operation
context when one exists. Boot and background receive data use a system
operation ID so they remain observable without being attributed to a later
agent call.

The CLI watch client prints one line per event with local time, channel and a
short data summary. It reconnects with the newest received sequence after an
EOF or connection error. Ctrl+C closes only the observer connection.

## Event schema

Each event is JSON with these fields:

timestamp, board_id, session_id, operation_id, channel, direction, sequence,
event_type and data.

Channels are agent, ssh, uart and system. Directions are in, out, stdout,
stderr, tx, rx and meta. Event types include agent_request, ssh_operation,
ssh_stdout, ssh_stderr, uart_tx, uart_rx, command_completed and
transport_error.

## Health metrics

The event bus reports the latest SSH and UART activity times, disconnect and
reconnect counters, recent command duration, cumulative dropped_bytes, active
observer count, the current lease holder from P0 and the latest transport
error. The metrics are included in the existing pool board snapshot and
persisted daemon status.

## Offline verification

Tests use fake process runners, fake UARTs, fake daemon sockets and temporary
bench directories. No test opens a physical serial device, enumerates probes,
connects to SSH, or invokes a flashing path.
