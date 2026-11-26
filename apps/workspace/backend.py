#!/usr/bin/env python3
"""The backend of the window Files & Git.

It reads one JSON message per line on its input and answers on its output,
one JSON message per line (at most 1 MB each). A request of the document is
`{"id": 7, "op": "list", ...}`; its answer `{"id": 7, "ok": true, "result":
...}` or `{"id": 7, "ok": false, "error": "..."}`. On its own the backend
sends `{"event": "session-files", ...}`: the files the agent sessions in the
terminals of Panesmith read or changed.

It runs as the user, with the user's git. Messages of the document are
taken as untrusted: git gets its arguments as a list, never through a
shell, names of branches and commits are checked, and `--` ends options.
"""

import json
import os
import re
import subprocess
import sys
import threading
import time

# A message is at most 1 MB; the text of a file gets some room for the rest.
MAX_TEXT = 900 * 1024
MAX_DIFF = 800 * 1024
MAX_LIST = 5000
MAX_MATCHES = 500
MAX_SEARCH_FILE = 2 * 1024 * 1024
SKIPPED_DIRS = {".git", "node_modules", "target", "dist", "build", "__pycache__", ".venv", "venv", ".next", ".cache"}
GIT_TIMEOUT = 120
NETWORK_TIMEOUT = 300

out_lock = threading.Lock()


def send(message):
    line = json.dumps(message, ensure_ascii=False, separators=(",", ":"))
    with out_lock:
        sys.stdout.write(line + "\n")
        sys.stdout.flush()


class Failure(Exception):
    """What went wrong, said to the user."""


# ---------------------------------------------------------------- files

def absolute(path):
    if not isinstance(path, str) or not path:
        raise Failure("no path")
    path = os.path.expanduser(path)
    if not os.path.isabs(path):
        raise Failure("the path is not absolute: " + path)
    return os.path.normpath(path)


def is_binary(chunk):
    return b"\0" in chunk


def op_list(m):
    path = absolute(m.get("path"))
    try:
        names = os.listdir(path)
    except OSError as e:
        raise Failure(str(e))
    entries = []
    for name in names:
        full = os.path.join(path, name)
        try:
            is_dir = os.path.isdir(full)
            size = 0 if is_dir else os.path.getsize(full)
        except OSError:
            continue
        entries.append({"name": name, "dir": is_dir, "size": size})
    entries.sort(key=lambda e: (not e["dir"], e["name"].lower()))
    return {"path": path, "entries": entries[:MAX_LIST], "more": len(entries) > MAX_LIST}


def op_read(m):
    path = absolute(m.get("path"))
    try:
        size = os.path.getsize(path)
        with open(path, "rb") as f:
            data = f.read(MAX_TEXT + 1)
    except OSError as e:
        raise Failure(str(e))
    if is_binary(data[:8192]):
        return {"path": path, "binary": True, "size": size}
    if len(data) > MAX_TEXT:
        return {"path": path, "tooLarge": True, "size": size}
    text = data.decode("utf-8", errors="replace")
    return {"path": path, "text": text, "size": size, "mtime": os.path.getmtime(path)}


def op_write(m):
    path = absolute(m.get("path"))
    text = m.get("text")
    if not isinstance(text, str):
        raise Failure("no text")
    expected = m.get("mtime")
    try:
        if expected is not None and os.path.exists(path) and abs(os.path.getmtime(path) - expected) > 0.0005:
            if not m.get("force"):
                return {"path": path, "changed": True}
        with open(path, "w", encoding="utf-8", newline="") as f:
            f.write(text)
        return {"path": path, "mtime": os.path.getmtime(path)}
    except OSError as e:
        raise Failure(str(e))


def op_stat(m):
    path = absolute(m.get("path"))
    if not os.path.exists(path):
        return {"path": path, "exists": False}
    return {"path": path, "exists": True, "dir": os.path.isdir(path), "mtime": os.path.getmtime(path)}


def walk(root):
    """Files under `root`, without folders that hold no sources."""
    for folder, dirs, files in os.walk(root):
        dirs[:] = sorted(d for d in dirs if d not in SKIPPED_DIRS)
        for name in sorted(files):
            yield os.path.join(folder, name)


