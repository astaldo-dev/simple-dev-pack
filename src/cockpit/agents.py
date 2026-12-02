"""The agent sessions of the cockpit's layout: Claude Code sessions in its terminals, their subagents and workflows.

Panesmith tells the backend its terminals (`terminals`, with `here` for those in the window's layout). A Claude Code
session belongs to a terminal of the layout when its process (from Claude Code's registry,
`~/.claude/sessions/<pid>.json`) runs under that terminal's shell. A session whose process ended stays in the list,
`ended`, as long as its terminal is in the layout and no new session started in it.

Everything else comes from the files Claude Code writes, read only:
- the transcript `~/.claude/projects/<project>/<session>.jsonl`: the output tokens of the session;
- its subagents `<project>/<session>/subagents/agent-<id>.jsonl` with `agent-<id>.meta.json` (`agentType`,
  `description`, `parentAgentId`, `finished`);
- its workflow runs: agents in `<project>/<session>/subagents/workflows/<run>/` with a `journal.jsonl`, and the record
  of a finished run in `<project>/<session>/workflows/<run>.json` (`status`, `workflowName`, `durationMs`,
  `agentCount`).

A subagent runs while the session works, its meta has no `finished: true` and its transcript changed in the last
`ACTIVE_S` seconds. A workflow runs while the session lives and the run has no record; its agent runs while the run
runs and its journal has `started` and no `result` for it. Only Claude Code is known.
"""

import glob
import json
import os
import re
import subprocess
import time
from pathlib import Path

ACTIVE_S = 120  # a subagent whose transcript did not change for longer has ended
STATES = {"busy": "working", "working": "working", "idle": "idle", "shell": "idle"}
CHUNK = 8 << 20  # transcripts are read in pieces of this size
MESSAGE_ID = re.compile(rb'"id":\s*"(msg_[^"]+)"')
OUTPUT_TOKENS = re.compile(rb'"output_tokens":\s*(\d+)')


def claude_dir():
    return Path(os.environ.get("CLAUDE_CONFIG_DIR") or os.path.expanduser("~/.claude"))


def read_json(path):
    """The object in a JSON file, or `None` when it is missing, unreadable or no object."""
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def read_jsonl(path):
    """The objects of a JSON Lines file; unreadable lines (a line being written) are skipped."""
    found = []
    try:
        with open(path, encoding="utf-8", errors="replace") as handle:
            for line in handle:
                try:
                    item = json.loads(line)
                except ValueError:
                    continue
                if isinstance(item, dict):
                    found.append(item)
    except OSError:
        pass
    return found


def parents():
    """`{pid: parent pid}` of every process, from `ps` (Linux and macOS)."""
    try:
        out = subprocess.run(["ps", "-A", "-o", "pid=,ppid="], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                             stderr=subprocess.DEVNULL, timeout=5, check=False).stdout
    except (OSError, subprocess.SubprocessError):
        return {}
    table = {}
    for line in out.decode("ascii", "replace").splitlines():
        fields = line.split()
        if len(fields) == 2 and fields[0].isdigit() and fields[1].isdigit():
            table[int(fields[0])] = int(fields[1])
    return table


def under(pid, ancestor, table):
    """`pid` is `ancestor` or runs under it."""
    seen = set()
    while pid and pid not in seen:
        if pid == ancestor:
            return True
        seen.add(pid)
        pid = table.get(pid)
    return False


def registry():
    """The live sessions of Claude Code's registry: `{session id: entry}` with a `pid` that runs."""
    found = {}
    for path in sorted(glob.glob(str(claude_dir() / "sessions" / "*.json"))):
        entry = read_json(path)
        if not entry or not isinstance(entry.get("sessionId"), str) or type(entry.get("pid")) is not int:
            continue
        try:
            os.kill(entry["pid"], 0)
        except ProcessLookupError:
            continue
        except PermissionError:
            pass
        found[entry["sessionId"]] = entry
    return found


def session_state(entry):
    """`(state, waiting)` of a live session from its registry entry: `working`, `waiting` (for the user, e.g. a
    permission prompt) or `idle`."""
    waiting = entry.get("waitingFor")
    if isinstance(waiting, str) and waiting:
        return "waiting", waiting
    return STATES.get(entry.get("status"), "idle"), None


