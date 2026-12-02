"""Git of the cockpit: the repositories of the agent sessions in the window's layout, as tabs.

The Git part shows repositories as tabs: the graph of commits, branches, worktrees, stashes, WIP, a commit's details
and a file's diff. Reading runs `run_git` without a shell, only with subcommands of `READ_ONLY` (limit
`GIT_TIMEOUT_S`). Local actions of the window read only with `READ_ONLY` too and write only with `WRITE`: `checkout`,
`stash push`, `stash apply`, the check `check-ref-format` of a name and `branch -d|-D` (limit `WRITE_TIMEOUT_S`).
Network commands are `fetch --all --prune`, `push`, deleting a remote branch (`push
--force-with-lease=<ref>:<sha> <remote> --delete`) and a fast-forward pull only (the tab's current branch `pull
--ff-only --no-rebase <remote> <merge>`, another branch `fetch <remote> <merge>:refs/heads/<branch>`): they run
directly, without a terminal, in a thread of their own (`act_net`) and a process group of their own; the limit and
the end of `serve` end the whole group. `branch`, `fetch`, `push`, `pull` and `config --get core.sshCommand` pass only
in the shapes of `SHAPES`; another shape, `reset`, `stash pop` and `stash drop` `run_git` never runs.
Tabs come from the roots of the Files part (`session:` and `added:`) and from the repositories opened with “+”. The
opened repositories, the active tab, the ratio of the splitter and the layout of the window are kept in `git.json`
in the window's folder (`{"repos": [paths], "active"?: path, "split"?: number, "layout"?: {"refs": int, "graph":
int, "side": bool}}`); only `Git` reads and writes it.

`Git.serve` runs in a thread of its own: it waits for messages of `post` and watches the active tab (`tick`, every
`WATCH_S` and `STATUS_S`). It sends `git_state` only when it differs from the last one sent for that tab. `send` is
called from the `Git` thread and the main thread, so it is under a lock.

Protocol: one JSON message per line. `repo` is a tab's `id` (the toplevel path of the repository), `ref` the SHA of a
commit or stash, or `WIP`. `time` is Unix time in seconds.

From the window:
- `git_tabs`: answers `git_tabs`;
- `git_open` (`repo`, `limit`): `limit` is 300 to 1500, a multiple of 300; keeps the active tab, answers `git_state`;
- `git_commit` (`repo`, `ref`): answers `git_commit`;
- `git_diff` (`repo`, `ref`, `path`): `path` is in the list of files the backend computes for `ref`; answers
  `git_diff`;
- `git_add_repo` (`path`): an absolute folder in a git work tree; answers `git_add_repo` and with `added` also
  `git_tabs`;
- `git_close_repo` (`repo`): only an `opened` tab; answers `git_tabs`;
- `git_split` (`split`: `null` or a number from 0.15 to 0.85): keeps the ratio of the splitter; no answer when valid;
- `git_layout` (`refs`: an integer from 60 to 400, `graph`: an integer from 40 to 600, `side`: `bool`, `true` is a
  folded left bar): keeps the layout of the graph; no answer when valid;
- actions, each answers `git_action`: `git_checkout` (`repo`, `kind` `local`|`remote`, `name`), `git_stash_checkout`
  (the same fields), `git_stash` (`repo`), `git_apply_stash` (`repo`, `sha`), `git_fetch` (`repo`), `git_push`
  (`repo`, `name`, `mode` `push`|`upstream`|`lease`, `confirmed`), `git_pull` (`repo`, `name`), `git_delete_branch`
  (`repo`, `kind` `local`|`remote`, `name`, `force`, `confirmed`). A message whose `repo` is no string is a
  `git_error`. An action is refused while another runs. Checkout, stash, apply and a local delete run in the same
  thread; when they wrote, a full `git_state` follows. Fetch, push, pull and deleting a remote branch run in a
  thread of their own; `git_action` comes after they end, then a full `git_state` of the tab while it is open. A
  delete refuses a protected branch and a branch checked out in a worktree. A pull checks only its input (an unknown
  branch, a branch without an upstream on a remote); git decides the rest and the window shows its error.

To the window:
- `git_tabs` (`tabs`: a list of `id`, `label`, `path`, `source` `session`|`added`|`opened`, `closable`; `active`,
  `split`, `layout` (`{refs, graph, side}`): the kept values or `null`; `ready`: `false` until `Git` got the first
  roots);
- `git_state` (`repo`, `limit`, `more`, `head` `{sha, branch}`, `wip`, `worktrees`, `local`, `remote`, `tags`,
  `stashes`, `commits`); `tags` is a list of `{name, sha}` of the tags whose `sha` (the commit the tag points to) is
  in `commits`; `head.sha` is `null` in a repository without a commit and `head.branch` with a detached HEAD; an item
  of `local` has `push_remote` (the remote of a push, or `null`) and `push_mode` (the allowed modes: `push`,
  `upstream`, `lease`); `pull` is `true` when the branch has an upstream on a remote (not a local branch) that is not
  `gone`; then `pull_remote` and `pull_merge` (e.g. `refs/heads/main`) are the remote and merge ref of the upstream,
  else `null`;
- `git_commit` (`repo`, `ref`, `kind` `commit`|`stash`|`wip`, `sha`, `subject`, `body`, `author`, `email`, `date`,
  `parents`, `path`, `files`, `truncated`); `files` is a list of `path`, `old_path`, `status`
  `A`|`M`|`D`|`R`|`T`|`U`|`?`, `added`, `deleted`, `binary`; for `wip` `subject`, `body`, `author`, `email` and `date`
  are `null` and `path` is the worktree;
- `git_diff` (`repo`, `ref`, `path`, `old_path`, `status`, `binary`, `text` from its first `@@` line, `truncated`);
- `git_add_repo` (`status` `added`|`exists`|`error`, with `error`);
- `git_action` (`repo`, `action`, `ok`, `message`, `command`, `offer`): `offer` is `stash_checkout`, `force_delete` or
  `null`; the `message` of a network action is its last `MAX_ERROR_LINES` lines of git's output at most;
- `git_error` (`error`, optionally `repo`): an error of Git; only an error with `repo` goes away with the next
  successful `git_state` of that tab.

From the main thread (`post`): `("message", a window's message)` and `("roots", [...])`; `None` ends the thread. The
thread of a network action sends its result to itself through `post` (`("done", ...)`).
"""

import fcntl
import json
import math
import os
import queue
import re
import signal
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

MESSAGE_TYPES = ("git_tabs", "git_open", "git_commit", "git_diff", "git_add_repo", "git_close_repo", "git_split",
                 "git_layout", "git_checkout", "git_stash_checkout", "git_stash", "git_apply_stash", "git_fetch", "git_push",
                 "git_pull", "git_delete_branch")
READ_ONLY = ("rev-parse", "log", "for-each-ref", "worktree list", "stash list", "status", "show", "diff", "diff-tree",
             "cat-file", "remote", "config")
WRITE = ("checkout", "stash push", "stash apply", "check-ref-format", "branch", "fetch", "push", "pull")
NETWORK = ("fetch", "push", "pull")
NETWORK_ENV = ("SSH_AUTH_SOCK", "DBUS_SESSION_BUS_ADDRESS", "XDG_RUNTIME_DIR")
DEFAULT_PATH = "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin"
DEFAULT_LIMIT = 300
MAX_LIMIT = 1500
MAX_FILES = 2000
MAX_DIFF = 512 * 1024
MAX_MESSAGE = 1_000_000
MAX_BODY = 100_000
GIT_TIMEOUT_S = 10.0
WRITE_TIMEOUT_S = 120.0
MAX_ERROR_LINES = 20
WATCH_S = 1.0
STATUS_S = 3.0
SPLIT_MIN = 0.15
SPLIT_MAX = 0.85
REFS_MIN, REFS_MAX = 60, 400
GRAPH_MIN, GRAPH_MAX = 40, 600
EMPTY_TREE = {40: "4b825dc642cb6eb9a060e54bf8d69288fbee4904",
              64: "6ef19b41225c5369f1c104d45d8d85efa9b057b53b14b4b9b426cc0ca6cad8b3"}
