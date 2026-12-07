import asyncio
import time
from collections.abc import Awaitable, Callable, Mapping
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from gnd.uart.watch import compile_wait_pattern


class ScriptStep(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    send: str = Field(pattern=r"^[ -~]{1,256}$")
    expect_regex: str | None = Field(default=None, max_length=160)
    timeout_s: float = Field(default=1.0, gt=0, le=30)
    delay_ms: int = Field(default=0, ge=0, le=60000)
    on_fail: Literal["abort", "continue"] = "abort"

    @model_validator(mode="after")
    def validate_pattern(self):
        if self.expect_regex is not None:
            compile_wait_pattern(self.expect_regex)
        return self


class UartScript(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    steps: list[ScriptStep] = Field(min_length=1, max_length=128)

    @model_validator(mode="after")
    def validate_budget(self):
        if self.budget > 100:
            raise ValueError("script timeout budget exceeds 100 seconds")
        return self

    @property
    def budget(self):
        return sum(step.timeout_s + step.delay_ms / 1000 for step in self.steps)


def load_script(value: Mapping[str, object] | UartScript) -> UartScript:
    if isinstance(value, UartScript):
        return value
    return UartScript.model_validate(value)


async def run_script_steps(script: UartScript, execute: Callable[[ScriptStep], Awaitable[dict]]) -> dict:
    start = time.perf_counter()
    results = []
    for index, step in enumerate(script.steps, start=1):
        try:
            result = await execute(step)
        except (OSError, RuntimeError, ValueError, TimeoutError) as exc:
            result = {"ok": False, "error": str(exc) or type(exc).__name__}
        results.append({"index": index, **result})
        if result.get("ok") is False and step.on_fail == "abort":
            break
        if step.delay_ms:
            await asyncio.sleep(step.delay_ms / 1000)
    return {"ok": len(results) == len(script.steps) and all(row.get("ok", True) for row in results),
            "steps": results, "elapsed_ms": round((time.perf_counter() - start) * 1000, 3)}