def reply_usage(line):
    """`(message id, output tokens)` of a transcript line of a reply, else `None`. A transcript can be hundreds of MB,
    so a line is parsed as JSON only when the quick look finds no message id."""
    if b'"assistant"' not in line or b'"usage"' not in line:
        return None
    usage = line.find(b'"usage"')
    found = MESSAGE_ID.search(line)
    tokens = OUTPUT_TOKENS.search(line, usage)
    if found and tokens:
        return found.group(1).decode("ascii", "replace"), int(tokens.group(1))
    try:
        entry = json.loads(line)
    except ValueError:
        return None
    message = entry.get("message") if isinstance(entry, dict) and entry.get("type") == "assistant" else None
    usage = message.get("usage") if isinstance(message, dict) else None
    if not isinstance(usage, dict) or not message.get("id"):
        return None
    tokens = usage.get("output_tokens")
    return str(message["id"]), tokens if type(tokens) is int else 0


class Usage:
    """The output tokens of transcripts, read only as far as they grew: every reply's usage counts once (its blocks
    repeat it)."""

    def __init__(self):
        self.files = {}  # path -> {"offset", "rest", "messages": {id: output tokens}}
        self.used = set()  # the paths asked for since `keep`

    def output(self, path):
        self.used.add(path)
        try:
            size = os.path.getsize(path)
        except OSError:
            return None
        state = self.files.get(path)
        if state is None or size < state["offset"]:
            state = self.files[path] = {"offset": 0, "rest": b"", "messages": {}}
        try:
            with open(path, "rb") as handle:
                handle.seek(state["offset"])
                while state["offset"] < size:
                    data = state["rest"] + handle.read(min(CHUNK, size - state["offset"]))
                    state["offset"] = handle.tell()
                    lines = data.split(b"\n")
                    state["rest"] = lines.pop()
                    for line in lines:
                        found = reply_usage(line)
                        if found:
                            state["messages"][found[0]] = found[1]
        except OSError:
            pass
        return sum(state["messages"].values())

    def keep(self):
        """Forgets the transcripts nobody asked for since the last `keep`."""
        for path in [path for path in self.files if path not in self.used]:
            del self.files[path]
        self.used = set()


def transcript(session):
    """The transcript of a session, or `None` before Claude Code wrote it."""
    found = sorted(glob.glob(str(claude_dir() / "projects" / "*" / f"{glob.escape(session)}.jsonl")))
    return Path(found[0]) if found else None


def agent_id(path):
    return path.stem.removeprefix("agent-")


def mtime(path):
    try:
        return os.path.getmtime(path)
    except OSError:
        return None


