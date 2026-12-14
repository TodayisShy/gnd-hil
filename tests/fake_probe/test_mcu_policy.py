import asyncio
import struct
from types import SimpleNamespace
from unittest.mock import Mock, call

import pytest
from pyocd.core.helpers import ConnectHelper
from pyocd.core.target import Target

from gnd.config import load_config
from gnd.daemon.server import primitive
from gnd.daemon.session import BoardSession
from gnd.init import initialize_bench
from gnd.probe.pyocd_backend import PyOcdBackend
from gnd.uart.client import ByteRing


@pytest.fixture
def cfg(tmp_path):
    root = initialize_bench("generic-elf-uart", tmp_path / "bench", "board-01")
    cfg = load_config(root / "config.yaml")
    return cfg.model_copy(update={"probe": cfg.probe.model_copy(update={"target": "stm32h743"})})


@pytest.mark.parametrize("pattern", [None, "READY!"])
def test_external_hard_float(cfg, tmp_path, pattern):
    elf = tmp_path / "custom image.elf"
    header = struct.pack("<16sHHIIIIIHHHHHH", b"\x7fELF\x01\x01\x01", 2, 40, 1, 0,
                         52, 0, 0x5000400, 52, 32, 1, 0, 0, 0)
    elf.write_bytes(header + struct.pack("<8I", 1, 84, 0, 0x08000000, 4, 4, 5, 4) + b"data")
    uart = SimpleNamespace(connection=True, disconnections=0, ring=ByteRing())
    probe = Mock()
    def flash(path, **kwargs):
        assert path == elf and uart.connection
        uart.ring.append(b"\xffREADY!", 1)
        return "fake"

    async def wait(cursor, regex, protocol, *_):
        assert pattern
        return regex.search(protocol.text(uart.ring.since(cursor))).group().decode()

    uart.wait = wait
    probe.flash.side_effect = flash
    board = BoardSession(cfg.model_copy(update={"boot_regex": pattern, "clock_hz": 123}), probe, uart)
    assert board.board.clock_hz == 123
    uart.set_operation = Mock()
    events = Mock()
    result = asyncio.run(primitive(events, board, "flash", {"elf": str(elf), "operation_id": "fake"}))
    assert result["verified"] and result["operation_id"] == "fake"
    assert [item.kwargs["event_type"] for item in events.emit.call_args_list] == [
        "command_started", "command_completed"]
    assert all(item.kwargs["operation_id"] == "fake" for item in events.emit.call_args_list)
    assert result["boot"] == pattern
    assert board.protocol.text(uart.ring.since(0)) == b"\xffREADY!"


def test_sector_retry_and_reset(cfg, monkeypatch, tmp_path):
    cfg = cfg.model_copy(update={"probe": cfg.probe.model_copy(update={"chip_erase": "chip"})})
    backend = PyOcdBackend(cfg, Mock())
    target = Mock()
    backend.session = SimpleNamespace(board=SimpleNamespace(target=target))
    target.get_state.return_value = Target.State.HALTED
    factory = Mock()
    monkeypatch.setattr("pyocd.flash.file_programmer.FileProgrammer", factory)
    factory.return_value.program.side_effect = [RuntimeError("erase timeout"), None]
    backend.flash(tmp_path / "firmware.elf", verify=False)
    assert [c.kwargs["chip_erase"] for c in factory.call_args_list] == ["sector", "sector"]
    sequence = [call.reset_and_halt(Target.ResetType.SYSRESETREQ), call.get_state(),
                call.write32(0x52002014, 0x0FEF0000), call.write_core_register("primask", 1)]
    target.assert_has_calls(sequence)
    assert target.reset_and_halt.call_count == 2
    target.reset.assert_called_with(Target.ResetType.SYSRESETREQ)
    with pytest.raises(ValueError):
        backend.reset("nrst")
    target.get_state.return_value = Target.State.RUNNING
    with pytest.raises(RuntimeError, match="HALTED"):
        backend.flash(tmp_path / "bad.elf")
    assert factory.call_count == 2


def test_ap_attach_preserves_trace(cfg, monkeypatch):
    session = Mock()
    session.probe.unique_id = cfg.probe.uid
    ap = session.probe.get_memory_interface_for_ap.return_value
    ap.read_memory_block8.return_value = [1, 2]
    registers = {0xE000EDFC: 0x01000001, 0xE000ED0C: 0x300}
    ap.read32.side_effect = registers.__getitem__
    ap.write32.side_effect = registers.__setitem__
    def close():
        if session.open.call_args.kwargs.get("init_board", True):
            registers[0xE000EDFC] = 0
    session.close.side_effect = close
    monkeypatch.setattr(ConnectHelper, "get_all_connected_probes", lambda **kw: [session.probe])
    create = Mock(return_value=session)
    monkeypatch.setattr(ConnectHelper, "session_with_chosen_probe", create)
    backend = PyOcdBackend(cfg, Mock())
    backend.open("under-reset")
    assert create.call_args.kwargs["options"]["connect_mode"] == "attach"
    assert backend.read_memory_block8(0, 2) == [1, 2]
    backend.sysresetreq()
    backend.close()
    assert registers == {0xE000EDFC: 0x01000001, 0xE000ED0C: 0x05FA0304}


