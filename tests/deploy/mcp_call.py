"""演练用：调一次远程 MCP 工具，打印结构化结果；工具报错时退出码 1。`mcp_call.py <工具> <JSON 参数>`"""

import json
import os
import sys
import urllib.request

call = {"name": sys.argv[1], "arguments": json.loads(sys.argv[2])}
request = urllib.request.Request(
    "http://127.0.0.1:8766/mcp",
    data=json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": call}).encode(),
    headers={
        "Authorization": f"Bearer {os.environ['TOKEN']}",
        "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream",
    },
)
with urllib.request.urlopen(request, timeout=60) as response:
    frame = next(line for line in response.read().decode().splitlines() if line.startswith("data:"))
result = json.loads(frame[5:])["result"]
print(json.dumps(result.get("structuredContent") or result["content"], ensure_ascii=False))
sys.exit(1 if result["isError"] else 0)
