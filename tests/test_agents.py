import json
import os
import subprocess
import time

from helpers import ROOT, TempCase
from cockpit import agents as agents_lib

SESSION = "11111111-2222-3333-4444-555555555555"


def assistant(message_id, tokens):
    return json.dumps({"type": "assistant", "message": {"id": message_id, "usage": {"output_tokens": tokens}}}) + "\n"


class ClaudeCase(TempCase):
    """A fake `~/.claude` and a real process tree: a shell (the terminal's) and under it a process (the session's)."""

    def setUp(self):
        super().setUp()
        self.claude = self.base / "claude"
        old = os.environ.get("CLAUDE_CONFIG_DIR")
        os.environ["CLAUDE_CONFIG_DIR"] = str(self.claude)
        self.addCleanup(lambda: os.environ.pop("CLAUDE_CONFIG_DIR") if old is None else os.environ.__setitem__("CLAUDE_CONFIG_DIR", old))
        self.shell = subprocess.Popen(["sh", "-c", "sleep 60; true"])
        self.addCleanup(self.shell.kill)
        self.session_pid = self.child_of(self.shell.pid)
        (self.claude / "sessions").mkdir(parents=True)
        self.registry = self.claude / "sessions" / f"{self.session_pid}.json"
        self.write_registry(status="busy")
        project = self.claude / "projects" / "-work"
        project.mkdir(parents=True)
        self.transcript = project / f"{SESSION}.jsonl"
        self.transcript.write_text(assistant("m1", 100) + assistant("m1", 100) + assistant("m2", 50))
        self.folder = project / SESSION
        subagents = self.folder / "subagents"
        subagents.mkdir(parents=True)
        (subagents / "agent-a1.jsonl").write_text(assistant("s1", 30))
        (subagents / "agent-a1.meta.json").write_text(json.dumps({"agentType": "Explore", "description": "find the bug"}))
        (subagents / "agent-a2.jsonl").write_text(assistant("s2", 10))
        (subagents / "agent-a2.meta.json").write_text(json.dumps({"agentType": "Plan", "description": "plan", "finished": True}))
        running = subagents / "workflows" / "run-1"
        running.mkdir(parents=True)
        (running / "journal.jsonl").write_text(json.dumps({"type": "started", "agentId": "w1", "phase": "▸ review"}) + "\n")
        (running / "agent-w1.jsonl").write_text(assistant("w1", 5))
        (running / "agent-w1.meta.json").write_text(json.dumps({"agentType": "reviewer", "description": "review"}))
        done = subagents / "workflows" / "run-0"
        done.mkdir(parents=True)
        (self.folder / "workflows").mkdir()
        (self.folder / "workflows" / "run-0.json").write_text(json.dumps({"status": "done", "workflowName": "check", "durationMs": 4000}))

    def child_of(self, pid):
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            children = [child for child, parent in agents_lib.parents().items() if parent == pid]
            if children:
                return children[0]
            time.sleep(0.05)
        self.fail("the shell started no child")

    def write_registry(self, **fields):
        self.registry.write_text(json.dumps({"pid": self.session_pid, "sessionId": SESSION, "cwd": str(self.base),
                                             "name": "fix the bug", "kind": "interactive", **fields}))

    def terminal(self):
        return {"id": "t1", "name": "lead", "shell": self.shell.pid, "here": True}


class Sessions(ClaudeCase):
    def test_finds_the_session_of_a_terminal_with_its_agents(self):
        [session] = agents_lib.Agents().state([self.terminal()])
        self.assertEqual((session["id"], session["terminal"], session["terminal_name"], session["state"]), (SESSION, "t1", "lead", "working"))
        self.assertEqual(session["tokens"], 150, "a reply's usage counts once")
        agents = {a["id"]: a for a in session["agents"]}
        self.assertEqual((agents["a1"]["state"], agents["a1"]["label"], agents["a1"]["parent"]), ("running", "find the bug", SESSION))
        self.assertEqual(agents["a2"]["state"], "ended", "a finished subagent")
        self.assertEqual((agents["run:run-1"]["state"], agents["run:run-1"]["label"]), ("running", "review"))
        self.assertEqual((agents["w1"]["state"], agents["w1"]["parent"]), ("running", "run:run-1"))
        self.assertEqual((agents["run:run-0"]["state"], agents["run:run-0"]["label"], agents["run:run-0"]["duration_s"]), ("done", "check", 4))

    def test_a_session_waiting_for_a_permission(self):
        self.write_registry(status="idle", waitingFor="permission prompt")
        [session] = agents_lib.Agents().state([self.terminal()])
        self.assertEqual((session["state"], session["waiting"]), ("waiting", "permission prompt"))
        self.assertEqual({a["id"]: a["state"] for a in session["agents"]}["a1"], "ended", "nothing runs while the session waits")

    def test_an_ended_session_stays_until_its_terminal_goes(self):
        agents = agents_lib.Agents()
        agents.state([self.terminal()])
        os.kill(self.session_pid, 9)
        self.shell.wait(5)
        [session] = agents.state([self.terminal()])
        self.assertEqual((session["id"], session["state"]), (SESSION, "ended"))
        self.assertEqual(agents.state([]), [])

    def test_a_terminal_of_another_shell_has_no_session(self):
        other = subprocess.Popen(["sleep", "60"])
        self.addCleanup(other.kill)
        self.assertEqual(agents_lib.Agents().state([{"id": "t2", "shell": other.pid, "here": True}]), [])


class Backend(ClaudeCase):
    def test_answers_the_sessions_of_the_terminals_panesmith_gives(self):
        window = self.base / "window"
        window.mkdir()
        backend = subprocess.Popen(["python3", "-I", str(ROOT / "apps" / "cockpit" / "backend.py")], cwd=window,
                                   stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, env=os.environ.copy())
        self.addCleanup(backend.kill)
        request = json.loads(backend.stdout.readline())
        self.assertEqual(request["panesmith"]["op"], "terminals")
        other = {"id": "t9", "shell": self.shell.pid, "here": False}
        answer = {"panesmith": {"id": request["panesmith"]["id"], "ok": True, "terminals": [self.terminal(), other]}}
        backend.stdin.write(json.dumps(answer) + "\n")
        backend.stdin.flush()
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            message = json.loads(backend.stdout.readline())
            if message.get("type") == "state" and message["sessions"]:
                break
        self.assertEqual([(s["id"], s["terminal"]) for s in message["sessions"]], [(SESSION, "t1")], "only the layout's terminals")
        backend.stdin.close()
        self.assertEqual(backend.wait(10), 0)