def op_search(m):
    query = m.get("query")
    if not isinstance(query, str) or not query:
        raise Failure("nothing to search for")
    flags = 0 if m.get("case") else re.IGNORECASE
    try:
        pattern = re.compile(query if m.get("regex") else re.escape(query), flags)
    except re.error as e:
        raise Failure("not a regular expression: " + str(e))
    roots = [absolute(p) for p in m.get("roots", [])]
    files = [absolute(p) for p in m.get("files", [])]
    seen = set()
    matches = []
    names = []
    searched = 0

    def search_file(path):
        nonlocal searched
        if path in seen:
            return
        seen.add(path)
        if pattern.search(os.path.basename(path)) and len(names) < MAX_MATCHES:
            names.append(path)
        try:
            if os.path.getsize(path) > MAX_SEARCH_FILE:
                return
            with open(path, "rb") as f:
                data = f.read()
        except OSError:
            return
        if is_binary(data[:8192]):
            return
        searched += 1
        for number, line in enumerate(data.decode("utf-8", errors="replace").splitlines(), 1):
            found = pattern.search(line)
            if found:
                # A window around the match, so a long line shows it.
                start = max(0, found.start() - 80)
                matches.append({"path": path, "line": number, "column": found.start() - start, "length": found.end() - found.start(), "text": line[start:found.end() + 240], "cut": start > 0})
                if len(matches) >= MAX_MATCHES:
                    raise StopIteration

    try:
        for path in files:
            search_file(path)
        for root in roots:
            for path in walk(root):
                search_file(path)
    except StopIteration:
        return {"matches": matches, "names": names, "searched": searched, "more": True}
    return {"matches": matches, "names": names, "searched": searched, "more": False}


# ---------------------------------------------------------------- git

def git(repo, args, timeout=GIT_TIMEOUT, check=True):
    env = dict(os.environ)
    env["GIT_TERMINAL_PROMPT"] = "0"
    env["GCM_INTERACTIVE"] = "never"
    env["LC_ALL"] = "C"
    env.setdefault("GIT_SSH_COMMAND", "ssh -o BatchMode=yes")
    try:
        done = subprocess.run(
            ["git", "-c", "core.quotepath=off", "-c", "color.ui=never"] + args,
            cwd=repo, env=env, stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=timeout,
        )
    except FileNotFoundError:
        raise Failure("git is not installed")
    except subprocess.TimeoutExpired:
        raise Failure("git took longer than %d s" % timeout)
    out = done.stdout.decode("utf-8", errors="replace")
    err = done.stderr.decode("utf-8", errors="replace")
    if check and done.returncode != 0:
        said = [l.strip() for l in err.splitlines() if l.strip()]
        raise Failure(said[-1] if said else "git failed")
    return out, err, done.returncode


def repository(m):
    return absolute(m.get("repo"))


REF = re.compile(r"^(?!-)(?!.*\.\.)[^\s~^:?*\[\\\x00-\x1f\x7f]+$")
HASH = re.compile(r"^[0-9a-fA-F]{4,64}$")


def ref_name(value, what="branch"):
    if not isinstance(value, str) or not REF.match(value) or value.endswith(".lock") or value.endswith("/"):
        raise Failure("not a %s: %r" % (what, value))
    return value


def commit_id(value):
    if not isinstance(value, str) or not (HASH.match(value) or re.match(r"^stash@\{\d+\}$", value)):
        raise Failure("not a commit: %r" % (value,))
    return value


def op_repo(m):
    """The repository a folder is in, or none."""
    path = absolute(m.get("path"))
    if not os.path.isdir(path):
        path = os.path.dirname(path)
    out, _, code = git(path, ["rev-parse", "--show-toplevel"], check=False)
    if code != 0:
        return {"repo": None}
    return {"repo": os.path.normpath(out.strip())}


