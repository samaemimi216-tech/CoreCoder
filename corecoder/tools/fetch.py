"""URL 抓取工具。

从需求出发进行工具的构建
1.你想要用 agent 进行网上的信息阅读，这里就涉及到请求网址 url -> 这里涉及到网址的检查，以及链接模块的 import
2.定义工具的固定模板
{
    "name": "工具名",
    "description": "干什么用",
    "parameters": {
        "type": "object",
        "properties": {
            "参数名": {"type": "string", "description": "参数含义"},
        },
        "required": ["参数名"],
    },
}
"""

import urllib.request
from typing import ClassVar

from .base import Tool


class FetchUrlTool(Tool):
    read_only = True
    workspace_mutation = False
    name = "fetch_url"  # 这个的目的就是链接网站即可
    description = (
        "Fetches the content of a given URL. Usage: fetch_url <url>. "
        "Returns the content of the URL as a string."
    )
    parameters: ClassVar[dict] = {
        "type": "object",
        "properties": {
            "url": {
                "type": "string",
                "description": "The http:// or https:// URL to fetch.",
            },
            # 这个是做一个小 tip，防止请求时间过长
            "timeout": {
                "type": "integer",
                "description": "The timeout in seconds for the request. Default is 10 seconds.",
            },
        },
        "required": ["url"],
    }

    def execute(self, url: str, timeout: int = 10) -> str:
        # 对于任何数据首先都要进行检验，后面排错更加容易
        if not url.startswith(("http://", "https://")):
            # startswith() 可以接收一个元组，判断字符串是不是以其中任意一个前缀开头
            return "Error: only http and https URLs are supported"
        try:  # 这边使用了 try-except 来捕获异常
            # 这里用 python 爬虫的思想，构造 http 请求访问网站
            req = urllib.request.Request(url, headers={"User-Agent": "CoreCoder"})
            with urllib.request.urlopen(req, timeout=timeout) as resp:  # 发送请求
                raw = resp.read(1_000_000)  # 顶多读 1MB，别让一个巨页撑爆内存
                text = raw.decode("utf-8", errors="replace")  # 字节流 decode 成 utf-8 字符串，错的就 replace
        except (OSError, ValueError) as e:
            return f"Error fetching {url}: {e}"
        # 太长就留头尾，跟 bash 输出截断一个套路
        if len(text) > 8000:
            text = text[:6000] + f"\n... (truncated, {len(text)} chars) ...\n" + text[-1000:]
        return text

    """
    ① Request(url)
    创建请求对象
       ↓
    ② urlopen(req)
    向网站发送请求
       ↓
    ③ 网站服务器返回数据
       ↓
    ④ resp.read()
    读取网页数据
       ↓
    ⑤ decode()
    把字节转换为字符串
    """

    """
    是怎么想到的呢？
    1. 我需要做什么 -> 我想要用 agent 读取网页内容
    2. 我需要什么工具 -> 首先我需要请求网页内容，需要构造一个取网页的工具
       那我就要构造一个工具，那么工具构造需要什么参数呢，套用工具参数模板
    3. 读取网站，但是网站一定规范么（try...except）？如果它的格式都不规范，那我能不能第一步就先对这些东西进行检查呢？
       -> 所以我就要对网址进行检查，检查网址的格式是否正确
    4. 如果我读取网站，等待时间很长怎么办？-> 所以我就要设置一个超时时间，防止请求时间过长
    5. 但是我读取网站，内容很多又怎么办？-> 所以我就要设置一个读取的最大长度，防止读取过长
    6. 现在数据读到了，但是它是字节流，agent 怎么处理呢？-> 所以我就要把字节流转换为字符串 decode，还有错就错的 replace
    7. 但是我读取网站错了怎么办？那就直接返回读取网站错了
    
    这个最后给到的是概要，但是这里的代码给的是抓取的，原因是llm大模型进行提取的，核心流程如下
    你: "抓一下 xxx 看看这项目干嘛的"
        │
        ▼
    LLM 第 1 轮: 决定调用 fetch_url(url=...)
            │
            ▼
    FetchUrlTool.execute()  →  返回原始文本（头6000+...+尾1000）   ← 工具层，你写的代码，没做总结
            │
            ▼
    这段文本被塞进 messages，作为一条 role="tool" 的消息
            │
            ▼
    LLM 第 2 轮: 读到这 7000 字 → 生成一句"这项目是……"      ← 总结发生在这里
            │
            ▼
    你看到的最终输出
    """
