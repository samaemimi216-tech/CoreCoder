import time
from typing import ClassVar

from .base import Tool

#从base.py中导入Tool类,因为base里面限定了tool的标准格式，后续可以用tool.工具名进行容易调用

class NowTool(Tool):
    read_only = True
    workspace_mutation = False
    name = "now"
    description = "Get the current local date and time. Use this when the user asks about the current time or you need a timestamp."
    parameters: ClassVar[dict] = {
        "type": "object",
        "properties": {},
        "required": [],
    }

    def execute(self) -> str:
        return time.strftime("%Y-%m-%d %H:%M:%S")