SHA = re.compile(r"[0-9a-fA-F]{40}|[0-9a-fA-F]{64}")
HEAD_REF = re.compile(r"refs/heads/[^\s:?*\[\\^~\x00-\x1f\x7f]+")
LEASE_DELETE = re.compile(rf"--force-with-lease=(?P<ref>{HEAD_REF.pattern}):(?:[0-9a-f]{{40}}|[0-9a-f]{{64}})")
PROTECTED = re.compile(r"main|master|release/.*", re.DOTALL)
ZERO = re.compile(r"0+")
SEP = "\x1f"
NOT_A_REPO = ("not a git repository", "must be run in a work tree")
LOG_FORMAT = SEP.join(["%H", "%P", "%an", "%at", "%s"])
STATUS_LETTERS = {"A": "A", "M": "M", "D": "D", "R": "R", "T": "T", "U": "U"}


class GitError(Exception):
    """An error the window shows the user; `repo` is the tab it is about."""

    def __init__(self, text, repo=None):
        super().__init__(text)
        self.repo = repo


def valid_split(value):
    """The ratio of the splitter: a number (not a `bool`) from `SPLIT_MIN` to `SPLIT_MAX`."""
    return type(value) in (int, float) and math.isfinite(value) and SPLIT_MIN <= value <= SPLIT_MAX


def valid_layout(value):
    """The layout of the window: `refs` and `graph` are `int` (not `bool`) within the column limits, `side` a `bool`."""
    return (isinstance(value, dict) and set(value) == {"refs", "graph", "side"}
            and type(value["refs"]) is int and REFS_MIN <= value["refs"] <= REFS_MAX
            and type(value["graph"]) is int and GRAPH_MIN <= value["graph"] <= GRAPH_MAX
            and type(value["side"]) is bool)


def tags_of(tags, commits):
    """The tags whose `sha` is among `commits`."""
    shas = {commit["sha"] for commit in commits}
    return [tag for tag in tags if tag["sha"] in shas]


def valid_limit(value):
    return type(value) is int and DEFAULT_LIMIT <= value <= MAX_LIMIT and value % DEFAULT_LIMIT == 0


def same_path(first, second):
    return os.path.realpath(first) == os.path.realpath(second)


