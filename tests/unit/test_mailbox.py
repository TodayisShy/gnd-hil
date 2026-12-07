import pytest


class Probe:
    def __init__(self):
        self.writes = []
        self.memory = {0x24000000: 0x474E4431, 0x24000004: 0,
                       0x24000014: 0, 0x24000018: 0}

    def read32(self, address):
        return self.memory[address]

    def write32(self, address, value):
        self.writes.append((address, value))
        self.memory[address] = value
        if address == 0x24000004:
            self.memory[0x24000014] = value

    def flush(self):
        self.writes.append("flush")


def test_mailbox_publishes_sequence_last_and_requires_ack():
    from gnd.probe.mailbox import swd_mailbox_write

    probe = Probe()
    result = swd_mailbox_write(probe, 20, timeout_s=0.02)
    assert result["ok"] and result["seq"] == result["ack_seq"] == 1
    assert probe.writes == [(0x24000008, 1), (0x2400000C, 20), (0x24000010, 0),
                            "flush", (0x24000004, 1), "flush"]


def test_mailbox_denies_unacknowledged_or_invalid_writes():
    from gnd.probe.mailbox import swd_mailbox_write

    probe = Probe()
    probe.memory[0x24000004] = 1
    with pytest.raises(RuntimeError, match="pending"):
        swd_mailbox_write(probe, 2)
    with pytest.raises(ValueError):
        swd_mailbox_write(probe, 21)
    assert not probe.writes


def test_batches_validate_all_steps_before_execution():
    from gnd.daemon.interaction import parse_steps

    good = {"channel": "swd_mailbox", "hz": 1}
    with pytest.raises(ValueError):
        parse_steps({"steps": [good, {"channel": "swd_mailbox", "hz": True}]})
    steps, batch = parse_steps({"steps": [good, {"channel": "swd_mailbox", "hz": 20}]})
    assert batch and [step.hz for step in steps] == [1, 20]


def test_noisy_batch_keeps_acknowledgements_under_response_limit(tmp_path):
    import json
    from gnd.hygiene import clean_payload

    output = clean_payload({"ok": True, "steps": [
        {"matched": True, "text": "large " * 2000},
        {"ok": True, "hz": 5, "seq": 2, "ack_seq": 2},
    ]}, tmp_path)
    assert output["ok"] and output["steps"][0]["matched"]
    assert output["steps"][1]["ack_seq"] == 2
    assert len(json.dumps(output).encode()) <= 8192
