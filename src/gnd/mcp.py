import argparse
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, StrictInt

from gnd.config import load_config
from gnd.daemon.interaction import InteractionStep
from gnd.daemon.ipc import async_request


class VerifySpec(BaseModel):
    model_config = ConfigDict(extra="forbid")

    source_dir: str | None = None
    kind: str = Field(min_length=1)
    address: int | None = Field(default=None, ge=0, le=0xFFFFFFFF)
    length: int | None = Field(default=None, gt=0, le=65536)
    expected_crc32: int | None = Field(default=None, ge=0, le=0xFFFFFFFF)


def create_server(cfg, dispatch=async_request):
    from mcp.server.fastmcp import FastMCP

    server = FastMCP("gnd-hil")

    async def call(route, **data):
        return (await dispatch(cfg, route, **data))["data"]

    @server.tool()
    async def inspect_bench(board_id: str | None = None, recipe: str | None = None,
                            details: bool = True) -> dict:
        """Discover devices and check that board facts and tools are ready."""
        result = await call("inspect_bench", board_id=board_id, recipe=recipe)
        if details or "gate" not in result:
            return result
        board = result["board_id"]
        gate = result["gate"]
        transport = result.get("topology", {}).get("boards", {}).get(board, {})
        snapshot = result.get("snapshot") or {}
        return {"board_id": board, "status": gate["status"], "recipe": gate["recipe"],
                "missing_facts": gate["missing_facts"], "developer_questions": gate["developer_questions"],
                "uart": snapshot.get("port") or transport.get("serial_port"),
                "swd_verified": snapshot.get("swd_verified", transport.get("swd_verified")),
                "safety_redlines": gate["safety_redlines"], "snapshot": result.get("snapshot")}

    @server.tool()
    async def build_and_deploy(board_id: str, source_dir: str, details: bool = False) -> dict:
        """Build and deploy the configured project, then inspect its boot state."""
        return await call("build_and_deploy", board_id=board_id, source_dir=source_dir, compact=not details)

    @server.tool()
    async def release_uart(board_id: str) -> dict:
        """Release the daemon's UART handle for an external terminal while keeping the daemon running."""
        return await call("release_uart", board_id=board_id)

    @server.tool()
    async def acquire_uart(board_id: str) -> dict:
        """Reacquire the configured UART handle after an external terminal is closed."""
        return await call("acquire_uart", board_id=board_id)

    @server.tool()
    async def interact_and_watch(board_id: str, channel: Literal["uart", "ssh", "swd_mailbox"] | None = None,
                           command: str | None = None, wait_pattern: str | None = None,
                           timeout_s: float | None = None, hz: StrictInt | None = None,
                           steps: list[InteractionStep] | None = None) -> dict:
        """Submit ordered steps first, each with its own wait_pattern and timeout_s. UART handles boot and point diagnostics, while SSH handles batch loops. SWD mailbox steps take hz and return their ACK."""
        return await call("interact_and_watch", board_id=board_id, channel=channel, command=command,
                    wait_pattern=wait_pattern, timeout_s=timeout_s, hz=hz,
                    steps=[step.model_dump(exclude_none=True) for step in steps] if steps is not None else None)

    @server.tool()
    async def diagnose_target(board_id: str, mode: Literal[
        "fault_context", "dma_cache", "map_summary", "regs_decode", "system_health"
    ], controller: int = 1, stream: int = 0, register: str | None = None) -> dict:
        """Read live diagnostics or the linker map for the last deployed image."""
        return await call("diagnose_target", board_id=board_id, mode=mode, controller=controller,
                    stream=stream, register=register)

    @server.tool()
    async def verify_gate(board_id: str, spec: VerifySpec, details: bool = False) -> dict:
        """Check live memory-crc32 or invoke the configured board policy."""
        return await call("verify_gate", board_id=board_id, spec=spec.model_dump(exclude_none=True), compact=not details)

    return server


def main(argv=None):
    parser = argparse.ArgumentParser(prog="gnd-mcp")
    parser.add_argument("--config", type=Path, default=None)
    args = parser.parse_args(argv)
    create_server(load_config(args.config)).run()


if __name__ == "__main__":
    main()
