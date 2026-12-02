"""The backend of the cockpit window: the agent sessions of its layout, Files and Git.

Every `TICK_S` seconds it asks Panesmith for the terminals (`{"panesmith": {"id", "op": "terminals"}}`); the answer
comes on stdin like a window's message, under `panesmith`. The sessions of the terminals in the window's layout go to
the window as `state`, when they changed, and their folders to Files as roots; the roots of Files are the tabs of Git.

From the window: `state` (answers `state`), the messages of Files (`files.MESSAGE_TYPES`) and of Git
(`git.MESSAGE_TYPES`); another `type` is an `error`. To the window: `state` (`sessions`, `error`: why the terminals
are not known, or `null`), `error` (`error`), and the messages of Files and Git.

`backend.py --search` is the search child of Files.
"""

import json
import os
import queue
import sys
import threading
import time
from pathlib import Path

from cockpit import agents as agents_lib
from cockpit import files as files_lib
from cockpit import git as git_lib

TICK_S = 2.0
STOP_S = 5.0
MAX_MESSAGE = 1_000_000


class Cockpit:
    """The agents part: asks for the terminals, answers `state`. The sessions are read in a thread of their own (`serve`):
    the first read of a long transcript takes seconds, and the window, Files and Git do not wait for it."""

    def __init__(self, send, files, agents=None):
        self.send = send
        self.files = files
        self.agents = agents or agents_lib.Agents()
        self.inbox = queue.Queue()
        self.lock = threading.Lock()  # `last`, `sessions` and `error` are read by the main thread too
        self.asked = 0  # the id of the last `terminals` request
        self.waiting = False  # a request has no answer yet
        self.sessions = None  # the last sessions, `None` before the first answer
        self.error = None  # why the terminals are not known
        self.last = None  # the last `state` sent

    def ask(self):
        """Asks Panesmith for the terminals, unless the last request waits for its answer or its sessions."""
        if self.waiting:
            return
        self.asked += 1
        self.waiting = True
        self.send({"panesmith": {"id": self.asked, "op": "terminals"}})

    def answer(self, reply):
        """Panesmith's answer: the terminals of the layout, or why there are none."""
        if not isinstance(reply, dict) or reply.get("id") != self.asked:
            return
        if reply.get("ok") is not True:
            self.inbox.put(([], str(reply.get("error") or "Panesmith did not list the terminals.")))
            return
        terminals = [item for item in reply.get("terminals") or []
                     if isinstance(item, dict) and item.get("here", True) is True]
        self.inbox.put((terminals, None))

    def serve(self):
        """The thread of the sessions: reads them for each answer of Panesmith; ends at `None`."""
        while True:
            item = self.inbox.get()
            if item is None:
                return
            self.update(*item)
            self.waiting = False

    def update(self, terminals, error=None):
        try:
            sessions = self.agents.state(terminals)
        except Exception as failure:  # the window keeps the last sessions and shows why
            print(f"error: agents: {failure!r}", file=sys.stderr)
            sessions, error = self.sessions, f"Reading the sessions failed: {failure}"
        with self.lock:
            self.sessions, self.error = sessions, error
        self.files.post(("sessions", [item["cwd"] for item in sessions or [] if item.get("cwd")]))
        self.send_state()

    def message(self):
        return {"type": "state", "sessions": self.sessions or [], "error": self.error}

    def send_state(self, force=False):
        with self.lock:
            message = self.message()
            if not force and message == self.last:
                return
            self.last = message
        if len(json.dumps(message, ensure_ascii=False).encode("utf-8")) > MAX_MESSAGE:
            self.send({"type": "error", "error": "The sessions are too large to show."})
            return
        self.send(message)


class FilesUnavailable:
    """Instead of `Files` when it cannot start: the window's messages of Files get `files_error`."""

    def __init__(self, error, send):
        self.error = error
        self.send = send

    def post(self, item):
        if item is not None and item[0] == "message":
            self.send({"type": "files_error", "error": self.error})


def main(argv, script):
    if argv[1:] == ["--search"]:
        return files_lib.search_main(argv[1:])
    send_lock = threading.Lock()

    def send(message):
        # Bytes, not text: a strict stdout would end the backend at a file name that is not UTF-8.
        data = (json.dumps(message, ensure_ascii=False) + "\n").encode("utf-8", "replace")
        with send_lock:
            sys.stdout.buffer.write(data)
            sys.stdout.buffer.flush()

    here = Path.cwd()  # the window's folder, kept until the window is deleted
    git = git_lib.Git(here / "git.json", send)
    git.start()

    def send_files(message):
        # The roots of Files are the tabs of Git too.
        send(message)
        if message.get("type") == "roots":
            git.post(("roots", [{"id": root["id"], "path": root["path"], "missing": root["missing"]}
                                for root in message["roots"]]))

    search = [sys.executable, "-I", os.path.abspath(script), "--search"]
    try:
        files = files_lib.Files(here / "files.json", send_files, search)
    except OSError as error:
        print(f"error: files: {error}", file=sys.stderr)
        files = FilesUnavailable(f"watching files: {error.strerror or error}", send)
        git.post(("roots", []))
    else:
        files.start()
    cockpit = Cockpit(send, files)
    threads = [threading.Thread(target=cockpit.serve, daemon=True)]
    if isinstance(files, files_lib.Files):
        threads.append(threading.Thread(target=files.serve, daemon=True))
    threads.append(threading.Thread(target=git.serve, daemon=True))
    for thread in threads:
        thread.start()
    lines = queue.Queue()

    def read_stdin():
        for raw in sys.stdin.buffer:
            line = raw.decode("utf-8", errors="replace")
            if line.strip():
                lines.put(line)
        lines.put(None)

    threading.Thread(target=read_stdin, daemon=True).start()
    next_tick = time.monotonic()
    try:
        while True:
            try:
                line = lines.get(timeout=max(0.0, next_tick - time.monotonic()))
            except queue.Empty:
                line = ""
            if line is None:
                files.post(None)
                git.post(None)
                cockpit.inbox.put(None)
                for thread in threads:
                    thread.join(STOP_S)  # the window's last messages are handled before the end
                return 0
            if line:
                route(line, cockpit, files, git, send)
            if time.monotonic() >= next_tick:
                cockpit.ask()
                next_tick = time.monotonic() + TICK_S
    except BrokenPipeError:
        return 0
    finally:
        git.stop_net()
        if isinstance(files, files_lib.Files):
            files.cancel_search()  # the search runs in a session of its own


def route(line, cockpit, files, git, send):
    """A line on stdin: Panesmith's answer, or a message of the window for the cockpit, Files or Git."""
    try:
        message = json.loads(line)
    except ValueError:
        send({"type": "error", "error": "invalid window message"})
        return
    if isinstance(message, dict) and set(message) == {"panesmith"}:
        cockpit.answer(message["panesmith"])
        return
    kind = message.get("type") if isinstance(message, dict) else None
    if kind == "state":
        cockpit.send_state(force=True)
    elif kind in files_lib.MESSAGE_TYPES:
        files.post(("message", message))
    elif kind in git_lib.MESSAGE_TYPES:
        git.post(("message", message))
    else:
        send({"type": "error", "error": "invalid window message"})