def op_refs(m):
    repo = repository(m)
    sep = "\x1f"
    out, _, _ = git(repo, [
        "for-each-ref",
        "--format=%(refname)" + sep + "%(objectname)" + sep + "%(upstream:short)" + sep + "%(upstream:track)" + sep + "%(HEAD)" + sep + "%(*objectname)",
        "refs/heads", "refs/remotes", "refs/tags",
    ])
    local, remote, tags = [], [], []
    for line in out.splitlines():
        parts = line.split(sep)
        if len(parts) < 6:
            continue
        name, target, upstream, track, head, peeled = parts
        if name.startswith("refs/heads/"):
            ahead = re.search(r"ahead (\d+)", track)
            behind = re.search(r"behind (\d+)", track)
            local.append({
                "name": name[len("refs/heads/"):], "commit": target, "upstream": upstream or None,
                "ahead": int(ahead.group(1)) if ahead else 0, "behind": int(behind.group(1)) if behind else 0,
                "gone": "gone" in track, "head": head == "*",
            })
        elif name.startswith("refs/remotes/"):
            short = name[len("refs/remotes/"):]
            if short.endswith("/HEAD"):
                continue
            remote.append({"name": short, "commit": target})
        else:
            tags.append({"name": name[len("refs/tags/"):], "commit": peeled or target})
    head_out, _, _ = git(repo, ["rev-parse", "HEAD"], check=False)
    branch_out, _, code = git(repo, ["symbolic-ref", "--short", "-q", "HEAD"], check=False)
    worktrees = []
    out, _, _ = git(repo, ["worktree", "list", "--porcelain"])
    current = {}
    for line in out.splitlines() + [""]:
        if not line:
            if current:
                worktrees.append(current)
            current = {}
        elif line.startswith("worktree "):
            current["path"] = line[len("worktree "):]
        elif line.startswith("HEAD "):
            current["commit"] = line[len("HEAD "):]
        elif line.startswith("branch "):
            current["branch"] = line[len("branch "):].replace("refs/heads/", "", 1)
        elif line == "detached":
            current["detached"] = True
        elif line == "bare":
            current["bare"] = True
    stashes = []
    out, _, _ = git(repo, ["stash", "list", "--format=%gd" + sep + "%H" + sep + "%s" + sep + "%at"])
    for line in out.splitlines():
        parts = line.split(sep)
        if len(parts) == 4:
            stashes.append({"name": parts[0], "commit": parts[1], "subject": parts[2], "time": int(parts[3] or 0)})
    remotes_out, _, _ = git(repo, ["remote"])
    state = None
    git_dir_out, _, _ = git(repo, ["rev-parse", "--git-dir"], check=False)
    git_dir = os.path.join(repo, git_dir_out.strip())
    for marker, said in (("MERGE_HEAD", "merging"), ("rebase-merge", "rebasing"), ("rebase-apply", "rebasing"), ("CHERRY_PICK_HEAD", "cherry-picking")):
        if os.path.exists(os.path.join(git_dir, marker)):
            state = said
    changes, _, _ = git(repo, ["status", "--porcelain"], check=False)
    return {
        "repo": repo, "head": head_out.strip() or None, "branch": branch_out.strip() if code == 0 else None,
        "local": local, "remote": remote, "tags": tags, "worktrees": worktrees, "stashes": stashes,
        "remotes": remotes_out.split(), "state": state, "changes": len([l for l in changes.splitlines() if l.strip()]),
    }


def op_log(m):
    repo = repository(m)
    limit = max(1, min(int(m.get("limit") or 600), 5000))
    sep = "\x1f"
    args = ["log", "--topo-order", "--date-order", "-n", str(limit),
            "--format=%H" + sep + "%P" + sep + "%an" + sep + "%ae" + sep + "%at" + sep + "%s" + "\x1e",
            "--branches", "--remotes", "--tags"]
    head, _, code = git(repo, ["rev-parse", "-q", "--verify", "HEAD"], check=False)
    if code == 0:
        args.append("HEAD")
    else:
        return {"commits": []}
    stash_out, _, _ = git(repo, ["stash", "list", "--format=%H %P"], check=False)
    stashes = set()
    helpers = set()  # the index and untracked commits of stashes
    for line in stash_out.splitlines():
        ids = line.split()
        if ids and HASH.match(ids[0]):
            stashes.add(ids[0])
            helpers.update(ids[2:])
    args += sorted(stashes)
    out, _, _ = git(repo, args)
    commits = []
    for record in out.split("\x1e"):
        record = record.strip("\n")
        if not record:
            continue
        parts = record.split(sep)
        if len(parts) < 6:
            continue
        sha, parents, name, email, when, subject = parts[:6]
        if sha in helpers:
            continue
        entry = {"hash": sha, "parents": parents.split(), "author": name, "email": email, "time": int(when or 0), "subject": subject}
        if sha in stashes:
            # A stash's index and untracked commits are no part of the history.
            entry["parents"] = entry["parents"][:1]
            entry["stash"] = True
        commits.append(entry)
    return {"commits": commits, "more": len(commits) >= limit}


