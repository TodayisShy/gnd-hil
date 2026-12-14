from typing import Literal

from pydantic import AwareDatetime, Field, model_validator

from gnd.timing import PHASES, Operation, Phase, Recorder, Running, StrictModel


class ToolCall(StrictModel):
    tool_call_id: str
    function_name: str
    arguments: dict


class Step(StrictModel):
    step_id: int = Field(ge=1)
    source: Literal["agent"] = "agent"
    timestamp: AwareDatetime = Field(strict=False)
    message: str
    llm_call_count: Literal[0] = 0
    tool_calls: list[ToolCall] = Field(min_length=1, max_length=1)
    extra: Operation

    @model_validator(mode="after")
    def verify_tool(self):
        if self.timestamp != self.extra.started_at:
            raise ValueError("step timestamp must match observed start")
        if self.tool_calls[0].tool_call_id != self.extra.tool_call_id:
            raise ValueError("step timing must reference its tool call")
        return self


class Agent(StrictModel):
    name: str
    version: str


class FinalMetrics(StrictModel):
    total_steps: int = Field(ge=1)
    extra: dict


class Trajectory(StrictModel):
    schema_version: Literal["ATIF-v1.8"] = "ATIF-v1.8"
    session_id: str
    agent: Agent
    steps: list[Step] = Field(min_length=1)
    final_metrics: FinalMetrics
    extra: dict

    @model_validator(mode="after")
    def check_order(self):
        ids = set()
        previous = self.steps[0].timestamp
        for i, step in enumerate(self.steps, 1):
            if step.step_id != i or step.timestamp < previous or step.extra.tool_call_id in ids:
                raise ValueError("steps must be sequential in observed start order with unique calls")
            previous = step.timestamp
            ids.add(step.extra.tool_call_id)
        if self.final_metrics.total_steps != len(self.steps):
            raise ValueError("incorrect total_steps")
        return self


def make_trajectory(operations: list[Operation], run_id: str, task_id: str,
                    actor: str, report: dict) -> Trajectory:
    unique = {item.tool_call_id: item for item in operations}
    steps = [
        Step(step_id=i, timestamp=item.started_at, message=item.name,
             tool_calls=[ToolCall(tool_call_id=item.tool_call_id,
                                  function_name=item.name, arguments={})], extra=item)
        for i, item in enumerate(sorted(unique.values(), key=lambda s: s.started_at), 1)
    ]
    return Trajectory(
        session_id=run_id, agent=Agent(name=actor, version="0.1.0"),
        steps=steps, final_metrics=FinalMetrics(total_steps=len(steps), extra=report),
        extra={"task_id": task_id},
    )