def atomic_write(target, data):
    """Writes `data` through a temporary file in the target's folder and `os.replace`; on an error it goes."""
    directory, name = os.path.split(target)
    descriptor, temp = tempfile.mkstemp(prefix=f".{name}.", suffix=".tmp", dir=directory)
    try:
        with os.fdopen(descriptor, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
            os.fchmod(handle.fileno(), 0o644)
        os.replace(temp, target)
    except BaseException:
        try:
            os.unlink(temp)
        except FileNotFoundError:
            pass
        raise


def size_of(message):
    return len(json.dumps(message, ensure_ascii=False).encode("utf-8"))


def text_of(data):
    return data.decode("utf-8", "replace")


def parse_status(data):
    """`{oid, head, entries}` from `git status --porcelain=v2 --branch -z`; `entries` is a list of `(kind, XY, path)`,
    kind `1`, `2` (rename), `u` (conflict) or `?`. Ignored files are left out."""
    records = text_of(data).split("\0")
    result = {"oid": None, "head": None, "entries": []}
    index = 0
    while index < len(records):
        record = records[index]
        index += 1
        if record.startswith("# branch.oid "):
            oid = record[len("# branch.oid "):]
            result["oid"] = None if oid == "(initial)" else oid
        elif record.startswith("# branch.head "):
            head = record[len("# branch.head "):]
            result["head"] = None if head == "(detached)" else head
        elif record.startswith("1 "):
            fields = record.split(" ", 8)
            result["entries"].append(("1", fields[1], fields[8]))
        elif record.startswith("2 "):
            fields = record.split(" ", 9)
            result["entries"].append(("2", fields[1], fields[9]))
            index += 1  # the original path
        elif record.startswith("u "):
            fields = record.split(" ", 10)
            result["entries"].append(("u", fields[1], fields[10]))
        elif record.startswith("? "):
            result["entries"].append(("?", "??", record[2:]))
    return result


def parse_worktrees(text):
    """A list of `{path, sha, branch, main}` from `git worktree list --porcelain` without `prunable` and `bare`."""
    found = []
    for index, block in enumerate(text.strip().split("\n\n")):
        item = {"path": None, "sha": None, "branch": None, "main": index == 0, "skip": False}
        for line in block.split("\n"):
            key, _, value = line.partition(" ")
            if key == "worktree":
                item["path"] = value
            elif key == "HEAD" and not ZERO.fullmatch(value):
                item["sha"] = value
            elif key == "branch":
                item["branch"] = value[len("refs/heads/"):] if value.startswith("refs/heads/") else value
            elif key in ("prunable", "bare"):
                item["skip"] = True
        if item["path"] and not item["skip"]:
            found.append({name: item[name] for name in ("path", "sha", "branch", "main")})
    return found


def parse_track(track):
    """`(ahead, behind, gone)` from `%(upstream:track)`: `[ahead 1, behind 2]`, `[gone]` or empty."""
    ahead = re.search(r"ahead (\d+)", track)
    behind = re.search(r"behind (\d+)", track)
    return int(ahead.group(1)) if ahead else 0, int(behind.group(1)) if behind else 0, "gone" in track


def parse_changes(data):
    """A list of `{path, old_path, status, added, deleted, binary}` from `git diff --raw --numstat -z -M`. The `--raw`
    records come first (starting with `:`), then `--numstat` (`added<TAB>deleted<TAB>path`; for a rename the path is
    empty and the old and new follow)."""
    tokens = text_of(data).split("\0")
    files, numstat, index = [], [], 0
    while index < len(tokens):
        token = tokens[index]
        index += 1
        if token.startswith(":"):
            status = token.split(" ")[-1][:1]
            old = None
            if status in ("R", "C"):
                old, path = tokens[index], tokens[index + 1]
                index += 2
            else:
                path = tokens[index]
                index += 1
            files.append({"path": path, "old_path": old if status == "R" else None,
                          "status": STATUS_LETTERS.get(status, "M"), "added": None, "deleted": None, "binary": False})
        elif token:
            added, deleted, path = token.split("\t", 2)
            if path == "":
                path = tokens[index + 1]
                index += 2
            numstat.append((path, added, deleted))
    counts = {path: (added, deleted) for path, added, deleted in numstat}
    for item in files:
        added, deleted = counts.get(item["path"], (None, None))
        if added == "-":
            item["binary"] = True
        elif added is not None:
            item["added"], item["deleted"] = int(added), int(deleted)
    return files


def diff_text(data):
    """The diff from its first `@@` line (without headers); empty when there is no hunk."""
    text = text_of(data)
    if text.startswith("@@ "):
        return text
    at = text.find("\n@@ ")
    return text[at + 1:] if at >= 0 else ""


def cut_text(text, limit):
    """`(text, cut)`: at most `limit` bytes of UTF-8, cut at the end of a line."""
    data = text.encode("utf-8")
    if len(data) <= limit:
        return text, False
    cut = data[:limit].decode("utf-8", "ignore")
    newline = cut.rfind("\n")
    return (cut[:newline + 1] if newline >= 0 else cut), True


def is_protected(name):
    """A protected branch: `main`, `master` or `release/*`; a push to it needs a confirmation, it cannot be deleted."""
    return PROTECTED.fullmatch(name) is not None


def valid_remote(value):
    """A remote for a network command: a nonempty string, not starting with `-`, without `\\0`."""
    return isinstance(value, str) and value != "" and not value.startswith("-") and "\0" not in value


def head_ref_pair(value):
    """`refs/heads/N:refs/heads/N` (the same `N` on both sides)."""
    source, colon, target = value.partition(":")
    return colon == ":" and source == target and HEAD_REF.fullmatch(source) is not None


def push_shape(args):
    """Four shapes of a push: `<remote> <refspec>`, `-u <remote> <refspec>`, `--force-with-lease --force-if-includes
    <remote> <refspec>` and `--force-with-lease=refs/heads/N:<sha> <remote> --delete refs/heads/N` (same `N`, hex `sha`)."""
    rest = args[1:]
    if len(rest) == 2:
        return valid_remote(rest[0]) and head_ref_pair(rest[1])
    if len(rest) == 3 and rest[0] == "-u":
        return valid_remote(rest[1]) and head_ref_pair(rest[2])
    if len(rest) == 4 and rest[2] == "--delete":
        lease = LEASE_DELETE.fullmatch(rest[0])
        return lease is not None and lease["ref"] == rest[3] and valid_remote(rest[1])
    if len(rest) == 4 and rest[:2] == ["--force-with-lease", "--force-if-includes"]:
        return valid_remote(rest[2]) and head_ref_pair(rest[3])
    return False


def pull_shape(args):
    """The shape of a pull: `--ff-only --no-rebase <remote> refs/heads/N` (the current branch)."""
    return (len(args) == 5 and args[1:3] == ["--ff-only", "--no-rebase"] and valid_remote(args[3])
            and HEAD_REF.fullmatch(args[4]) is not None)


def fetch_shape(args):
    """Shapes of a fetch: `--all --prune` and `<remote> refs/heads/M:refs/heads/N` (moving a branch not checked out)."""
    if args == ["fetch", "--all", "--prune"]:
        return True
    if len(args) != 3 or not valid_remote(args[1]):
        return False
    source, colon, target = args[2].partition(":")
    return colon == ":" and HEAD_REF.fullmatch(source) is not None and HEAD_REF.fullmatch(target) is not None


# Subcommands that allow only these shapes; `remote` only without arguments.
SHAPES = {
    "remote": lambda args: len(args) == 1,
    "config": lambda args: args == ["config", "--get", "core.sshCommand"],
    "branch": lambda args: len(args) == 4 and args[1] in ("-d", "-D") and args[2] == "--end-of-options" and args[3] != "",
    "fetch": fetch_shape,
    "push": push_shape,
    "pull": pull_shape,
}


def tail_text(message, output):
    """The last `MAX_ERROR_LINES` lines at most of stderr and stdout (a network command writes mostly to stderr)."""
    lines = [line for line in (message + "\n" + text_of(output)).splitlines() if line.strip()]
    return "\n".join(lines[-MAX_ERROR_LINES:])


def error_text(message, output=b""):
    """The text of a git error for the toast: stderr, else stdout; at most `MAX_ERROR_LINES` lines."""
    text = message.strip() or text_of(output).strip()
    lines = text.splitlines()
    return "\n".join(lines[:MAX_ERROR_LINES]) if lines else "git failed without a message"


def tab_labels(paths):
    """A tab is named by the last part of its path; when names clash, `<parent>/<name>`."""
    names = [os.path.basename(path.rstrip("/")) or path for path in paths]
    labels = []
    for path, name in zip(paths, names):
        if names.count(name) > 1:
            parent = os.path.basename(os.path.dirname(path.rstrip("/")))
            name = f"{parent}/{name}" if parent else name
        labels.append(name)
    return labels


class Git:
    def __init__(self, store, send, env=None, clock=time.monotonic):
        self.store = Path(store)  # `git.json` in the window's folder
        self.send = send
        self.clock = clock
        self.env = {"HOME": os.path.expanduser("~"), "PATH": DEFAULT_PATH, **(env or {}),
                    "GIT_TERMINAL_PROMPT": "0", "GIT_OPTIONAL_LOCKS": "0", "GIT_PAGER": "cat", "LC_ALL": "C"}
        self.timeout = GIT_TIMEOUT_S
        self.write_timeout = WRITE_TIMEOUT_S
        self.watch_s = WATCH_S
        self.status_s = STATUS_S
        self.roots = None  # `[{id, path, missing}]` from `Files`; `None` until the first message
        self.repos, self.active, self.split, self.layout = [], None, None, None  # the kept settings
        self.startup_errors = []
        self.tabs = []
        self.last_tabs = None  # the last `git_tabs` sent
        self.watched = None  # the state of the watched (active) tab
        self.limits = {}  # tab `id` -> its last `limit`
        self.last_sent = {}  # tab `id` -> the last `git_state` sent
        self.errors = {}  # tab `id` -> the last error text of watching
        self.root_errors = {}  # root path -> the last error text finding its toplevel
        self.toplevels = {}  # root path -> the toplevel of the last successful try
        self.operation = False  # `True` while a network action runs
        self.wrote = False  # `True` when an action wrote (then `git_state` follows)
        self.inbox = queue.Queue()
        self.net_lock = threading.Lock()  # guards `net_process` and `closing`
        self.net_process = None  # the running network git
        self.closing = False  # `True` after `serve` ended: no network git starts any more

    # --- running git ---

    def run_git(self, args, cwd, limit=None, ok=(0,), result=False):
        """`(stdout as bytes, cut)`. Runs `git <args>` without a shell in `cwd`; the subcommand must be in `READ_ONLY`
        or `WRITE` and its shape in `SHAPES`. `limit` is the most bytes of stdout (then the process ends), `ok` the exit
        codes of success. A write has the limit `write_timeout`. A network command (`NETWORK`) runs in a process group
        of its own and its limit ends the whole group. With `result` it returns `(code, stdout, stderr)` and raises no
        error for a bad code."""
        sub = args[0]
        if sub in ("worktree", "stash"):
            sub = f"{sub} {args[1]}"
        if sub not in READ_ONLY and sub not in WRITE or sub in SHAPES and not SHAPES[sub](args):
            raise GitError(f"git {' '.join(args) if sub in SHAPES else sub} is not allowed")
        timeout = self.write_timeout if sub in WRITE else self.timeout
        if not os.path.isdir(cwd):
            raise GitError(f"{cwd} does not exist")
        network = sub in NETWORK
        env = self.network_env(cwd) if network else self.env
        command = ["git", "--no-pager", "-c", "core.fsmonitor=false", "-c", "core.quotepath=false", *args]
        timed_out = threading.Event()
        with tempfile.TemporaryFile() as errors:
            try:
                with self.net_lock:
                    if network and self.closing:
                        raise GitError("The backend is stopping.")
                    process = subprocess.Popen(command, cwd=cwd, env=env, stdin=subprocess.DEVNULL,
                                               stdout=subprocess.PIPE, stderr=errors, start_new_session=network)
                    if network:
                        self.net_process = process
            except FileNotFoundError as error:
                raise GitError("git is not installed or is not in PATH") from error
            except OSError as error:
                raise GitError(f"cannot start git: {error.strerror or error}") from error

            def expire():
                timed_out.set()
                try:
                    if network:
                        os.killpg(process.pid, signal.SIGKILL)  # git and `ssh`, helpers and hooks
                    else:
                        process.kill()
                except ProcessLookupError:
                    pass

            timer = threading.Timer(timeout, expire)
            timer.start()
            try:
                data = process.stdout.read() if limit is None else process.stdout.read(limit + 1)
                cut = limit is not None and len(data) > limit
                if cut:
                    process.kill()
                    data = data[:limit]
                code = process.wait()
            finally:
                timer.cancel()
                process.stdout.close()
                with self.net_lock:
                    if self.net_process is process:
                        self.net_process = None
            if timed_out.is_set():
                raise GitError(f"git {sub} did not finish within {timeout:g} s")
            errors.seek(0)
            message = text_of(errors.read()).strip()
        if result:
            return code, data, message
        if code not in ok and not cut:
            raise GitError(f"git {sub} failed: {message.splitlines()[0] if message else f'exit code {code}'}")
        return data, cut

    def stop_net(self):
        """The end of the backend: ends the process group of a running network git and allows no other."""
        with self.net_lock:
            self.closing = True
            if self.net_process is not None:
                try:
                    os.killpg(self.net_process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass

    def network_env(self, cwd):
        """The environment of a network command: `self.env` with `NETWORK_ENV` from the backend's environment;
        `GIT_SSH_COMMAND` with `BatchMode` only when the environment has none and the repository no `core.sshCommand`."""
        env = dict(self.env)
        for name in NETWORK_ENV:
            if name in os.environ:
                env[name] = os.environ[name]
        if "GIT_SSH_COMMAND" in os.environ:
            env["GIT_SSH_COMMAND"] = os.environ["GIT_SSH_COMMAND"]
        elif not self.git_text(cwd, "config", "--get", "core.sshCommand", ok=(0, 1)).strip():
            env["GIT_SSH_COMMAND"] = "ssh -o BatchMode=yes"
        return env

    def git(self, cwd, *args, **options):
        return self.run_git(list(args), cwd, **options)[0]

    def git_text(self, cwd, *args, **options):
        return text_of(self.git(cwd, *args, **options))

    # --- kept settings ---

    def read_store(self):
        """`(repos, active, split, layout)` from the kept settings; a missing file gives defaults, an invalid one a `GitError`."""
        path = self.store
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return [], None, None, None
        except (OSError, ValueError) as error:
            raise GitError(f"cannot read {path}: {error}; fix or delete the file") from error
        repos, active, split, layout = data.get("repos") if isinstance(data, dict) else None, None, None, None
        if isinstance(data, dict):
            active, split, layout = data.get("active"), data.get("split"), data.get("layout")
        valid = (isinstance(repos, list) and all(isinstance(item, str) and os.path.isabs(item) for item in repos)
                 and (active is None or (isinstance(active, str) and os.path.isabs(active)))
                 and (split is None or valid_split(split)) and (layout is None or valid_layout(layout)))
        if not valid:
            raise GitError(f"{path} must contain {{\"repos\": [absolute paths], \"active\"?: absolute path, "
                           f"\"split\"?: number from {SPLIT_MIN} to {SPLIT_MAX}, \"layout\"?: {{\"refs\": integer from {REFS_MIN} to "
                           f"{REFS_MAX}, \"graph\": integer from {GRAPH_MIN} to {GRAPH_MAX}, \"side\": boolean}}}}; "
                           "fix or delete the file")
        return list(dict.fromkeys(repos)), active, split, layout

    def start(self):
        try:
            self.repos, self.active, self.split, self.layout = self.read_store()
        except GitError as error:
            self.startup_errors.append(str(error))

    def update_store(self, change):
        """Under a lock of the settings' folder reads them again, calls `change(repos, active, split, layout)` (which
        returns the new four, or `None` for no write) and writes the whole object atomically."""
        directory = self.store.parent
        directory.mkdir(parents=True, exist_ok=True)
        descriptor = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX)
            fresh = self.read_store()
            changed = change(*fresh)
            if changed is None:
                self.repos, self.active, self.split, self.layout = fresh
                return False
            repos, active, split, layout = changed
            data = {"repos": repos}
            if active is not None:
                data["active"] = active
            if split is not None:
                data["split"] = split
            if layout is not None:
                data["layout"] = layout
            try:
                atomic_write(str(self.store), (json.dumps(data, ensure_ascii=False, indent=2) + "\n").encode("utf-8"))
            except OSError as error:
                raise GitError(f"cannot write {self.store}: {error.strerror or error}") from error
            self.repos, self.active, self.split, self.layout = repos, active, split, layout
            return True
        finally:
            os.close(descriptor)

    # --- tabs ---

    def error(self, text, repo=None):
        print(f"error: git: {text}", file=sys.stderr)
        message = {"type": "git_error", "error": text}
        if repo is not None:
            message["repo"] = repo
        self.send(message)

    def toplevel(self, path):
        """The toplevel of the git work tree `path` is in; `None` when it is in none."""
        try:
            top = self.git_text(path, "rev-parse", "--show-toplevel").strip()
        except GitError as error:
            if any(text in str(error) for text in NOT_A_REPO):
                return None
            raise
        return os.path.realpath(top) if top else None

    def compute_tabs(self):
        """Tabs in this order: the session roots, the added roots, the repositories opened with “+”; the same toplevel
        is one tab with the `source` of its first source."""
        sources = []
        for prefix, source in (("session:", "session"), ("added:", "added")):
            for root in self.roots or []:
                if root["id"].startswith(prefix) and not root["missing"]:
                    sources.append((root["path"], source))
        sources.extend((path, "opened") for path in self.repos)
        found = {}
        for path, source in sources:
            if not os.path.isdir(path):
                continue
            try:
                top = self.toplevel(path)
            except GitError as error:
                # A git error (not “no repository”) does not hide the tab: the toplevel of the last success stays.
                top = self.toplevels.get(path)
                if self.root_errors.get(path) != str(error):
                    self.root_errors[path] = str(error)
                    self.error(f"{path}: {error}")
            else:
                self.root_errors.pop(path, None)
                self.toplevels[path] = top
            if top is not None and top not in found:
                found[top] = source
        labels = tab_labels(list(found))
        return [{"id": top, "label": label, "path": top, "source": source, "closable": source == "opened"}
                for (top, source), label in zip(found.items(), labels)]

    def effective_active(self):
        ids = [tab["id"] for tab in self.tabs]
        if self.active in ids:
            return self.active
        return ids[0] if ids else None

    def tabs_message(self):
        return {"type": "git_tabs", "tabs": self.tabs, "active": self.effective_active(), "split": self.split,
                "layout": self.layout, "ready": self.roots is not None}

    def send_tabs(self, force=False):
        message = self.tabs_message()
        if force or message != self.last_tabs:
            self.last_tabs = message
            self.send(message)

    def tab(self, repo):
        for tab in self.tabs:
            if tab["id"] == repo:
                return tab
        raise GitError(f"unknown repository {repo!r}")

    def refresh_tabs(self):
        """Computes the tabs again after the sources changed. A watched tab that went is replaced by the first: sends
        `git_tabs` and the `git_state` of the new one."""
        self.tabs = self.compute_tabs()
        previous = self.watched["repo"] if self.watched else None
        ids = [tab["id"] for tab in self.tabs]
        for repo in [repo for repo in self.last_sent if repo not in ids]:
            self.last_sent.pop(repo, None)
            self.errors.pop(repo, None)
        self.send_tabs()
        if previous is not None and previous not in ids:
            self.watched = None
            replacement = self.effective_active()
            if replacement is not None:
                try:
                    self.open_repo(replacement, self.limits.get(replacement, DEFAULT_LIMIT), save=False)
                except GitError as error:
                    self.error(str(error), replacement)

    def set_roots(self, roots):
        self.roots = roots
        self.refresh_tabs()

    # --- the state of a tab ---

    def read_status(self, cwd):
        return parse_status(self.git(cwd, "status", "--porcelain=v2", "--branch", "-z", "--untracked-files=all"))

    def list_worktrees(self, tab):
        return parse_worktrees(self.git_text(tab["path"], "worktree", "list", "--porcelain"))

    def list_refs(self, tab):
        fmt = SEP.join(["%(refname)", "%(objectname)", "%(upstream)", "%(upstream:track)", "%(upstream:remotename)",
                        "%(upstream:remoteref)", "%(*objectname)"])
        out = self.git_text(tab["path"], "for-each-ref", f"--format={fmt}", "refs/heads", "refs/remotes", "refs/tags")
        local, remote, tags, upstream_remotes = [], [], [], []
        for line in out.splitlines():
            ref, sha, upstream, track, upstream_remote, upstream_ref, target = line.split(SEP)
            if ref.startswith("refs/heads/"):
                ahead, behind, gone = parse_track(track)
                for prefix in ("refs/remotes/", "refs/heads/"):
                    if upstream.startswith(prefix):
                        upstream = upstream[len(prefix):]
                        break
                local.append({"name": ref[len("refs/heads/"):], "sha": sha, "upstream": upstream or None,
                              "ahead": ahead, "behind": behind, "gone": gone})
                upstream_remotes.append((upstream_remote, upstream_ref))
            elif ref.startswith("refs/remotes/"):
                name = ref[len("refs/remotes/"):]
                if name.endswith("/HEAD"):
                    continue
                remote.append({"name": name, "sha": sha, "remote": name.split("/", 1)[0]})
            elif ref.startswith("refs/tags/"):
                tags.append({"name": ref[len("refs/tags/"):], "sha": target or sha})
        remotes = sorted(self.git_text(tab["path"], "remote").split())
        for item, (upstream_remote, upstream_ref) in zip(local, upstream_remotes):
            item["push_remote"], item["push_mode"] = self.push_facts(item, upstream_remote, remotes)
            item["pull"], item["pull_remote"], item["pull_merge"] = self.pull_facts(item, upstream_remote, upstream_ref)
        return local, remote, tags

    @staticmethod
    def push_facts(item, upstream_remote, remotes):
        """`(remote, modes)` of a push of branch `item` to `<remote>/<name>`. The remote is the upstream's, else `origin`,
        else the only remote; an upstream that is a local branch (`upstream_remote` `.`) counts as no remote and no `-u`.
        Modes: `upstream` (`-u`, the branch has no upstream), `push`, `lease` (upstream `<remote>/<name>`, the branch
        diverged and is not protected)."""
        if upstream_remote and upstream_remote != ".":
            remote = upstream_remote
        elif "origin" in remotes:
            remote = "origin"
        else:
            remote = remotes[0] if len(remotes) == 1 else None
        if remote is None:
            return None, []
        if not item["upstream"]:
            return remote, ["upstream"]
        modes = ["push"]
        if (upstream_remote == remote and item["upstream"] == f"{remote}/{item['name']}" and item["ahead"]
                and item["behind"] and not is_protected(item["name"])):
            modes.append("lease")
        return remote, modes

    @staticmethod
    def pull_facts(item, upstream_remote, upstream_ref):
        """`(pull, remote, merge)`: a pull of the branch from its upstream `<remote> <merge>`. A branch without an
        upstream, with a `gone` upstream or a local upstream (`upstream_remote` `.`) has no pull."""
        if (item["upstream"] and not item["gone"] and valid_remote(upstream_remote) and upstream_remote != "."
                and HEAD_REF.fullmatch(upstream_ref) is not None):
            return True, upstream_remote, upstream_ref
        return False, None, None

    def list_stashes(self, tab):
        fmt = SEP.join(["%H", "%P", "%gd", "%gs", "%ct"])
        stashes = []
        for line in self.git_text(tab["path"], "stash", "list", f"--format={fmt}").splitlines():
            sha, parents, ref, message, seconds = line.split(SEP)
            stashes.append({"ref": ref, "sha": sha, "base": parents.split(" ")[0] if parents else None,
                            "message": message, "time": int(seconds)})
        return stashes

    def list_commits(self, tab, head, worktrees, limit):
        revisions = ["HEAD"] if head["sha"] else []
        revisions += [item["sha"] for item in worktrees if item["sha"] and item["sha"] != head["sha"]]
        out = self.git(tab["path"], "log", "--date-order", "--no-show-signature", f"-n{limit + 1}", "-z",
                       f"--format={LOG_FORMAT}", "--branches", "--remotes", "--end-of-options", *revisions, "--")
        commits = []
        for record in text_of(out).split("\0"):
            if not record:
                continue
            sha, parents, author, seconds, subject = record.split(SEP, 4)
            commits.append({"sha": sha, "parents": parents.split(" ") if parents else [], "author": author[:100],
                            "time": int(seconds), "subject": subject[:300]})
        return commits[:limit], len(commits) > limit

    def build_state(self, tab, limit, full=True, status=None):
        """The full `git_state` of a tab. `full` is `False` for a change of `wip`: the `changes` of the other worktrees
        stay from the last message. `changes` is `None` when `git status` of that worktree failed."""
        repo = tab["id"]
        status = status or self.read_status(tab["path"])
        wip = len(status["entries"])
        head = {"sha": status["oid"], "branch": status["head"]}
        previous = {item["path"]: item["changes"] for item in (self.last_sent.get(repo) or {}).get("worktrees", [])}
        worktrees = []
        for item in self.list_worktrees(tab):
            current = same_path(item["path"], tab["path"])
            if current:
                changes = wip
            elif full or item["path"] not in previous:
                try:
                    changes = len(self.read_status(item["path"])["entries"])
                except GitError as error:
                    print(f"error: git: {error}", file=sys.stderr)
                    changes = None
            else:
                changes = previous[item["path"]]
            worktrees.append({**item, "current": current, "changes": changes})
        local, remote, tags = self.list_refs(tab)
        commits, more = self.list_commits(tab, head, worktrees, limit)
        return {"type": "git_state", "repo": repo, "limit": limit, "more": more, "head": head, "wip": wip,
                "worktrees": worktrees, "local": local, "remote": remote, "tags": tags_of(tags, commits),
                "stashes": self.list_stashes(tab), "commits": commits}

    def fit_state(self, state):
        """Shortens `commits` when the message is over the window's limit, and keeps only `tags` with a SHA among them."""
        while size_of(state) > MAX_MESSAGE and state["commits"]:
            state["commits"] = state["commits"][:len(state["commits"]) // 2]
            state["more"] = True
        state["tags"] = tags_of(state["tags"], state["commits"])
        return state

    def watch_paths(self, tab):
        gitdir, common = self.git_text(tab["path"], "rev-parse", "--absolute-git-dir", "--git-common-dir").splitlines()
        return gitdir, os.path.normpath(os.path.join(tab["path"], common))

    @staticmethod
    def fingerprint(paths):
        """A fingerprint of the files whose change changes the state of a tab; runs no git."""
        gitdir, common = paths
        parts = []

        def add(path):
            try:
                info = os.stat(path)
            except OSError:
                parts.append((path, None, None))
            else:
                parts.append((path, info.st_mtime_ns, info.st_size))

        for path in (os.path.join(gitdir, "HEAD"), os.path.join(gitdir, "index"), os.path.join(common, "packed-refs"),
                     os.path.join(common, "worktrees")):
            add(path)
        for directory, names, files in os.walk(os.path.join(common, "refs")):
            names.sort()
            for name in sorted(files):
                add(os.path.join(directory, name))
        return parts

    def open_repo(self, repo, limit, save=True):
        """`git_open`: the active tab, a full `git_state`; from now on only it is watched."""
        tab = self.tab(repo)
        self.limits[repo] = limit
        paths = self.watch_paths(tab)
        fingerprint = self.fingerprint(paths)
        status = self.read_status(tab["path"])
        state = self.fit_state(self.build_state(tab, limit, status=status))
        self.watched = {"repo": repo, "paths": paths, "fingerprint": fingerprint, "wip": state["wip"],
                        "status_at": self.clock(), "retry_at": 0.0}
        self.errors.pop(repo, None)
        self.last_sent[repo] = state
        self.send(state)
        if save and self.active != repo:
            self.update_store(lambda repos, active, split, layout: (repos, repo, split, layout))

    # --- detail a diff ---

    def commit_ref(self, tab, ref):
        """`"WIP"` or the SHA of a commit in lowercase; another value is an error."""
        if ref == "WIP":
            return ref
        if not isinstance(ref, str) or not SHA.fullmatch(ref):
            raise GitError(f"invalid ref {ref!r}")
        ref = ref.lower()
        kind = self.git_text(tab["path"], "cat-file", "-t", "--end-of-options", ref).strip()
        if kind != "commit":
            raise GitError(f"{ref} is not a commit")
        return ref

    def empty_tree(self, tab, sha=None):
        if sha:
            return EMPTY_TREE[len(sha)]
        try:
            fmt = self.git_text(tab["path"], "rev-parse", "--show-object-format").strip()
        except GitError:
            fmt = "sha1"
        return EMPTY_TREE[64 if fmt == "sha256" else 40]

    def change_list(self, tab, ref):
        """`(source, files, cut, status)`: the source is `("diff", base, ref)` for a commit, or `("wip", base)`;
        `status` is the output of `git status` for WIP, else `None`."""
        options = ["--raw", "--numstat", "-z", "-M", "--no-ext-diff", "--no-textconv", "--no-color"]
        if ref == "WIP":
            head = self.read_status(tab["path"])
            base = head["oid"] or self.empty_tree(tab)
            tracked = parse_changes(self.git(tab["path"], "diff", *options, "--end-of-options", base, "--"))
            untracked = [{"path": path, "old_path": None, "status": "?", "added": None, "deleted": None, "binary": False}
                         for kind, _xy, path in head["entries"] if kind == "?"]
            conflicts = {path for kind, _xy, path in head["entries"] if kind == "u"}
            for item in tracked:
                if item["path"] in conflicts:
                    item["status"] = "U"
            files = tracked + untracked
            return ("wip", base), files[:MAX_FILES], len(files) > MAX_FILES, head
        info = self.commit_info(tab, ref)
        base = info["parents"][0] if info["parents"] else self.empty_tree(tab, ref)
        out = self.git(tab["path"], "diff-tree", "-r", *options, "--end-of-options", base, ref)
        files = parse_changes(out)
        return ("diff", base, ref), files[:MAX_FILES], len(files) > MAX_FILES, None

    def commit_info(self, tab, ref):
        fmt = SEP.join(["%H", "%P", "%an", "%ae", "%aI", "%s", "%b"])
        out = self.git_text(tab["path"], "show", "-s", f"--format={fmt}", "--end-of-options", ref)
        sha, parents, author, email, date, subject, body = out.split(SEP, 6)
        return {"sha": sha, "parents": parents.split(" ") if parents else [], "author": author, "email": email,
                "date": date, "subject": subject, "body": body.strip()[:MAX_BODY]}

    def commit_message(self, tab, ref):
        ref = self.commit_ref(tab, ref)
        source, files, truncated, head = self.change_list(tab, ref)
        message = {"type": "git_commit", "repo": tab["id"], "ref": ref}
        if ref == "WIP":
            message.update({"kind": "wip", "sha": head["oid"], "subject": None, "body": None, "author": None,
                            "email": None, "date": None, "parents": [], "path": tab["path"]})
        else:
            stash = any(item["sha"] == ref for item in self.list_stashes(tab))
            message.update({"kind": "stash" if stash else "commit", **self.commit_info(tab, ref), "path": None})
        message.update({"files": files, "truncated": truncated})
        while size_of(message) > MAX_MESSAGE and message["files"]:
            message["files"] = message["files"][:len(message["files"]) // 2]
            message["truncated"] = True
        return message

    def diff_message(self, tab, ref, path):
        if not isinstance(path, str):
            raise GitError("invalid window message: path must be a string")
        ref = self.commit_ref(tab, ref)
        source, files, _truncated, _head = self.change_list(tab, ref)
        item = next((entry for entry in files if entry["path"] == path), None)
        if item is None:
            raise GitError(f"{path} is not a changed file of {ref}")
        options = ["--no-ext-diff", "--no-textconv", "--no-color", "-M"]
        cap = MAX_DIFF + 8192
        if item["status"] == "?":
            data, cut = self.run_git(["diff", "--no-index", *options, "--", "/dev/null", path], tab["path"], limit=cap,
                                     ok=(0, 1))
        else:
            paths = [path] if item["old_path"] is None else [item["old_path"], path]
            revisions = source[1:]
            data, cut = self.run_git(["diff", *options, "--end-of-options", *revisions, "--", *paths], tab["path"],
                                     limit=cap)
        text = diff_text(data)
        binary = item["binary"] or (not text and not cut and (b"Binary files" in data or b"GIT binary patch" in data))
        text, shortened = ("", False) if binary else cut_text(text, MAX_DIFF)
        message = {"type": "git_diff", "repo": tab["id"], "ref": ref, "path": path, "old_path": item["old_path"],
                   "status": item["status"], "binary": binary, "text": text, "truncated": cut or shortened}
        while size_of(message) > MAX_MESSAGE and message["text"]:
            message["text"], _ = cut_text(message["text"], len(message["text"].encode("utf-8")) // 2)
            message["truncated"] = True
        return message

    # --- actions ---

    def reply(self, repo, action, ok, message, command=None, offer=None):
        """The answer `git_action`; an error goes to stderr too."""
        if not ok:
            print(f"error: git: {action}: {message}", file=sys.stderr)
        self.send({"type": "git_action", "repo": repo, "action": action, "ok": ok, "message": message,
                   "command": command, "offer": offer})

    def require_actionable(self, tab):
        if self.operation:
            raise GitError("Another action is still running.")

    def act(self, action, message, work):
        """A local action: `work(tab)` returns `(ok, text, command, offer)`. A full `git_state` follows a write."""
        repo = self.string(message, "repo")
        self.wrote = False
        tab = None
        try:
            tab = self.tab(repo)
            self.require_actionable(tab)
            outcome = work(tab)
        except GitError as error:
            self.reply(repo, action, False, str(error))
        else:
            self.reply(repo, action, *outcome)
        if self.wrote:
            try:
                self.resend_state(tab)
            except GitError as error:
                self.error(str(error), repo)

    def resend_state(self, tab):
        repo = tab["id"]
        limit = self.limits.get(repo, DEFAULT_LIMIT)
        if self.watched is None or self.watched["repo"] == repo:
            self.open_repo(repo, limit, save=False)
        else:
            state = self.fit_state(self.build_state(tab, limit))
            self.last_sent[repo] = state
            self.send(state)

    def write_git(self, tab, *args):
        """`(code, stdout, stderr)` of a command of `WRITE`; after a write the state of the tab is sent again."""
        if args[0] != "check-ref-format":
            self.wrote = True
        code, out, message = self.run_git(list(args), tab["path"], result=True)
        return code, out, message

    def branch_name(self, tab, name, refs):
        """A branch name that is in `refs` and passes `git check-ref-format --branch`."""
        if not isinstance(name, str) or name.startswith("-") or name not in refs:
            raise GitError(f"Branch {name!r} does not exist.")
        if self.write_git(tab, "check-ref-format", "--branch", name)[0] != 0:
            raise GitError(f"{name!r} is not a valid branch name.")
        return name

    def plan_checkout(self, tab, kind, name):
        """`(arguments of the checkout, branch name)`; `None` instead of the arguments when the branch is current
        already. An error of the input is a `GitError`."""
        local, remote, _tags = self.list_refs(tab)
        heads = [item["name"] for item in local]
        if kind == "local":
            name = self.branch_name(tab, name, heads)
            if self.read_status(tab["path"])["head"] == name:
                return None, name
            return ["checkout", name, "--"], name
        if kind != "remote":
            raise GitError(f"Unknown branch kind {kind!r}.")
        item = next((entry for entry in remote if entry["name"] == name), None)
        if item is None:
            raise GitError(f"Branch {name!r} does not exist.")
        branch = name[len(item["remote"]) + 1:]
        if branch in heads:
            return self.plan_checkout(tab, "local", branch)
        branch = self.branch_name(tab, branch, [branch])
        return ["checkout", "-b", branch, "--track", f"refs/remotes/{name}", "--"], branch

    def checkout_outcome(self, tab, args, name):
        code, out, stderr = self.write_git(tab, *args)
        command = "git " + " ".join(args)
        if code == 0:
            return True, f"Checked out {name!r}.", command, None
        offer = "stash_checkout" if "would be overwritten by checkout" in stderr else None
        return False, error_text(stderr, out), command, offer

    def stash_outcome(self, tab):
        """`((ok, text, command, offer), saved)`; `saved` is `False` when git had nothing to stash."""
        status = self.read_status(tab["path"])
        short = (status["oid"] or "")[:7]
        label = f"WIP {short}" if short else "WIP"
        code, out, stderr = self.write_git(tab, "stash", "push", "-m", label)
        command = f'git stash push -m "{label}"'
        if code != 0:
            return (False, error_text(stderr, out), command, None), False
        if "No local changes to save" in text_of(out):
            return (True, "No local changes to save.", command, None), False
        return (True, f"Stashed the changes as 'On {status['head'] or '(no branch)'}: {label}'.", command, None), True

    def checkout_action(self, tab, message):
        args, name = self.plan_checkout(tab, message.get("kind"), message.get("name"))
        if args is None:
            return True, f"Already on {name!r}.", None, None
        return self.checkout_outcome(tab, args, name)

    def stash_checkout_action(self, tab, message):
        args, name = self.plan_checkout(tab, message.get("kind"), message.get("name"))
        if args is None:
            return True, f"Already on {name!r}.", None, None
        stashed, saved = self.stash_outcome(tab)
        if not stashed[0]:
            return stashed
        note = "The changes are stashed, but the checkout failed." if saved else "Nothing was stashed and the checkout failed."
        try:
            done = self.checkout_outcome(tab, args, name)
        except GitError as error:
            return False, f"{note}\n{error}", "git " + " ".join(args), None
        if done[0]:
            return True, f"{'Stashed the changes and checked' if saved else 'Checked'} out {name!r}.", done[2], None
        return False, f"{note}\n{done[1]}", done[2], None

    def apply_stash_action(self, tab, message):
        sha = message.get("sha")
        if not isinstance(sha, str) or not SHA.fullmatch(sha):
            raise GitError(f"Invalid stash {sha!r}.")
        found = next((item for item in self.list_stashes(tab) if item["sha"] == sha.lower()), None)
        if found is None:
            raise GitError("The stash no longer exists.")
        command = f"git stash apply {found['sha']}"
        code, out, stderr = self.write_git(tab, "stash", "apply", "--end-of-options", found["sha"])
        if code == 0:
            return True, f"Applied {found['ref']}; it stays in the stash list.", command, None
        if code == 1 and "CONFLICT" in text_of(out) + stderr:
            return True, "Applied with conflicts; the stash stays.", command, None
        return False, error_text(stderr, out), command, None
    # --- deleting a branch ---
    # --- zmazanie vetvy ---

    def check_delete(self, tab, message):
        """`(remote, branch, force, sha)` of a delete from the current state of the repository; the branch is a local
        branch, or the part of a remote branch's name after `<remote>/`; `remote` and `sha` are `None` for a local one.
        A protected branch, a branch checked out in a worktree and a mismatch with the message are a `GitError`."""
        kind, name, force, confirmed = (message.get(key) for key in ("kind", "name", "force", "confirmed"))
        if confirmed is not True:
            raise GitError("The delete needs a confirmation.")
        if not isinstance(force, bool):
            raise GitError("force must be true or false.")
        if kind not in ("local", "remote"):
            raise GitError(f"Unknown branch kind {kind!r}.")
        if force and kind != "local":
            raise GitError("Force delete is possible only for a local branch.")
        local, remote, _tags = self.list_refs(tab)
        remote_name = sha = None
        if kind == "local":
            branch = self.branch_name(tab, name, [item["name"] for item in local])
            for item in self.list_worktrees(tab):
                if item["branch"] == branch:
                    raise GitError(f"{branch} is checked out in {item['path']}.")
        else:
            item = next((entry for entry in remote if entry["name"] == name), None) if isinstance(name, str) else None
            if item is None:
                raise GitError(f"Branch {name!r} does not exist.")
            remote_name, sha = item["remote"], item["sha"]
            if remote_name not in self.git_text(tab["path"], "remote").split():
                raise GitError(f"Remote {remote_name!r} does not exist.")
            branch = name[len(remote_name) + 1:]
            self.branch_name(tab, branch, [branch])
        if is_protected(branch):
            raise GitError(f"{branch} is protected.")
        return remote_name, branch, force, sha

    def delete_local_action(self, tab, message):
        _remote, branch, force, _sha = self.check_delete(tab, message)
        args = ["branch", "-D" if force else "-d", "--end-of-options", branch]
        code, out, stderr = self.write_git(tab, *args)
        command = "git " + " ".join(args)
        if code == 0:
            return True, text_of(out).strip() or f"Deleted branch {branch}.", command, None
        offer = "force_delete" if "is not fully merged" in stderr else None
        return False, error_text(stderr, out), command, offer

    def delete_remote_plan(self, tab, message):
        remote, branch, _force, sha = self.check_delete(tab, message)
        # A lease on the SHA of the last fetch: a branch that moved on the server is not deleted.
        lease = f"--force-with-lease=refs/heads/{branch}:{sha}"
        return ["push", lease, remote, "--delete", f"refs/heads/{branch}"], f"Deleted {remote}/{branch} on {remote}."

    # --- network ---

    def push_plan(self, tab, message):
        """`(arguments of the push, text of success)` from the current state of the repository; a mismatch is a `GitError`."""
        name, mode, confirmed = message.get("name"), message.get("mode"), message.get("confirmed")
        if mode not in ("push", "upstream", "lease"):
            raise GitError(f"Unknown push mode {mode!r}.")
        if not isinstance(confirmed, bool):
            raise GitError("confirmed must be true or false.")
        local, _remote, _tags = self.list_refs(tab)
        item = next((entry for entry in local if entry["name"] == name), None) if isinstance(name, str) else None
        if item is None:
            raise GitError(f"Branch {name!r} does not exist.")
        self.branch_name(tab, name, [name])
        if mode not in item["push_mode"]:
            raise GitError(f"Push mode {mode!r} is not possible for {name!r} now.")
        if (mode == "lease" or is_protected(name)) and not confirmed:
            raise GitError(f"Push to {item['push_remote']}/{name} needs a confirmation.")
        remote = item["push_remote"]
        # An explicit refspec: the target depends neither on push.default, remote.<r>.push nor the upstream.
        refspec = f"refs/heads/{name}:refs/heads/{name}"
        flags = {"push": [], "upstream": ["-u"], "lease": ["--force-with-lease", "--force-if-includes"]}[mode]
        return ["push", *flags, remote, refspec], f"Pushed {name} to {remote}."

    def pull_plan(self, tab, message):
        """`(git arguments, text of success)` of a fast-forward pull of branch `name` from its upstream. The current
        branch of the tab goes through `git pull`, another through `git fetch <remote> <merge>:refs/heads/<name>`; a refusal is a `GitError`."""
        local, _remote, _tags = self.list_refs(tab)
        name = self.branch_name(tab, message.get("name"), [entry["name"] for entry in local])
        item = next(entry for entry in local if entry["name"] == name)
        if not item["pull"]:
            raise GitError(f"{name} has no remote upstream.")
        remote, merge = item["pull_remote"], item["pull_merge"]
        if self.read_status(tab["path"])["head"] != name:
            return ["fetch", remote, f"{merge}:refs/heads/{name}"], f"Pulled {name}."
        return ["pull", "--ff-only", "--no-rebase", remote, merge], f"Pulled {name}."

    @staticmethod
    def fetch_plan(_tab, _message):
        return ["fetch", "--all", "--prune"], "Fetched all remotes."

    def act_net(self, action, message, plan):
        """A network action: `plan(tab, message)` returns `(git arguments, text of success)`. Git runs in a thread of its
        own; the `Git` thread sends `git_action` and `git_state` after its result (`finish_net`)."""
        repo = self.string(message, "repo")
        try:
            tab = self.tab(repo)
            self.require_actionable(tab)
            args, done = plan(tab, message)
        except GitError as error:
            self.reply(repo, action, False, str(error))
            return
        threading.Thread(target=self.run_net, args=(tab["path"], repo, action, args, done), daemon=True).start()
        self.operation = True

    def run_net(self, path, repo, action, args, done):
        """The thread of a network action: runs git and sends its result to the `Git` thread; always, or the lock would stay."""
        command = "git " + " ".join(args)
        try:
            code, out, stderr = self.run_git(args, path, result=True)
        except GitError as error:
            outcome = (False, str(error))
        except Exception as error:
            outcome = (False, f"internal error: {error!r}")
        else:
            text = tail_text(stderr, out)
            outcome = (True, text or done) if code == 0 else (False, text or f"git exited with code {code}")
        self.post(("done", repo, action, command, *outcome))

    def finish_net(self, repo, action, command, ok, message):
        """The end of a network action: frees the lock, sends `git_action` and a full `git_state` while the tab is open."""
        self.operation = False
        self.reply(repo, action, ok, message, command)
        try:
            tab = self.tab(repo)
        except GitError:
            return
        try:
            self.resend_state(tab)
        except GitError as error:
            self.error(str(error), repo)

    # --- sledovanie ---

    def tick(self):
        """One step of watching the active tab: the fingerprint, then `git status`; sends the state when it differs."""
        watched = self.watched
        if watched is None:
            return
        repo = watched["repo"]
        now = self.clock()
        if now < watched["retry_at"]:
            return
        try:
            tab = self.tab(repo)
            fingerprint = self.fingerprint(watched["paths"])
            status = None
            full = fingerprint != watched["fingerprint"]
            if not full:
                if now - watched["status_at"] < self.status_s:
                    return
                watched["status_at"] = now
                status = self.read_status(tab["path"])
                if len(status["entries"]) == watched["wip"]:
                    return
            state = self.fit_state(self.build_state(tab, self.limits.get(repo, DEFAULT_LIMIT), full=full, status=status))
            watched.update({"fingerprint": fingerprint, "wip": state["wip"], "status_at": now})
            # After an error the state goes even without a change: the window hides the band of the error with it.
            recovered = self.errors.pop(repo, None) is not None
            if recovered or state != self.last_sent.get(repo):
                self.last_sent[repo] = state
                self.send(state)
        except GitError as error:
            # The change is not lost: the fingerprint stays old, the next try comes after `status_s`.
            watched["retry_at"] = now + self.status_s
            if self.errors.get(repo) != str(error):
                self.errors[repo] = str(error)
                self.error(str(error), repo)

    # --- messages of the window ---

    def handle_tabs(self, _message):
        self.send_tabs(force=True)
        for text in self.startup_errors:
            self.error(text)

    def handle_open(self, message):
        repo, limit = self.string(message, "repo"), message.get("limit")
        self.tab(repo)
        if not valid_limit(limit):
            raise GitError(f"invalid window message: limit must be a multiple of {DEFAULT_LIMIT} up to {MAX_LIMIT}", repo)
        try:
            self.open_repo(repo, limit)
        except GitError as error:
            raise GitError(str(error), repo) from error

    def handle_commit(self, message):
        tab = self.tab(self.string(message, "repo"))
        try:
            self.send(self.commit_message(tab, message.get("ref")))
        except GitError as error:
            raise GitError(str(error), tab["id"]) from error

    def handle_diff(self, message):
        tab = self.tab(self.string(message, "repo"))
        try:
            self.send(self.diff_message(tab, message.get("ref"), message.get("path")))
        except GitError as error:
            raise GitError(str(error), tab["id"]) from error

    @staticmethod
    def string(message, key):
        value = message.get(key)
        if not isinstance(value, str):
            raise GitError(f"invalid window message: {key} must be a string")
        return value

    def handle_add_repo(self, message):
        def report(status, error=None):
            reply = {"type": "git_add_repo", "status": status}
            if error:
                reply["error"] = error
                print(f"error: git: {error}", file=sys.stderr)
            self.send(reply)

        path = message.get("path")
        if not isinstance(path, str) or "\0" in path:
            return report("error", "invalid window message: path must be a string without \\0")
        if not os.path.isabs(path):
            return report("error", f"path {path!r} is not absolute")
        if not os.path.isdir(path):
            return report("error", f"{path} is not an existing folder")
        try:
            top = self.toplevel(path)
        except GitError as error:
            return report("error", str(error))
        if top is None:
            return report("error", f"{path} is not inside a git working tree")
        if any(tab["id"] == top for tab in self.tabs):
            return report("exists")
        try:
            saved = self.update_store(lambda repos, active, split, layout: None if any(same_path(top, item) for item in repos)
                                      else ([*repos, top], active, split, layout))
        except GitError as error:
            return report("error", str(error))
        if not saved:
            return report("exists")
        report("added")
        self.refresh_tabs()

    def handle_close_repo(self, message):
        repo = self.string(message, "repo")
        tab = self.tab(repo)
        if not tab["closable"]:
            raise GitError(f"repository {repo!r} cannot be closed")
        self.update_store(lambda repos, active, split, layout: ([item for item in repos if not same_path(item, repo)],
                                                                 None if active is not None and same_path(active, repo) else active,
                                                                 split, layout))
        self.refresh_tabs()

    def handle_split(self, message):
        split = message.get("split", False)
        if split is False or (split is not None and not valid_split(split)):
            raise GitError(f"invalid window message: split must be null or a number from {SPLIT_MIN} to {SPLIT_MAX}")
        self.update_store(lambda repos, active, _split, layout: (repos, active, split, layout))

    def handle_layout(self, message):
        layout = {key: message.get(key) for key in ("refs", "graph", "side")}
        if not valid_layout(layout):
            raise GitError(f"invalid window message: refs must be an integer from {REFS_MIN} to {REFS_MAX}, graph an "
                           f"integer from {GRAPH_MIN} to {GRAPH_MAX} and side a boolean")
        self.update_store(lambda repos, active, split, _layout: (repos, active, split, layout))

    def handle_checkout(self, message):
        self.act("checkout", message, lambda tab: self.checkout_action(tab, message))

    def handle_stash_checkout(self, message):
        self.act("stash_checkout", message, lambda tab: self.stash_checkout_action(tab, message))

    def handle_stash(self, message):
        self.act("stash", message, lambda tab: self.stash_outcome(tab)[0])

    def handle_apply_stash(self, message):
        self.act("apply_stash", message, lambda tab: self.apply_stash_action(tab, message))

    def handle_fetch(self, message):
        self.act_net("fetch", message, self.fetch_plan)

    def handle_push(self, message):
        self.act_net("push", message, self.push_plan)

    def handle_pull(self, message):
        self.act_net("pull", message, self.pull_plan)

    def handle_delete_branch(self, message):
        if message.get("kind") == "remote":
            self.act_net("delete", message, self.delete_remote_plan)
        else:
            self.act("delete", message, lambda tab: self.delete_local_action(tab, message))

    def handle(self, message):
        handlers = {
            "git_tabs": self.handle_tabs, "git_open": self.handle_open, "git_commit": self.handle_commit,
            "git_diff": self.handle_diff, "git_add_repo": self.handle_add_repo, "git_close_repo": self.handle_close_repo,
            "git_split": self.handle_split, "git_layout": self.handle_layout,
            "git_checkout": self.handle_checkout,
            "git_stash_checkout": self.handle_stash_checkout, "git_stash": self.handle_stash,
            "git_apply_stash": self.handle_apply_stash, "git_fetch": self.handle_fetch, "git_push": self.handle_push,
            "git_pull": self.handle_pull, "git_delete_branch": self.handle_delete_branch,
        }
        kind = message.get("type") if isinstance(message, dict) else None
        handler = handlers.get(kind) if isinstance(kind, str) else None
        if handler is None:
            self.error("invalid window message")
            return
        try:
            handler(message)
        except GitError as error:
            self.error(str(error), error.repo)
        except OSError as error:
            self.error(f"{error.filename or kind}: {error.strerror or error}")

    # --- the thread ---

    def post(self, item):
        """From another thread: `("message", a window's message)`, `("roots", [{id, path, missing}])`,
        `("done", repo, action, command, ok, message)` (the end of a network action) or `None` (the end of the thread)."""
        self.inbox.put(item)

    def dispatch(self, item):
        if item[0] == "message":
            self.handle(item[1])
        elif item[0] == "done":
            self.finish_net(*item[1:])
        else:
            self.set_roots(item[1])

    def serve(self):
        """The loop of the `Git` thread: messages of `post` and a step of watching every `watch_s`; ends at `None`."""
        next_watch = self.clock() + self.watch_s
        while True:
            try:
                item = self.inbox.get(timeout=max(0.0, next_watch - self.clock()))
            except queue.Empty:
                item = ()
            if item is None:
                self.stop_net()
                return
            try:  # one error does not end the thread
                if item:
                    self.dispatch(item)
                if self.clock() >= next_watch:
                    next_watch = self.clock() + self.watch_s
                    self.tick()
            except Exception as error:
                self.error(f"internal error: {error!r}")
