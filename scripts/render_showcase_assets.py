"""Render the public GND figures from the sanitized benchmark snapshot."""

import json
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont


ASSETS = Path(__file__).resolve().parents[1] / "docs" / "assets"
SCALE = 3
NAVY = "#1B365D"
BLUE = "#2C5282"
GREEN = "#276749"
RED = "#C53030"
INK = "#233652"
MUTED = "#52657D"
LINE = "#CDD9E7"
PAPER = "#F4F7FB"
WHITE = "#FFFFFF"


class Figure:
    def __init__(self, width, height):
        self.image = Image.new("RGB", (width * SCALE, height * SCALE), PAPER)
        self.draw = ImageDraw.Draw(self.image)

    def text(self, x, y, value, size=18, color=INK, *, anchor=None):
        face = ImageFont.load_default(size=size * SCALE)
        self.draw.text((x * SCALE, y * SCALE), value, fill=color, font=face, anchor=anchor)

    def box(self, x, y, width, height, fill=WHITE, outline=LINE):
        bounds = tuple(value * SCALE for value in (x, y, x + width, y + height))
        self.draw.rounded_rectangle(bounds, radius=12 * SCALE, fill=fill, outline=outline, width=SCALE)

    def line(self, points, color=BLUE, width=2):
        self.draw.line([(x * SCALE, y * SCALE) for x, y in points], fill=color, width=width * SCALE)

    def arrow(self, x, start, end, color=BLUE, *, both=False):
        self.line([(x, start), (x, end)], color)
        self.line([(x - 5, end - 6), (x, end), (x + 5, end - 6)], color)
        if both:
            self.line([(x - 5, start + 6), (x, start), (x + 5, start + 6)], color)

    def save(self, name):
        self.image.save(ASSETS / name, dpi=(300, 300), optimize=True)


def architecture():
    fig = Figure(1200, 810)
    fig.text(48, 32, "GND HIL system architecture", 40, NAVY)
    fig.text(49, 88, "Coding agents, resident hardware sessions and independent physical evidence", 20, MUTED)

    fig.box(49, 135, 696, 71, NAVY, NAVY)
    fig.text(69, 151, "Coding agent", 23, WHITE)
    fig.text(249, 156, "Claude Code  /  Codex  /  Cursor", 17, WHITE)
    fig.box(770, 135, 381, 71, BLUE, BLUE)
    fig.text(790, 151, "CLI and fixed UART scripts", 23, WHITE)

    fig.arrow(397, 206, 233, both=True)
    fig.arrow(957, 206, 233, both=True)

    fig.box(49, 233, 1102, 136)
    fig.text(69, 250, "Agent tools and UART routing", 24, NAVY)
    fig.text(70, 294, "FastMCP stdio     inspect_bench   |   build_and_deploy   |   interact_and_watch", 18)
    fig.text(70, 331, "                            diagnose_target   |   verify_gate", 18)
    fig.line([(795, 287), (795, 350)], LINE, 1)
    fig.text(820, 293, "Fixed UART  /  run-script", 18, BLUE)
    fig.text(820, 330, "Adaptive UART  /  single step", 18, BLUE)

    fig.arrow(595, 369, 409, both=True)
    fig.text(618, 379, "Authenticated loopback IPC", 15, MUTED)

    fig.box(49, 409, 1102, 126, "#E9F0FA", LINE)
    fig.text(69, 426, "Resident daemon and transport pool", 24, NAVY)
    fig.text(70, 473, "Per-board FIFO leases   |   UART cursor ring   |   150 ms partial-line flush", 17)
    fig.text(70, 503, "SWD / UART ownership   |   SSH and JTAG recipe interfaces", 17)

    for x in (224, 596, 965):
        fig.arrow(x, 535, 562, both=True)

    fig.box(49, 562, 1102, 127)
    fig.text(69, 578, "Deterministic diagnostics and independent acceptance", 24, NAVY)
    for x, label, detail in (
        (70, "SWD memory mailbox", "Sequence-matched batch ACKs"),
        (431, "Fault context and ELF", "SWD registers and DWARF source location"),
        (808, "Physical verifier", "Clean build, physical readback, SHA-256"),
    ):
        fig.text(x, 625, label, 17, GREEN if x == 808 else BLUE)
        fig.text(x, 653, detail, 15, MUTED)

    fig.arrow(595, 689, 717, GREEN, both=True)
    fig.box(49, 717, 1102, 61, GREEN, GREEN)
    fig.text(69, 733, "STM32H743VGT6 target board", 22, WHITE)
    fig.text(500, 736, "ST-Link SWD and UART  /  GPIO timing and DMA CRC evidence", 17, WHITE)
    fig.save("gnd_architecture.png")


