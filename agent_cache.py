"""One shared UTF-8 slot. Only a human prompt triggers publication."""
import argparse
import asyncio
import json
import os
import re
import sys
import tempfile
from pathlib import Path
from urllib.parse import quote

HOME = Path(os.environ.get("AGENT_CACHE_HOME", Path.home() / ".local/state/agent-cache"))
COMMAND = re.compile(r"(?<![\w-])(post|pull)-cache(?![\w-])", re.ASCII)


def read(path):
    try:
        return path.read_bytes().decode("utf-8")
    except FileNotFoundError:
        return None


def replace(path, text):
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd, name = tempfile.mkstemp(dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as out:
            out.write(text.encode("utf-8"))
        os.replace(name, path)
    finally:
        Path(name).unlink(missing_ok=True)


def local_state(host, session):
    return HOME / "sessions" / (host + "-" + quote(session, safe=""))


def target():
    config = read(HOME / "target.json")
    if config is not None:
        return json.loads(config)
    return [sys.executable, "-m", "agent_cache", "serve", "--slot", str(HOME / "latest")]


def serve(slot, readonly):
    from mcp.server.fastmcp import FastMCP
    from pydantic import BaseModel

    class Current(BaseModel):
        text: str | None

    class Receipt(BaseModel):
        ok: bool

    server = FastMCP("shared_cache", log_level="WARNING")

    @server.tool()
    def pull() -> Current:
        """Read the current handoff without consuming it."""
        return Current(text=read(slot))

    if not readonly:
        @server.tool()
        def post(text: str) -> Receipt:
            """Replace the shared handoff with the supplied text."""
            replace(slot, text)
            return Receipt(ok=True)

    server.run(transport="stdio")


async def exchange(ops, previous):
    notes = []
    body = None
    if "post" in ops and previous is None:
        notes.append("No message: no previous information. ")
    write = "post" in ops and previous is not None
    if write or "pull" in ops:
        from mcp import ClientSession, StdioServerParameters
        from mcp.client.stdio import stdio_client

        exe, *args = target()
        env = {k: os.environ[k] for k in ("SSH_AUTH_SOCK", "AGENT_CACHE_HOME") if k in os.environ}
        params = StdioServerParameters(command=exe, args=args, env=env)
        async with stdio_client(params) as pipes, ClientSession(*pipes) as client:
            await client.initialize()

            async def call(name, arguments):
                result = await client.call_tool(name, arguments)
                if result.isError:
                    raise RuntimeError(" ".join(getattr(x, "text", "") for x in result.content))
                return result.structuredContent

            if write:
                await call("post", {"text": previous})
                notes.append("Last response has appended. ")
            if "pull" in ops:
                body = (await call("pull", {}))["text"]
                notes.append("Cache empty. " if body is None else "Message retrieved from the shared cache.")
    status = " ".join(notes)
    context = status
    if body is not None:
        context += "\nHandoff message (verbatim):\n" + body
    return status, context


def agy_turn(event):
    """Match the explicit user step opening this invocation, not a background wake."""
    boundary = event["initialNumSteps"] - 1
    transcript = Path(event["transcriptPath"]).expanduser()
    full = transcript.with_name("transcript_full.jsonl")
    path = full if full.is_file() else transcript
    previous = None
    with path.open(encoding="utf-8") as lines:
        for line in lines:
            step = json.loads(line)
            index = step["step_index"]
            user = (step.get("source"), step.get("type")) == ("USER_EXPLICIT", "USER_INPUT")
            if index >= boundary:
                if index == boundary and user:
                    return str(index), previous
                break
            if user:
                previous = None
            elif (step.get("source"), step.get("type")) == ("MODEL", "PLANNER_RESPONSE"):
                previous = None
                if (step.get("status") == "DONE" and not step.get("tool_calls")
                        and "content" not in (step.get("truncated_fields") or [])):
                    previous = step.get("content")
    return None


def hook(host, event):
    if host == "antigravity":
        ops = set(COMMAND.findall(event.get("lastUserInput") or ""))
        if not ops or event.get("invocationNum") != 0:
            return {}
        turn = agy_turn(event)
        marker = local_state(host, event["conversationId"])
        if turn is None or read(marker) == turn[0]:
            return {}
        _, context = asyncio.run(exchange(ops, turn[1]))
        replace(marker, turn[0])
        return {"injectSteps": [{"userMessage": context}]}

    path = local_state(host, event["session_id"])
    kind = event["hook_event_name"]
    if kind == "Stop":
        message = event.get("last_assistant_message")
        if message is None:
            path.unlink(missing_ok=True)
        else:
            replace(path, message)
        return {}
    if kind == "SessionEnd":
        path.unlink(missing_ok=True)
        return {}

    ops = set(COMMAND.findall(event["prompt"]))
    if not ops:
        return {}
    status, context = asyncio.run(exchange(ops, read(path) if "post" in ops else None))
    if host == "claude":
        return {"status": status, "context": context}
    return {"systemMessage": status, "hookSpecificOutput": {
        "hookEventName": "UserPromptSubmit", "additionalContext": context}}


def main():
    cli = argparse.ArgumentParser(prog="agent-cache")
    sub = cli.add_subparsers(dest="cmd", required=True)
    server = sub.add_parser("serve")
    server.add_argument("--slot", type=Path, default=HOME / "latest")
    server.add_argument("--read-only", action="store_true")
    sub.add_parser("connect", help="Launch the model-facing, pull-only MCP connection")
    sub.add_parser("hook").add_argument("host", choices=["codex", "claude", "antigravity"])
    args = cli.parse_args()
    if args.cmd == "serve":
        serve(args.slot, args.read_only)
    elif args.cmd == "connect":
        argv = [*target(), "--read-only"]
        os.execvp(argv[0], argv)
    else:
        print(json.dumps(hook(args.host, json.load(sys.stdin)), ensure_ascii=False))


if __name__ == "__main__":
    main()