class Agents:
    """The sessions of the layout's terminals and their agents, for the window's message `state`."""

    def __init__(self, clock=time.time):
        self.clock = clock
        self.usage = Usage()
        self.last = {}  # terminal id -> the last session seen in it (to keep it after it ended)
        self.paths = {}  # session id -> its transcript

    def sessions(self, terminals):
        """The sessions of `terminals` (those of the layout), in the order of the terminals."""
        live = registry()
        table = parents() if live else {}
        found, kept = [], set()
        for terminal in terminals:
            shell = terminal.get("shell")
            current = None
            if type(shell) is int:
                for session, entry in live.items():
                    if under(entry["pid"], shell, table):
                        current = (session, entry)
                        break
            if current is not None:
                session, entry = current
                state, waiting = session_state(entry)
                item = {"id": session, "terminal": terminal.get("id"), "terminal_name": terminal.get("name"),
                        "name": entry.get("name") if isinstance(entry.get("name"), str) else None,
                        "cwd": entry.get("cwd") if isinstance(entry.get("cwd"), str) else terminal.get("dir"),
                        "started": entry.get("startedAt") if type(entry.get("startedAt")) is int else None,
                        "state": state, "waiting": waiting}
                self.last[terminal.get("id")] = item
            else:
                last = self.last.get(terminal.get("id"))
                if last is None:
                    continue
                item = {**last, "state": "ended", "waiting": None, "terminal_name": terminal.get("name")}
            kept.add(terminal.get("id"))
            found.append(item)
        for terminal in [terminal for terminal in self.last if terminal not in kept]:
            del self.last[terminal]
        return found

    def describe(self, session):
        """A session with its tokens, its last activity and its agents (`agents`)."""
        path = self.paths.get(session["id"])
        if path is None or not path.exists():
            path = transcript(session["id"])
            if path is not None:
                self.paths[session["id"]] = path
        alive = session["state"] != "ended"
        working = session["state"] == "working"
        agents = []
        if path is not None:
            folder = path.with_suffix("")
            agents = self.subagents(session["id"], folder, working) + self.workflows(session["id"], folder, alive)
        changed = mtime(path) if path is not None else None
        return {**session, "tokens": self.usage.output(str(path)) if path is not None else None,
                "last_activity": int(changed * 1000) if changed else None, "agents": agents}

    def subagents(self, session, folder, working):
        known = {agent_id(path) for path in (folder / "subagents").glob("agent-*.jsonl")}
        nodes = []
        for path in sorted((folder / "subagents").glob("agent-*.jsonl"), key=lambda p: (mtime(p) or 0, p.name)):
            meta = read_json(path.with_suffix(".meta.json")) or {}
            parent = meta.get("parentAgentId")
            age = self.clock() - (mtime(path) or 0)
            running = working and meta.get("finished") is not True and age < ACTIVE_S
            nodes.append({"id": agent_id(path), "kind": "subagent", "type": meta.get("agentType"),
                          "label": meta.get("description") or meta.get("agentType") or agent_id(path),
                          "parent": parent if parent in known else session, "run": None,
                          "state": "running" if running else "ended", "tokens": self.usage.output(str(path))})
        return nodes

    def workflows(self, session, folder, alive):
        runs = {}
        for run in (folder / "subagents" / "workflows").glob("*/"):
            runs.setdefault(run.name, None)
        for record in (folder / "workflows").glob("*.json"):
            runs[record.stem] = read_json(record)
        nodes = []
        for run, record in sorted(runs.items(), key=lambda item: mtime(folder / "subagents" / "workflows" / item[0]) or 0):
            journal = read_jsonl(folder / "subagents" / "workflows" / run / "journal.jsonl")
            name = (record or {}).get("workflowName") or next(
                (str(item.get("phase")).removeprefix("▸ ") for item in journal
                 if item.get("type") == "started" and item.get("phase")), None)
            if record is not None:
                state = (record.get("result") or {}).get("status") if isinstance(record.get("result"), dict) else None
                state = state or record.get("status") or "done"
            else:
                state = "running" if alive else "incomplete"
            duration = record.get("durationMs") if record else None
            nodes.append({"id": f"run:{run}", "kind": "workflow", "type": None, "label": name or run,
                          "parent": session, "run": run, "state": state,
                          "duration_s": round(duration / 1000) if type(duration) in (int, float) else None,
                          "tokens": None})
            started = {item.get("agentId") for item in journal if item.get("type") == "started"}
            finished = {item.get("agentId") for item in journal if item.get("type") == "result"}
            for path in sorted((folder / "subagents" / "workflows" / run).glob("agent-*.jsonl")):
                meta = read_json(path.with_suffix(".meta.json")) or {}
                identifier = agent_id(path)
                running = (state == "running" and meta.get("finished") is not True
                           and identifier in started and identifier not in finished)
                nodes.append({"id": identifier, "kind": "subagent", "type": meta.get("agentType"),
                              "label": meta.get("description") or meta.get("agentType") or identifier,
                              "parent": f"run:{run}", "run": run, "state": "running" if running else "ended",
                              "tokens": self.usage.output(str(path))})
        return nodes

    def state(self, terminals):
        """The sessions of the layout's terminals with their agents."""
        sessions = [self.describe(session) for session in self.sessions(terminals)]
        live = {session["id"] for session in sessions}
        self.paths = {key: value for key, value in self.paths.items() if key in live}
        self.usage.keep()
        return sessions
