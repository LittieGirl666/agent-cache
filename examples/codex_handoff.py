"""Run one handoff in two ephemeral local Codex sessions using the user's normal login."""
import asyncio
import json
import os
import tempfile
import tomllib
from pathlib import Path
from uuid import uuid4


async def handoff(root):
    workspace = root
    example = Path(__file__).resolve().parent / "codex" / ".codex"
    hooks = json.loads((example / "hooks.json").read_text())["hooks"]
    mcp = tomllib.loads((example / "config.toml").read_text())["mcp_servers"]
    # Pass the example as session flags; no project trust or user config is modified.
    def toml(v):
        if isinstance(v, dict):
            return "{" + ", ".join(f"{json.dumps(k)}={toml(x)}" for k,x in v.items()) + "}"
        if isinstance(v, list):
            return "[" + ", ".join(map(toml, v)) + "]"
        return json.dumps(v, ensure_ascii=False)
    cache = root / "cache"
    proc = await asyncio.create_subprocess_exec(
        "codex", "app-server", "--stdio",
        "-c", f"hooks={toml(hooks)}",
        "-c", f"mcp_servers.shared_cache={toml(mcp['shared_cache'])}",
        "-c", f'log_dir={json.dumps(str(root / "logs"))}',
        cwd=workspace, env={**os.environ, "AGENT_CACHE_HOME": str(cache),
                            "CODEX_SQLITE_HOME": str(root / "db")},
        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, limit=4*1024*1024,
    )
    seq = 0

    def send(msg):
        proc.stdin.write((json.dumps(msg) + "\n").encode())

    async def receive():
        line = await proc.stdout.readline()
        if not line:
            raise RuntimeError("Codex app-server 已退出")
        return json.loads(line)

    async def rpc(method, params):
        nonlocal seq
        seq += 1
        send({"id": seq, "method": method, "params": params})
        while True:
            msg = await receive()
            if msg.get("id") == seq and "method" not in msg:
                if "error" in msg:
                    raise RuntimeError(f"{method}: {msg['error']}")
                return msg["result"]

    async def turn(thread, prompt):
        await rpc("turn/start", {"threadId": thread, "input": [{"type": "text", "text": prompt}]})
        last = None
        while True:
            msg = await receive()
            p = msg.get("params", {})
            if p.get("threadId") != thread:
                continue
            if msg.get("method") == "item/completed":
                item = p["item"]
                if item["type"] == "agentMessage":
                    last = item["text"]
                elif item["type"] in ("commandExecution", "mcpToolCall", "dynamicToolCall"):
                    raise RuntimeError("本轮应只使用 prompt 中的信息，但模型调用了工具")
            if msg.get("method") == "turn/completed":
                if p["turn"]["status"] != "completed" or last is None:
                    raise RuntimeError(f"Codex 回合没有完成：{p['turn'].get('error')}")
                return last

    try:
        await rpc("initialize", {"clientInfo": {"name": "cache-handoff", "version": "1"}})
        send({"method": "initialized"})
        cfg = {}
        groups = (await rpc("hooks/list", {"cwds": [str(workspace)]}))["data"]
        for h in groups[0]["hooks"]:
            if h["source"] == "sessionFlags" and h.get("command") == "agent-cache hook codex":
                cfg[h["key"]] = {"trusted_hash": h["currentHash"]}
        if not cfg:
            raise RuntimeError("Codex 未加载本次会话的缓存 hooks")

        async def session():
            r = await rpc("thread/start", {"cwd": str(workspace), "ephemeral": True,
                "approvalPolicy": "never", "config": {"hooks.state": cfg}})
            return r["thread"]["id"]

        a, b = await session(), await session()
        slot = cache / "latest"
        def echo(body):
            return "不要调用工具，只原样回复以下正文，不加引号或说明：\n" + body

        suffix = uuid4().hex[:8]
        first = await turn(a, echo("初稿-" + suffix + "\n\n```python\n    n = 1\n```"))
        if slot.exists():
            raise RuntimeError("没有发布指令时，共享槽位已被写入")
        second = await turn(a, "post-cache。" + echo("修订-" + suffix + "\n\n```python\n    n = 2\n```"))
        if first == second:
            raise RuntimeError("两次回复相同，无法区分覆盖结果")
        for label, expected in [("初稿", first), ("修订", second)]:
            if label == "修订":
                await turn(a, "post-cache。只回答：结束。不要调用工具。")
            if slot.read_bytes() != expected.encode():
                raise RuntimeError(f"{label}：槽位与上一轮回复不一致")
            reply = await turn(b, "pull-cache。仅原样回复本轮注入的交接资料正文，包括换行、缩进和代码块。不要调用工具。")
            if reply != expected:
                raise RuntimeError(f"{label}：接收会话没有原样返回本轮交接正文")
            print(f"{label}：源回复、共享槽位、接收会话三者一致。", flush=True)
    finally:
        proc.stdin.close()
        try:
            await asyncio.wait_for(proc.wait(), 6)
        except TimeoutError:
            proc.terminate()
            await proc.wait()


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(prefix="agent-cache-handoff-") as tmp:
        asyncio.run(asyncio.wait_for(handoff(Path(tmp)), 240))
