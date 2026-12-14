# Runtime boundaries

## Control

CLI and MCP clients send authenticated requests to the loopback daemon
(default port 18765). The daemon resolves the board configuration and serial
binding. Requests share a per-board lease. The MCU session serializes probe
access and keeps the UART reader independent of SWD work. Explicit UART
release persists until acquisition. Linux boards use pooled SSH/UART sessions.

## Observation

The byte mirror on 7777 is read-only. The authenticated event service on
18766 provides sequence-based replay from a bounded buffer. Per-observer
queues isolate slow consumers. JSONL logs live under the external bench's
`.gnd/events` directory. Keep logs and IPC credentials private.

## Hardware and policy

The backend enforces erase restrictions and nRST wiring. AP reads avoid
initializing the debug core. The external ELF policy validates image format,
optionally waits for a configured boot pattern and supports live CRC checks.
A trusted package can implement `McuPolicy` and register a factory under
`gnd.policies`. Configuration selects the factory at session creation.
Plugins execute in the daemon process and must respect board leases.

See [MCP setup](MCP_SETUP.md) and [policy registration](../README.md#policy-plugins).
