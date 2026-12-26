"""Tool registry."""

from .agent import AgentTool
from .bash import BashTool
from .edit import EditFileTool
from .fetch import FetchUrlTool
from .glob_tool import GlobTool
from .grep import GrepTool
from .now import NowTool
from .read import ReadFileTool
from .todo import TodoWriteTool
from .write import WriteFileTool

ALL_TOOLS = [
    BashTool(),
    ReadFileTool(),
    WriteFileTool(),
    EditFileTool(),
    GlobTool(),
    GrepTool(),
    TodoWriteTool(),
    AgentTool(),
    FetchUrlTool(),
    NowTool(),
]


def build_tools(root, *, search=False, sandbox=None, rollback=True):
    tools = [type(tool)() for tool in ALL_TOOLS]
    if sandbox is not None:
        from ..sandbox import RollbackTool, SandboxTool

        files = {"bash", "read_file", "write_file", "edit_file", "glob", "grep"}
        tools = [
            SandboxTool(sandbox, tool) if tool.name in files else tool
            for tool in tools if tool.name != "fetch_url"
        ]
        if rollback:
            tools.append(RollbackTool(sandbox))
    if search:
        from .code_search import CodeSearchTool

        tools.append(CodeSearchTool(root, files=sandbox.files if sandbox else None))
    return tools
