import re
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from gnd.uart.watch import compile_wait_pattern


class InteractionStep(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    channel: Literal["uart", "ssh", "swd_mailbox"]
    command: str | None = None
    hz: int | None = Field(default=None, ge=1, le=20)
    wait_pattern: str | None = None
    timeout_s: float | None = Field(default=None, gt=0, le=3600)

    @model_validator(mode="after")
    def validate_channel(self):
        if self.channel == "swd_mailbox":
            if self.hz is None or self.command is not None or self.wait_pattern is not None:
                raise ValueError("swd_mailbox takes a frequency and waits for a matching ACK")
            if self.timeout_s is not None and self.timeout_s > 1:
                raise ValueError("mailbox timeout must be at most 1 second")
        elif self.hz is not None or not re.fullmatch(r"[ -~]{1,256}", self.command or ""):
            raise ValueError("UART and SSH require one printable command line")
        if self.wait_pattern is not None:
            if self.channel != "uart":
                raise ValueError("wait_pattern applies to UART")
            compile_wait_pattern(self.wait_pattern)
        return self

    @property
    def timeout(self) -> float:
        if self.timeout_s is not None:
            return self.timeout_s
        return 0.1 if self.channel == "swd_mailbox" else 1.0


def parse_steps(data, maximum=600):
    if data.get("steps") is None:
        steps = [InteractionStep.model_validate(
            {k: v for k, v in data.items() if k not in {"board_id", "steps", "operation_id"}}
        )]
        if steps[0].timeout > maximum:
            raise ValueError("step exceeds configured timeout")
        return steps, False
    if any(data.get(key) is not None for key in ("channel", "command", "hz", "wait_pattern", "timeout_s")):
        raise ValueError("use steps or a single command")
    items = data["steps"]
    if not isinstance(items, list) or not 1 <= len(items) <= 16:
        raise ValueError("steps must contain 1..16 commands")
    steps = [InteractionStep.model_validate(item) for item in items]
    if sum(step.timeout for step in steps) > maximum:
        raise ValueError(f"batch timeout budget exceeds {maximum:g} seconds")
    return steps, True
