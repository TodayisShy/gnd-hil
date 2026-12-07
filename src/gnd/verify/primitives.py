import math
import time
from collections.abc import Callable, Sequence
from dataclasses import asdict, dataclass


def calculate_frequency(rising_ts: Sequence[float]) -> float:
    if len(rising_ts) < 2:
        raise ValueError("at least two rising edges are required")
    if any(not math.isfinite(t) for t in rising_ts) or any(
        b <= a for a, b in zip(rising_ts, rising_ts[1:])
    ):
        raise ValueError("rising edge timestamps must strictly increase")
    return (len(rising_ts) - 1) / (rising_ts[-1] - rising_ts[0])


def sample_window(expected_hz: float) -> float:
    if not math.isfinite(expected_hz) or expected_hz <= 0:
        raise ValueError("expected frequency must be positive and finite")
    return min(4.5, max(2.2, 4.5 / expected_hz))


@dataclass(frozen=True)
class Measurement:
    mode: str
    target_hz: int
    measured_hz: float | None
    rising_ts: list[float]
    sample_rate_hz: float | None
    window_started: float
    window_finished: float
    polls: int
    max_poll_gap_sec: float | None = None

    def result(self) -> dict:
        outcome = asdict(self)
        outcome["error_pct"] = (
            abs(self.measured_hz - self.target_hz) / self.target_hz * 100
            if self.measured_hz is not None else None
        )
        return outcome


def swd_gpio_freq(read: Callable[[], int], mask: int, expected_hz: int) -> Measurement:
    previous = read() & mask
    start = time.perf_counter()
    deadline = start + sample_window(expected_hz)
    rising = []
    polls = 0
    last = start
    max_gap = 0.0
    while last < deadline:
        current = read() & mask
        now = time.perf_counter()
        max_gap = max(max_gap, now - last)
        polls += 1
        if current and not previous:
            rising.append(now)
        previous = current
        last = now
    measured = calculate_frequency(rising) if len(rising) >= 2 else None
    return Measurement("swd_idr", expected_hz, measured, rising, polls / (last - start),
                       start, last, polls, max_gap)


def uart_pulse_clock(pulses: list[float], expected_hz: int, start: float, end: float) -> Measurement:
    unique = sorted(set(pulses))
    measured = calculate_frequency(unique) if len(unique) >= 2 else None
    return Measurement("uart_pulse_pc_clock", expected_hz, measured, unique, None,
                       start, end, len(pulses))