def op_commit(m):
    repo = repository(m)
    commit = commit_id(m.get("commit"))
    sep = "\x1f"
    out, _, _ = git(repo, ["show", "-s", "--format=%H" + sep + "%P" + sep + "%an" + sep + "%ae" + sep + "%at" + sep + "%cn" + sep + "%ce" + sep + "%ct" + sep + "%B", commit, "--"])
    parts = out.split(sep, 8)
    if len(parts) < 9:
        raise Failure("no such commit")
    sha, parents, an, ae, at, cn, ce, ct, body = parts
    parents = parents.split()
    if m.get("stash"):
        parents = parents[:1]
    if parents:
        files_out, _, _ = git(repo, ["diff", "--name-status", "-M", "-z", parents[0], sha, "--"])
    else:
        files_out, _, _ = git(repo, ["diff-tree", "--root", "--no-commit-id", "-r", "--name-status", "-M", "-z", sha, "--"])
    stats_out, _, _ = git(repo, ["diff", "--numstat", "-M", "-z", parents[0], sha, "--"] if parents else ["diff-tree", "--root", "--no-commit-id", "-r", "--numstat", "-M", "-z", sha, "--"])
    files = []
    tokens = files_out.split("\0")
    i = 0
    while i < len(tokens):
        status = tokens[i]
        if not status:
            i += 1
            continue
        if status[0] in "RC" and i + 2 < len(tokens):
            files.append({"status": status[0], "old": tokens[i + 1], "path": tokens[i + 2]})
            i += 3
        elif i + 1 < len(tokens):
            files.append({"status": status[0], "path": tokens[i + 1]})
            i += 2
        else:
            break
    counts = {}
    tokens = stats_out.split("\0")
    i = 0
    while i < len(tokens):
        token = tokens[i]
        fields = token.split("\t")
        if len(fields) == 3 and fields[2]:
            counts[fields[2]] = (fields[0], fields[1])
            i += 1
        elif len(fields) == 3 and i + 2 < len(tokens):
            counts[tokens[i + 2]] = (fields[0], fields[1])
            i += 3
        else:
            i += 1
    for f in files:
        added, removed = counts.get(f["path"], ("", ""))
        f["added"] = int(added) if added.isdigit() else None
        f["removed"] = int(removed) if removed.isdigit() else None
    branches_out, _, _ = git(repo, ["branch", "-a", "--contains", sha, "--format=%(refname:short)"], check=False)
    return {
        "hash": sha, "parents": parents, "author": an, "email": ae, "time": int(at or 0),
        "committer": cn, "committerEmail": ce, "committed": int(ct or 0), "message": body.rstrip("\n"),
        "files": files, "branches": branches_out.split()[:50],
    }


def op_diff(m):
    repo = repository(m)
    commit = commit_id(m.get("commit"))
    path = m.get("path")
    if not isinstance(path, str) or not path:
        raise Failure("no file")
    paths = [path]
    old = m.get("old")
    if isinstance(old, str) and old and old != path:
        paths.insert(0, old)
    parents, _, _ = git(repo, ["show", "-s", "--format=%P", commit, "--"])
    parents = parents.split()
    if parents:
        out, _, _ = git(repo, ["diff", "-M", "--no-color", "--no-ext-diff", parents[0], commit, "--"] + paths)
    else:
        out, _, _ = git(repo, ["show", "--format=", "--no-color", "--no-ext-diff", commit, "--"] + paths)
    if len(out) > MAX_DIFF:
        return {"diff": out[:MAX_DIFF], "cut": True}
    return {"diff": out, "cut": False}


def op_checkout(m):
    repo = repository(m)
    branch = ref_name(m.get("branch"))
    if m.get("remote"):
        local = branch.split("/", 1)[1] if "/" in branch else branch
        out, _, code = git(repo, ["rev-parse", "-q", "--verify", "refs/heads/" + local], check=False)
        if code == 0:
            _, err, _ = git(repo, ["switch", local, "--"])
        else:
            _, err, _ = git(repo, ["switch", "--track", branch, "--"])
    else:
        _, err, _ = git(repo, ["switch", branch, "--"])
    return {"said": err.strip()}


