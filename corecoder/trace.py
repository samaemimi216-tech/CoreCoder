import json
from datetime import datetime, timezone
from threading import Lock
from time import perf_counter
from uuid import uuid4


class Trace:
    def __init__(self, path, **labels):
        self.path = path
        self.labels = labels
        self._lock = Lock()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.touch(exist_ok=True)

    def emit(self, **event):
        line = json.dumps({"timestamp": datetime.now(timezone.utc).isoformat(), **self.labels, **event}, ensure_ascii=False)
        with self._lock, self.path.open("a", encoding="utf-8") as log:
            log.write(line + "\n")


class TraceTurn:
    def __init__(self, trace, llm, parent_turn=None):
        self.trace = trace
        self.llm = llm
        self.id = uuid4().hex
        self.parent_turn = parent_turn

    def emit(self, **event):
        self.trace.emit(turn_id=self.id, parent_turn_id=self.parent_turn, **event)

    def chat(self, *, kind="compact", round_number=None, on_token=None, on_reasoning=None, **kwargs):
        start = perf_counter()
        first_text = None
        first_reasoning = None
        response = None

        def text(delta):
            nonlocal first_text
            if first_text is None and delta:
                first_text = perf_counter() - start
            if on_token is not None:
                on_token(delta)

        def reasoning(delta):
            nonlocal first_reasoning
            if first_reasoning is None and delta:
                first_reasoning = perf_counter() - start
            if on_reasoning is not None:
                on_reasoning(delta)

        try:
            response = self.llm.chat(**kwargs, on_token=text, on_reasoning=reasoning)
            return response
        finally:
            usage = response is not None and response.usage_reported
            self.emit(
                event="inference", kind=kind, round=round_number, model=self.llm.model,
                latency_ms=round((perf_counter() - start) * 1000, 3),
                ttft_ms=None if first_text is None else round(first_text * 1000, 3),
                first_reasoning_ms=None if first_reasoning is None else round(first_reasoning * 1000, 3),
                prompt_tokens=response.prompt_tokens if usage else None,
                completion_tokens=response.completion_tokens if usage else None,
                usage_complete=bool(usage and response.usage_complete),
                status="error" if response is None else "ok",
                tools=[] if response is None else [{"id": t.id, "name": t.name} for t in response.tool_calls],
            )
