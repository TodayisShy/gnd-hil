"""Project cached observations into a common snapshot without probing devices."""
from datetime import datetime, timezone

from gnd.recipes import MCU_RECIPES
from gnd.transport.target import effective_target


def interface(configured, *, connected=False, detected=False, released=False,
              holder=None, error=None, verified=None, unsupported=False):
    if unsupported:
        link = "unsupported"
    elif not configured:
        link = "not_configured"
    elif connected:
        link = "connected"
    elif error:
        link = "error"
    else:
        link = "detected" if detected else "missing"
    health = "unverified"
    if error:
        health = "degraded"
    elif verified:
        age = (datetime.now(timezone.utc) - datetime.fromisoformat(verified)).total_seconds()
        health = "ok" if connected and age < 60 else "stale"
    if not configured or unsupported:
        holder = None
        released = False
    return {"link": link, "lease": "busy" if holder else "released" if released else "idle",
            "holder": holder, "health": health, "last_verified_at": verified, "last_error": error}


def snapshot(bench, board_id=None):
    cached = bench.pool.snapshot()
    if bench.primary_mcu:
        cached[bench.cfg.board] = bench.primary.status()
    boards = {}
    for name in bench.cfg.board_ids:
        cfg = bench.cfg.for_board(name)
        data = cached.get(name, {})
        observed = bench.discovered.get(name, {})
        holder = bench.lease_holders.get(name)
        channels = bench.active_channels.get(name, ())
        metrics = bench.events.metrics(name)
        released = bool(cfg.serial and (name in bench.released or data.get("uart_released", False)))
        uart = interface(bool(cfg.serial), connected=data.get("uart_connected"),
                         detected=observed.get("serial_status") == "matched", released=released,
                         holder=holder if "uart" in channels else None,
                         error=data.get("uart_last_error") or bench.uart_errors.get(name),
                         verified=data.get("uart_verified_at"))
        ssh = interface(bool(cfg.ssh), connected=data.get("ssh_ok") is True,
                        detected=(observed.get("ssh") or {}).get("reachable"),
                        holder=holder if "ssh" in channels else None,
                        error=data.get("ssh_last_error"), verified=data.get("ssh_verified_at"))
        ssh["effective_target"] = (data.get("effective_target")
                                   or (observed.get("ssh") or {}).get("effective_target")
                                   or (effective_target(cfg.ssh) if cfg.ssh and cfg.ssh.host else None))
        swd = interface(bool(cfg.probe and cfg.recipe in MCU_RECIPES), connected=data.get("swd_connected"),
                        detected=observed.get("probe_status") == "matched",
                        holder=holder if "swd" in channels else None, error=data.get("swd_last_error"),
                        verified=data.get("swd_verified_at"))
        jtag = interface(False, unsupported=cfg.recipe == "jtag-generic")
        boards[name] = {
            **data, "swd_verified": swd["health"] == "ok",
            "board_id": name, "recipe": cfg.recipe, "lease_holder": holder,
            "status": "released" if released else "connected" if data.get("uart_connected") else "disconnected",
            "port": data.get("uart_port") or data.get("port"),
            "ssh_status": "connected" if data.get("ssh_ok") else
                          "disconnected" if data.get("ssh_ok") is False else "unknown",
            "effective_target": ssh["effective_target"], "events": metrics,
            "last_error": uart["last_error"] or ssh["last_error"] or swd["last_error"] or data.get("last_error"),
            "interfaces": {"uart": uart, "ssh": ssh, "swd": swd, "jtag": jtag},
        }
    if board_id is not None:
        if board_id not in boards:
            raise ValueError(f"unknown board: {board_id}")
        return boards[board_id]
    legacy = boards[bench.cfg.board] if bench.primary_mcu else {}
    return {**legacy, "boards": boards}
