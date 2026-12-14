"""A tiny synthetic MCP peer; invoked only by the offline stdio smoke test."""

import json
import sys

if __name__ == "__main__":
    for line in sys.stdin:
        message = json.loads(line)
        if "id" not in message:
            continue
        match message["method"]:
            case "initialize":
                result = {
                    "protocolVersion": message["params"]["protocolVersion"],
                    "serverInfo": {"name": "offline-fixture", "version": "1"},
                    "capabilities": {"tools": {}},
                }
            case "tools/list":
                result = {
                    "tools": [
                        {
                            "name": "lookup",
                            "inputSchema": {"type": "object"},
                            "annotations": {"readOnlyHint": True},
                        }
                    ]
                }
            case "tools/call" if message["params"]["name"] == "lookup":
                result = {"content": [{"type": "text", "text": "offline stdio fixture"}]}
            case _:
                print(
                    json.dumps(
                        {
                            "jsonrpc": "2.0",
                            "id": message["id"],
                            "error": {"code": -32601, "message": "Method not found"},
                        }
                    ),
                    flush=True,
                )
                continue
        print(json.dumps({"jsonrpc": "2.0", "id": message["id"], "result": result}), flush=True)