def test_real_ipc_uart_handoff_and_peek(cfg):
    import socket
    from gnd.daemon.ipc import request
    from gnd.daemon.server import serve
    from gnd.uart.client import Mirror

    class FakeUART:
        connection = None
        disconnections = 0
        mirror = Mirror()
        ring = ByteRing()
        operation = None

        def set_operation(self, value):
            self.operation = value

        async def start(self):
            self.connection = True

        async def close(self):
            self.connection = None

    with socket.socket() as ipc, socket.socket() as mirror, socket.socket() as events:
        ports = {}
        for key, sock in zip(("http_port", "mirror_port", "event_port"), (ipc, mirror, events)):
            sock.bind(("127.0.0.1", 0))
            ports[key] = sock.getsockname()[1]
        cfg = cfg.model_copy(update={"runtime": cfg.runtime.model_copy(update=ports)})

    async def scenario():
        uart = FakeUART()
        probe = Mock(open_count=1)
        probe.read_memory_block8.return_value = [255, 0]
        probe.reset.return_value = "sysresetreq"
        board = BoardSession(cfg, probe, uart)
        ready = asyncio.Event()
        daemon = asyncio.create_task(serve(cfg, board=board, ready=lambda _: ready.set()))

        async def send(route, **options):
            reply = await asyncio.to_thread(request, cfg, route, board_id=cfg.board, **options)
            return reply["data"]

        try:
            await asyncio.wait_for(ready.wait(), 5)
            assert not (await send("release_uart"))["uart_connected"]
            assert (await send("peek", addr=0, length=2))["hex"] == "ff00"
            assert (await send("reset", mode="auto"))["mode"] == "sysresetreq"
            assert uart.connection is None
            assert (await send("acquire_uart"))["uart_connected"]
            await send("stop")
            await asyncio.wait_for(daemon, 5)
        finally:
            daemon.cancel()
            await asyncio.gather(daemon, return_exceptions=True)

    asyncio.run(scenario())


def test_policy_plugin_and_missing_registration(cfg, monkeypatch):
    from gnd.recipes.policy import policy_for

    plugin = Mock()
    plugin.load.return_value.return_value = "installed policy"
    monkeypatch.setattr("gnd.recipes.policy.entry_points",
                        lambda group, name: [plugin] if (group, name) == ("gnd.policies", "custom") else [])
    assert policy_for(cfg.model_copy(update={"policy": "custom"})) == "installed policy"
    with pytest.raises(ValueError, match="exactly one"):
        policy_for(cfg.model_copy(update={"policy": "missing"}))


def test_explicit_wiring_and_erase_permissions(cfg, monkeypatch):
    facts = SimpleNamespace(safety=SimpleNamespace(mass_erase_allowed=True),
                            nrst_wired=True, mcu="example")
    monkeypatch.setattr("gnd.probe.pyocd_backend.load_facts", lambda _: facts)
    cfg = cfg.model_copy(update={"probe": cfg.probe.model_copy(update={"chip_erase": "auto"})})
    backend = PyOcdBackend(cfg, Mock())
    backend.session = Mock()
    assert backend.reset() == "nrst"
    backend.session.probe.reset.assert_called_once()
    assert backend._erase(False) == "auto"
    assert backend._erase(True) == "sector"
    facts.nrst_wired = False
    assert not PyOcdBackend(cfg.model_copy(update={"nrst_wired": True}), Mock()).nrst


def test_verified_flash_resets_before_readback_and_resumes_only_on_match(cfg, monkeypatch, tmp_path):
    backend = PyOcdBackend(cfg, Mock())
    target = Mock()
    target.get_state.return_value = Target.State.HALTED
    backend.session = SimpleNamespace(board=SimpleNamespace(target=target))
    monkeypatch.setattr("pyocd.flash.file_programmer.FileProgrammer", target.programmer)
    monkeypatch.setattr(backend, "_verify_flash", target.readback)
    elf = tmp_path / "image.elf"
    backend.flash(elf)
    target.assert_has_calls([call.programmer().program(str(elf)),
                             call.reset_and_halt(Target.ResetType.SYSRESETREQ), call.get_state(),
                             call.readback(elf), call.resume()])
    target.reset_mock()
    target.readback.side_effect = RuntimeError("read-back differs")
    with pytest.raises(RuntimeError, match="read-back"):
        backend.flash(elf)
    target.resume.assert_not_called()


def test_generic_crc_gate_reads_live_memory_without_reflashing(cfg):
    import zlib
    from gnd.board.facts import MemoryRange

    probe = Mock(open_count=0)
    probe.read_memory_block8.return_value = b"data"
    board = BoardSession(cfg, probe, object())
    board.board.memory["ram"] = MemoryRange(base=0x20000000, size=4)
    spec = dict(kind="memory-crc32", address=0x20000000, length=4, expected_crc32=zlib.crc32(b"data"))

    async def scenario():
        verify = board.policy.verify_gate
        assert (await verify(None, cfg, board, spec))["passed"]
        with pytest.raises(ValueError, match="in-range"):
            await verify(None, cfg, board, {**spec, "length": 5})
        with pytest.raises(ValueError, match="policy"):
            await verify(None, cfg, board, {"kind": "unknown"})

    asyncio.run(scenario())
    probe.read_memory_block8.assert_called_once_with(0x20000000, 4)
    probe.flash.assert_not_called()
