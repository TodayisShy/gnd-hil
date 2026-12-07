# GND HIL MCP setup

The stdio MCP process forwards requests to the local GND daemon. Start the
daemon under the account that owns the configured probe, serial port, and
SSH credentials. The MCP process needs read access to the daemon's local IPC
token in `.gnd`.

## Install and start

From the `gnd-hil` checkout, install the project with its MCP extra and start
the daemon.

```powershell
conda activate hil_stm32
python -m pip install -e ".[mcp]"
gnd daemon
```

Register the Python environment's interpreter as a **stdio** MCP server
with arguments `-m` and `gnd.mcp`. Use the command for your MCP client.

```powershell
$gndPython = (Get-Command python).Source
codex mcp add gnd -- $gndPython -m gnd.mcp
claude mcp add --transport stdio gnd -- $gndPython -m gnd.mcp
```

Clients that accept an `mcpServers` JSON object can register the same
command and arguments.

```json
{
  "mcpServers": {
    "gnd-hil": {
      "command": "<PATH_TO_PYTHON>",
      "args": ["-m", "gnd.mcp"]
    }
  }
}
```

Run `inspect_bench` after connecting. The MCP server also exposes
`build_and_deploy`, `interact_and_watch`, `diagnose_target`, and
`verify_gate`. The daemon binds its IPC and UART mirror to loopback. The
UART mirror is read-only. Keep the token, daemon configuration, and SSH
credentials in directories owned by the lab account.

## Fixed UART sequences

Use `gnd run-script steps.yaml` while the daemon is running. The file can be YAML or JSON. This example waits for the PC13 firmware acknowledgement before continuing.

```yaml
steps:
  - send: SET_HZ 5
    expect_regex: '^OK HZ=5$'
    timeout_s: 0.5
    delay_ms: 20
    on_fail: abort
  - send: SET_HZ 10
    expect_regex: '^OK HZ=10$'
    timeout_s: 0.5
    on_fail: continue
```

The authenticated daemon endpoint is `POST /api/v1/uart/script`. Each result includes its step index, cursor window, match status and timing. Use single-step `interact_and_watch` when the next command depends on the UART response.

## First A/B run

On Windows, stage a new bench directory outside the checkout before starting a live comparison. Run the daemon against the staged config and use that same config for both arms. Use a normally launched Codex CLI terminal. The sandbox preflight must be able to apply deny-read ACLs to the original protected paths, including Git history and archived trial evidence. Include other local copies of protected evidence with `--private-path`.

```powershell
$bench = Join-Path ([System.IO.Path]::GetTempPath()) 'gnd-dma-ab'
python scripts/run_ab_eval.py prepare-isolated $bench
gnd --config "$bench/config.yaml" daemon
# In a second terminal
$bench = Join-Path ([System.IO.Path]::GetTempPath()) 'gnd-dma-ab'
python scripts/run_ab_eval.py live --model gpt-6.2-sol --reasoning-effort medium --timeout 540 --config "$bench/config.yaml" --run-dir "$bench/runs/ab/trial-01"
```

Use identical task sources, physical board and acceptance thresholds for both
groups. Use the raw CLI for one agent session and the five MCP tools for the
other. Save each session's ATIF-v1.8 trajectory and its verifier's `result.json`
under separate input directories with `agent/trajectory.json` next to the
result's directory. Include observed tool responses in ATIF observations or
record their UTF-8 sizes in `extra.response_bytes`.

```powershell
python scripts/run_ab_eval.py --baseline-raw-cli runs/ab/baseline_raw_cli --gnd-mcp runs/ab/gnd_mcp --output runs/ab/report.md
```

The report aggregates the supplied trials. It displays unavailable context-byte
counts when the trial did not capture the response size or body.

## Linux boards

Assign each Linux board a UART and a single-label SSH alias in
`config.yaml`. OpenSSH resolves the alias through the lab account's SSH
configuration. The optional `ssh.host` and `ssh.port` fields configure
explicit TCP reachability checks for discovery.

```yaml
boards:
  linux-lab:
    recipe: linux-soc-ssh
    serial:
      port: COM12
      baudrate: 115200
      timeout_s: 0.05
    ssh:
      alias: gnd-linux-lab
      cross_compiler: "<PATH_TO_AARCH64_GCC>"
      remote_root: /tmp/gnd-artifacts
```

Configure the matching OpenSSH entry under the daemon account. Provision that
account with a trusted board host key and a key-based login. The daemon
requires strict host-key checking and uses noninteractive SSH. Check the
resolved OpenSSH entry with `ssh -G gnd-linux-lab`. Set
`ssh.known_hosts` to a dedicated host-key file if the lab uses one.

```sshconfig
Host gnd-linux-lab
    HostName linux-lab.example.internal
    User hil
    IdentitiesOnly yes
```

POSIX hosts default to OpenSSH connection multiplexing. The adapter starts a
master on demand and gives SSH and SCP the same private control socket.
Native Windows defaults to individual SSH and SCP connections. Set
`ssh.multiplex: true` on Windows only for an OpenSSH build with working
control sockets. Set it to `false` to use individual connections on POSIX.

The Linux adapter provides `uname`, `uptime`, `memory`, and `disk`
operations. A health check reads `uptime`, `/proc/meminfo` and recent `dmesg` alongside
UART boot state. Command evidence identifies the starting and ending UART
cursors. An incomplete capture indicates a UART disconnect or expiry of the
starting cursor.

Provision the deploy directory with mode `0700` under the Linux lab
account. Keep its parent directories under trusted ownership and use
ordinary directories for deployment paths. The adapter stages the local
artifact in the destination directory and publishes it after SCP succeeds.

## Recovery

Recovery uses a board-specific debug backend for L1 SYSRESETREQ and L2
connect-under-reset. L3 requires both an injected power-control plugin and
the caller's explicit `confirm: true`. Each action records the UART cursor
before it runs so that later boot evidence can be attributed to that action.
