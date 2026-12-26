"""使用 CoreCoder 配置验证真实模型的工具调用。

CORECODER_LIVE_SMOKE=1 .venv/bin/pytest tests/test_live_smoke.py -q
可用 CORECODER_SMOKE_MODEL 为本次测试指定模型。
"""

import os
from pathlib import Path

import pytest

from corecoder.agent import Agent
from corecoder.config import Config

pytestmark = pytest.mark.skipif(
    not os.environ.get("CORECODER_LIVE_SMOKE"),
    reason="live smoke is opt-in: set CORECODER_LIVE_SMOKE=1 with a configured endpoint",
)

MAGIC = "saffron-kettledrum-42"


def test_agent_reads_a_file_and_answers(tmp_path: Path) -> None:
    fixture = tmp_path / "fixture.txt"
    fixture.write_text(f"The magic phrase is {MAGIC}.\n")

    config = Config.from_env()
    config.model = os.getenv("CORECODER_SMOKE_MODEL", config.model)
    agent = Agent(llm=config.make_llm(), max_rounds=6, max_context_tokens=config.max_context_tokens)

    tools_used: list[str] = []
    reply = agent.chat(
        f"Read the file at {fixture} with the read_file tool, then tell me "
        "the magic phrase it contains. Answer with just the phrase.",
        on_tool=lambda name, _args: tools_used.append(name),
    )

    assert "read_file" in tools_used, f"model never used the read tool: {reply!r}"
    assert any(message["role"] == "tool" and MAGIC in message["content"] for message in agent.messages)
    assert MAGIC in reply, f"magic phrase missing from the reply: {reply!r}"