def op_delete_branch(m):
    repo = repository(m)
    branch = ref_name(m.get("branch"))
    if m.get("remote"):
        if "/" not in branch:
            raise Failure("not a remote branch: " + branch)
        remote, name = branch.split("/", 1)
        remotes, _, _ = git(repo, ["remote"])
        if remote not in remotes.split():
            raise Failure("no remote " + remote)
        _, err, _ = git(repo, ["push", remote, "--delete", "--", name], timeout=NETWORK_TIMEOUT)
        return {"said": err.strip()}
    out, err, code = git(repo, ["branch", "-D" if m.get("force") else "-d", "--", branch], check=False)
    if code != 0:
        if "not fully merged" in err:
            return {"unmerged": True}
        said = [l for l in err.splitlines() if l.strip()]
        raise Failure(said[-1] if said else "git failed")
    return {"said": out.strip()}


def op_push(m):
    repo = repository(m)
    branch, _, code = git(repo, ["symbolic-ref", "--short", "-q", "HEAD"], check=False)
    if code != 0:
        raise Failure("no branch is checked out")
    branch = branch.strip()
    upstream, _, code = git(repo, ["rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{u}"], check=False)
    if code == 0:
        _, err, _ = git(repo, ["push"], timeout=NETWORK_TIMEOUT)
    else:
        remotes, _, _ = git(repo, ["remote"])
        remotes = remotes.split()
        if not remotes:
            raise Failure("the repository has no remote")
        remote = "origin" if "origin" in remotes else remotes[0]
        _, err, _ = git(repo, ["push", "--set-upstream", remote, "--", branch], timeout=NETWORK_TIMEOUT)
    return {"said": err.strip()}


def op_pull(m):
    repo = repository(m)
    out, err, _ = git(repo, ["pull", "--no-edit"], timeout=NETWORK_TIMEOUT)
    return {"said": (out + err).strip()}


def op_fetch(m):
    repo = repository(m)
    _, err, _ = git(repo, ["fetch", "--all", "--prune"], timeout=NETWORK_TIMEOUT)
    return {"said": err.strip()}


# ---------------------------------------------------------------- sessions

