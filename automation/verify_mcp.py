"""Check one imported transcript through the MCP command registered in Codex."""

import json
import re
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import summary as S
from settings import MIRA, validate
from worker import STATE, TRANSCRIPTS, load


def _call(command, body=None):
    try:
        result = subprocess.run(
            command,
            env=S.BASE_ENV,
            input=body,
            stdin=subprocess.DEVNULL if body is None else None,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=35,
            check=True,
        )
    except (OSError, subprocess.SubprocessError):
        raise S.Delay("mcp_command_failed") from None
    return result.stdout


def _read(session_id):
    config = json.loads(_call([str(S.CLI), "mcp", "get", "mira", "--json"]))
    transport = config.get("transport") or {}
    args = transport.get("args")
    # Only invoke the configured local binary. Never inherit credentials or
    # execute an arbitrary command supplied by the MCP configuration.
    if (
        not config.get("enabled")
        or transport.get("command") != str(MIRA)
        or args not in (["serve", "--mcp"], ["mcp", "serve", "--mcp"])
        or not MIRA.is_absolute()
    ):
        raise S.Review("unexpected_mcp_config")
    if "mira_session_read" in (config.get("disabled_tools") or []):
        raise S.Review("mcp_read_disabled")
    if (
        config.get("enabled_tools") is not None
        and "mira_session_read" not in config["enabled_tools"]
    ):
        raise S.Review("mcp_read_disabled")
    requests = [
        {
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": "2024-11-05",
                "capabilities": {},
                "clientInfo": {"name": "onemira-local-check", "version": "1"},
            },
        },
        {"method": "notifications/initialized", "params": {}},
        {"id": 2, "method": "tools/list", "params": {}},
        {
            "id": 3,
            "method": "tools/call",
            "params": {
                "name": "mira_session_read",
                "arguments": {"session_id": session_id},
            },
        },
    ]
    payload = "".join(json.dumps(dict(msg, jsonrpc="2.0")) + "\n" for msg in requests)
    output = _call([str(MIRA), *args], payload.encode())
    replies = {}
    for line in output.splitlines():
        if line.startswith(b"{"):
            reply = json.loads(line)
            if "id" in reply and "result" in reply:
                replies[reply["id"]] = reply["result"]
    tools = {tool["name"] for tool in replies[2]["tools"]}
    if (
        replies[1]["serverInfo"]["name"] != "mira"
        or "mira_session_read" not in tools
        or replies[3].get("isError")
    ):
        raise S.Review("mcp_read_failed")
    record = json.loads(replies[3]["content"][0]["text"])["data"]
    if not record.get("present") or not record.get("body"):
        raise S.Review("missing_mcp_record")
    return record["body"], len(tools)


def _norm(text):
    return "".join(c.lower() for c in text if c.isalnum())


def check(job):
    """Validate all chunks in order. Report counts only, never session IDs or text."""
    status = load(job / "status.json")
    receipt = load(job / "mira-receipt.json")
    if not receipt or not status:
        raise S.Delay("not_registered")
    sid = receipt["session_id"]
    if not re.fullmatch(r"[A-Za-z0-9_-]{8,128}", sid) or status.get("mira_session_id") != sid:
        raise S.Review("unexpected_mcp_session")
    filename = status["name"] + ".txt"
    path = TRANSCRIPTS / filename
    if path.name != filename or path.resolve() != path or not path.is_file():
        raise S.Review("invalid_transcript_path")
    raw = path.read_bytes()
    if status["sha256"] != S.digest(raw):
        raise S.Review("bad_transcript_hash")
    clips = re.split(r"(?m)^\[\d+:\d\d:\d\d - \d+:\d\d:\d\d\] ", raw.decode())[1:]
    if not clips or len(clips) != receipt["count"]:
        raise S.Review("unexpected_segment_count")
    body, count = _read(sid)
    native = _norm(body)
    offset = 0
    for clip in clips:
        phrase = _norm(clip)
        where = native.find(phrase, offset)
        if not phrase or where < 0:
            raise S.Review("mcp_content_mismatch")
        offset = where + len(phrase)
    print(
        json.dumps(
            dict(
                server="mira",
                tools=count,
                present=True,
                segments=len(clips),
                matched=len(clips),
                expected=len(clips),
            )
        )
    )


if __name__ == "__main__":
    if len(sys.argv) != 2 or not re.fullmatch(r"[0-9a-f]{16}-azure", sys.argv[1]):
        raise SystemExit("Expected an Azure job ID.")
    try:
        validate()
        check(STATE / "jobs" / sys.argv[1])
    except (S.Review, S.Delay) as error:
        raise SystemExit(str(error)) from None
    except (OSError, KeyError, IndexError, TypeError, AttributeError, ValueError):
        raise SystemExit("Invalid or unavailable MCP data.") from None