def bars(fig, x, y, label, entries, unit, digits=0):
    fig.text(x, y, label, 17, NAVY)
    maximum = max(value for _, value, _ in entries) or 1
    length = 260
    for index, (name, value, color) in enumerate(entries):
        top = y + 32 + index * 27
        fig.text(x, top, name, 15, MUTED)
        start = x + 135
        fig.line([(start, top + 8), (start + length, top + 8)], "#E5EDF6", 8)
        if value:
            fig.line([(start, top + 8), (start + length * value / maximum, top + 8)], color, 8)
        fig.text(x + 490, top, f"{value:,.{digits}f}{unit}", 16, color, anchor="ra")


def benchmark(data):
    fig = Figure(1200, 650)
    fig.text(47, 32, "STM32H743 hardware benchmarks", 39, NAVY)
    fig.text(48, 87, "Real model A/B and measured transport timings", 21, MUTED)
    fig.box(47, 135, 545, 454)
    fig.box(608, 135, 545, 454)
    fig.text(69, 153, "DMA repair A/B", 26, NAVY)
    fig.text(69, 193, "One run per arm  /  independent physical verdict", 15, MUTED)
    arm_a, arm_b = data["ab"]["raw_cli"], data["ab"]["gnd_mcp"]
    for index, (key, label, unit, divisor, digits) in enumerate((
        ("reward", "Reward", "", 1, 0),
        ("tool_calls", "Tool calls", "", 1, 0),
        ("response_bytes", "Captured tool responses", " KB", 1000, 1),
    )):
        bars(fig, 70, 235 + index * 104, label, (
            ("Raw CLI", arm_a[key] / divisor, RED),
            ("GND MCP", arm_b[key] / divisor, GREEN),
        ), unit, digits)
    fig.text(70, 555, "Raw CLI timed out. The verifier scored its saved snapshot.", 14, MUTED)

    fig.text(631, 153, "Transport measurements", 26, NAVY)
    uart = data["uart_script"]
    fig.text(631, 194, f"{uart['confirmed']}/{uart['commands']} UART ACKs in {uart['duration_ms'] / 1000:.2f} s", 21, GREEN)
    fig.text(631, 226, f"{uart['disconnects']} disconnects in the back-to-back script", 15, MUTED)
    mailbox = data["six_commands_ms"]
    gap = data["pc13_inter_point_gap_s"]
    bars(fig, 631, 271, "Six frequency commands", (
        ("Individual UART", mailbox["individual_uart"], BLUE),
        ("SWD batch", mailbox["swd_mailbox_batch"], GREEN),
    ), " ms", 3)
    speedup = 100 * (1 - mailbox["swd_mailbox_batch"] / mailbox["individual_uart"])
    fig.text(631, 364, f"{speedup:.1f}% lower elapsed time in the mailbox batch", 15, GREEN)
    bars(fig, 631, 415, "PC13 total inter-point gap", (
        ("Prototype", gap["prototype"], BLUE),
        ("Resident session", gap["resident_session"], GREEN),
    ), " s", 3)
    fig.text(631, 555, "Five gaps across the six frequencies.", 14, MUTED)
    fig.text(48, 613, "Tool-response size uses decimal KB. Each bar pair has its own scale.", 15, MUTED)
    fig.save("ab_benchmark.png")


def main():
    data = json.loads((ASSETS / "benchmark_data.json").read_text(encoding="utf-8"))
    architecture()
    benchmark(data)


if __name__ == "__main__":
    main()