class Sessions:
    """The files agent sessions in terminals read or changed: Claude Code's
    transcripts in ~/.claude/projects and Codex's in ~/.codex/sessions."""

    def __init__(self):
        self.lock = threading.Lock()
        self.offsets = {}  # transcript -> bytes read
        self.files = {}  # path -> {"path", "kind", "time", "terminal"}
        self.watched = []  # [(terminal, transcript, cwd)]
        self.sent = None

    def watch(self, terminals):
        watched = []
        for t in terminals if isinstance(terminals, list) else []:
            if not isinstance(t, dict):
                continue
            program = str(t.get("program") or "").lower()
            folder = t.get("dir")
            if not isinstance(folder, str) or not os.path.isabs(folder):
                continue
            name = t.get("name") or t.get("id") or ""
            if "claude" in program:
                transcript = self.claude_transcript(folder)
            elif "codex" in program:
                transcript = self.codex_transcript(folder)
            else:
                continue
            if transcript:
                watched.append((str(name), transcript, folder))
        with self.lock:
            self.watched = watched
        self.read()

    @staticmethod
    def claude_transcript(folder):
        base = os.path.join(os.path.expanduser("~"), ".claude", "projects", re.sub(r"[^A-Za-z0-9]", "-", folder))
        try:
            names = [os.path.join(base, n) for n in os.listdir(base) if n.endswith(".jsonl")]
        except OSError:
            return None
        return max(names, key=os.path.getmtime) if names else None

    @staticmethod
    def codex_transcript(folder):
        base = os.path.join(os.path.expanduser("~"), ".codex", "sessions")
        newest = None
        try:
            days = sorted((os.path.join(dp, f) for dp, _, fs in os.walk(base) for f in fs if f.endswith(".jsonl")), key=os.path.getmtime, reverse=True)
        except OSError:
            return None
        for path in days[:30]:
            try:
                with open(path, "r", encoding="utf-8", errors="replace") as f:
                    first = json.loads(f.readline() or "{}")
            except (OSError, ValueError):
                continue
            payload = first.get("payload") if isinstance(first, dict) else None
            if isinstance(payload, dict) and payload.get("cwd") == folder:
                newest = path
                break
        return newest

    def add(self, path, kind, terminal, cwd):
        if not isinstance(path, str) or not path:
            return
        if not os.path.isabs(path):
            path = os.path.join(cwd, path)
        path = os.path.normpath(path)
        old = self.files.get(path)
        # A change outweighs a read.
        if old and old["kind"] == "changed":
            kind = "changed"
        self.files[path] = {"path": path, "kind": kind, "time": time.time(), "terminal": terminal}

    def read(self):
        with self.lock:
            for terminal, transcript, cwd in self.watched:
                start = self.offsets.get(transcript, 0)
                try:
                    with open(transcript, "rb") as f:
                        f.seek(start)
                        data = f.read(16 * 1024 * 1024)
                except OSError:
                    continue
                end = data.rfind(b"\n")
                if end < 0:
                    continue
                self.offsets[transcript] = start + end + 1
                for raw in data[: end + 1].splitlines():
                    self.parse(raw, terminal, cwd)
            files = sorted(self.files.values(), key=lambda f: -f["time"])[:300]
            payload = [{k: f[k] for k in ("path", "kind", "terminal")} for f in files]
            if payload != self.sent:
                self.sent = payload
                send({"event": "session-files", "files": payload})

    def parse(self, raw, terminal, cwd):
        if b"file_path" not in raw and b"notebook_path" not in raw and b"*** " not in raw:
            return
        try:
            entry = json.loads(raw)
        except ValueError:
            return
        message = entry.get("message") if isinstance(entry, dict) else None
        content = message.get("content") if isinstance(message, dict) else None
        if isinstance(content, list):
            for part in content:
                if not isinstance(part, dict) or part.get("type") != "tool_use":
                    continue
                tool = part.get("name")
                given = part.get("input") or {}
                path = given.get("file_path") or given.get("notebook_path")
                if tool in ("Read",):
                    self.add(path, "read", terminal, cwd)
                elif tool in ("Write", "Edit", "MultiEdit", "NotebookEdit"):
                    self.add(path, "changed", terminal, cwd)
            return
        # Codex: a patch names the files it adds, updates and deletes.
        text = raw.decode("utf-8", errors="replace")
        for found in re.finditer(r"\*\*\* (?:Add|Update) File: ([^\\\n\"]+)", text):
            self.add(found.group(1).strip(), "changed", terminal, cwd)

    def loop(self):
        while True:
            time.sleep(2)
            try:
                self.read()
            except Exception as e:  # keep watching
                sys.stderr.write("sessions: %s\n" % e)


sessions = Sessions()


def op_sessions(m):
    sessions.watch(m.get("terminals"))
    return {"watching": len(sessions.watched)}


def op_forget_session_file(m):
    path = absolute(m.get("path"))
    with sessions.lock:
        sessions.files.pop(path, None)
    sessions.read()
    return {}


OPS = {
    "list": op_list, "read": op_read, "write": op_write, "stat": op_stat, "search": op_search,
    "repo": op_repo, "refs": op_refs, "log": op_log, "commit": op_commit, "diff": op_diff,
    "checkout": op_checkout, "deleteBranch": op_delete_branch, "push": op_push, "pull": op_pull, "fetch": op_fetch,
    "sessions": op_sessions, "forgetSessionFile": op_forget_session_file,
}


def handle(m):
    ident = m.get("id")
    op = OPS.get(m.get("op"))
    try:
        if op is None:
            raise Failure("unknown request %r" % (m.get("op"),))
        send({"id": ident, "ok": True, "result": op(m)})
    except Failure as e:
        send({"id": ident, "ok": False, "error": str(e)})
    except Exception as e:  # a fault here must not end the backend
        send({"id": ident, "ok": False, "error": "%s: %s" % (type(e).__name__, e)})


def main():
    threading.Thread(target=sessions.loop, daemon=True).start()
    running = []
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            message = json.loads(line)
        except ValueError:
            continue
        if not isinstance(message, dict) or "panesmith" in message:
            continue
        worker = threading.Thread(target=handle, args=(message,), daemon=True)
        worker.start()
        running = [w for w in running if w.is_alive()] + [worker]
    # The input ended: the answers of what still runs go out first.
    for worker in running:
        worker.join(timeout=10)


if __name__ == "__main__":
    main()
