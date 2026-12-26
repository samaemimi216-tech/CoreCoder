import re
from typing import ClassVar

from .base import Tool

_CORE = {"read_file", "write_file", "edit_file", "glob", "grep", "bash", "code_search", "rollback", "verify_tests", "todo_write"}


class DiscoverTools(Tool):
    name = "discover_tools"
    description = "Find additional tools by name or capability. Matching schemas are available in the next model round."
    parameters: ClassVar[dict] = {
        "type": "object", "properties": {"query": {"type": "string"}}, "required": ["query"],
    }
    workspace_mutation = False

    def __init__(self, tools, active=()):
        self.core = [tool for tool in tools if tool.name in _CORE]
        self.hidden = {tool.name: tool for tool in tools if tool.name not in _CORE}
        self.active = [name for name in active if name in self.hidden]

    def visible(self):
        return [*self.core, self, *(self.hidden[name] for name in self.active)]

    def execute(self, query: str) -> str:
        if not isinstance(query, str) or not (words := set(re.findall(r"[^\W_]+", query.casefold()))):
            return "Error: provide a tool name or capability to search for."
        matches = []
        for name, tool in self.hidden.items():
            title = set(re.findall(r"[^\W_]+", name.casefold()))
            description = set(re.findall(r"[^\W_]+", tool.description.casefold()))
            score = 3 * len(words & title) + len(words & description)
            if query.strip().casefold() == name.casefold():
                score += 100
            if score:
                matches.append((-score, name))
        self.active = [name for _, name in sorted(matches)[:4]]
        return "\n".join(f"{name}: {self.hidden[name].description}" for name in self.active) or "No matching tool."
