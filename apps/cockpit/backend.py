#!/usr/bin/env python3
"""The backend of the cockpit window (Simple dev pack): the agent sessions of its layout, Files and Git.

Written by dev/bundle.py from src/cockpit; change it there. Each module below is loaded as a module of its own."""

import sys
import types

SOURCES = {}

SOURCES['files'] = r'''"""Files of the cockpit: the folders of the agent sessions in the window's layout and the folders the user added.

The Files part of the window shows a tree for every root, opens files in it and saves them. Roots are the folders
the sessions of the layout work in (`session:<path>`, from the agents part: `set_sessions`) and the folders the
user added (`added:<path>`). An added root with the same real path as a session root is not listed twice. Added
roots, the width of the tree and the ratio of the splitter are kept in `files.json` in the window's folder; only
`Files` reads and writes it. Changes on disk come from inotify on Linux and from a look every second elsewhere.
`Files` runs one child process, the search (the backend with `--search`), which runs `git rev-parse` and
`git ls-files` with fixed arguments, without a shell.

`Files.serve` runs in a thread of its own: `select` over the watcher and a self-pipe that `post` writes to when a
message of the window or new roots come. `search` starts a thread that waits for the search process (daemon). The
whole search (git, reading files, `re`) runs in the child: it gets JSON `roots`, `query`, `case`, `regex` on stdin
and answers JSON `results`, `truncated`, `error` on stdout. A slow regex only holds the child; a new `search` kills
it (`SIGKILL` of its process group), as do the end of the `Files` thread and `SEARCH_KILL_S`. `send` is called from
the `Files` thread, the search thread and the main thread, so it is under a lock.

Protocol: one JSON message per line. `root` is a root's `id`, `path` a relative POSIX path in it (`""` is the root).
`version` is the SHA-256 of the file's bytes on disk.

From the window:
- `roots`: forgets open files and watched folders, answers `roots`;
- `list` (`root`, `path`): answers `listing` and starts watching the folder;
- `unwatch` (`root`, `path`): stops watching the folder;
- `open` (`root`, `path`, optionally `line`, an integer from 1): answers `file` (with `line` when it came) and
  starts watching the file;
- `close` (`root`, `path`): stops watching the file;
- `save` (`root`, `path`, `text`, `base`): `base` is the version the editor started from (`null` when the file was
  not on disk); saves only a file opened with `open`;
- `add_root` (`path`): an absolute folder from the window's dialog; answers `add_root` (`status`
  `added`|`exists`|`error`, with `error`) and with `added` also `roots`;
- `remove_root` (`root`): removes an added root, answers `roots`;
- `search` (`id`: an integer, `query`: 1 to 200 characters, `case`: bool, `regex`: bool): searches every root,
  answers `search_result`. A new `search` cancels the running one, whose result is never sent;
- `tree_width` (`width`: `null` or an integer from 160 to 4000): keeps the width of the tree, `null` removes it;
  no answer when valid;
- `split` (`split`: `null` or a number from 0.15 to 0.85): keeps the ratio of the splitter, `null` removes it; no
  answer when valid.

To the window:
- `roots` (`roots`: a list of `id`, `label`, `path`, `removable`, `missing`; `tree_width`: the kept width in px or
  `null`; `split`: the kept ratio or `null`);
- `listing` (`root`, `path`, `entries`: a list of `name`, `kind` `dir`|`file`|`other`, `link`, `size`;
  `truncated`; `error` when it failed);
- `file` and `changed` (`root`, `path`, `text`, `version`, `eol` `lf`|`crlf`, `bom`; or `error`
  `too_large`|`binary`|`not_utf8`|`missing`|`not_file`|an error text, and `size`);
- `search_result` (`id`, `results`: a list of `root`, `path`, `lines`; `truncated`; `error` when the search
  failed). `lines` is a list of `line` (from 1), `col` and `end` (start and end of the first match in the line,
  UTF-16 from 0), `text` (a snippet of at most 200 characters, cut marked with `…`) and `ranges` (a list of
  `[start, end]` of the matches in `text`, UTF-16). A line without a match of nonzero length is no result;
- `deleted` (`root`, `path`);
- `saved` (`root`, `path`, `version`), `conflict` (`root`, `path`, `version`, `null` when the file is gone),
  `save_error` (`root`, `path`, `error`);
- `add_root` (`status` `added`|`exists`|`error`, with `error`);
- `files_error` (`error`): an error of a message, of saving or watching; errors of `search` go in `search_result`.
"""

import ctypes
import errno
import fcntl
import hashlib
import json
import os
import posixpath
import queue
import re
import secrets
import select
import signal
import stat
import struct
import subprocess
import sys
import threading
import time
from pathlib import Path

MAX_FILE = 512 * 1024
MAX_MESSAGE = 1_000_000
MAX_ENTRIES = 5000
HIDDEN = ".git"
DEBOUNCE_S = 0.2
POLL_S = 1.0  # how often the polling watcher looks
BOM = b"\xef\xbb\xbf"
TREE_WIDTH_MIN = 160
TREE_WIDTH_MAX = 4000
SPLIT_MIN = 0.15
SPLIT_MAX = 0.85
MESSAGE_TYPES = ("roots", "list", "unwatch", "open", "close", "save", "add_root", "remove_root", "tree_width", "split",
                 "search")
DEFAULT_PATH = "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin"
QUERY_MAX = 200
SEARCH_MAX_FILE = 1_000_000
SEARCH_BINARY_PROBE = 8192
SEARCH_MAX_FILES = 50_000
SEARCH_TIME_S = 10  # the limit in the child: files and git
SEARCH_KILL_S = 15  # a child that runs longer (a stuck regex) is killed
SEARCH_MAX_MATCHES = 500
SEARCH_MAX_LINE = 10_000
SNIPPET_MAX = 200
GIT_PROBE_TIMEOUT_S = 5
GIT_LIST_TIMEOUT_S = 10
KEEP = object()  # `update_settings`: leave the value as it is in the file

IN_MODIFY, IN_ATTRIB, IN_CLOSE_WRITE = 0x2, 0x4, 0x8
IN_MOVED_FROM, IN_MOVED_TO, IN_CREATE, IN_DELETE = 0x40, 0x80, 0x100, 0x200
IN_DELETE_SELF, IN_MOVE_SELF, IN_Q_OVERFLOW, IN_IGNORED = 0x400, 0x800, 0x4000, 0x8000
WATCH_MASK = (IN_CREATE | IN_DELETE | IN_MOVED_FROM | IN_MOVED_TO | IN_CLOSE_WRITE | IN_MODIFY | IN_ATTRIB
              | IN_DELETE_SELF | IN_MOVE_SELF)
EVENT_HEADER = struct.Struct("iIII")


class FilesError(Exception):
    """An error the window shows the user."""


class Inotify:
    """Watches folders through `libc` (Linux). A watch of the same inode gives the same `wd`, so it counts
    references."""

    def __init__(self):
        self.libc = ctypes.CDLL(None, use_errno=True)
        self.fd = self.libc.inotify_init1(os.O_NONBLOCK | os.O_CLOEXEC)
        if self.fd < 0:
            error = ctypes.get_errno()
            raise OSError(error, os.strerror(error))
        self.refs = {}  # wd -> number of references

    def add(self, path):
        wd = self.libc.inotify_add_watch(self.fd, os.fsencode(path), WATCH_MASK)
        if wd < 0:
            error = ctypes.get_errno()
            raise OSError(error, os.strerror(error), str(path))
        self.refs[wd] = self.refs.get(wd, 0) + 1
        return wd

    def remove(self, wd):
        """Lowers the count of references; the last removes the watch. An unknown `wd` is ignored."""
        count = self.refs.get(wd)
        if count is None:
            return
        if count > 1:
            self.refs[wd] = count - 1
            return
        del self.refs[wd]
        self.libc.inotify_rm_watch(self.fd, wd)

    def read(self):
        """A list of `(wd, mask, name)` from the kernel's queue; `IN_IGNORED` forgets the watch. An overflow of the
        queue has `wd` -1."""
        try:
            data = os.read(self.fd, 65536)
        except BlockingIOError:
            return []
        events = []
        offset = 0
        while offset + EVENT_HEADER.size <= len(data):
            wd, mask, _cookie, length = EVENT_HEADER.unpack_from(data, offset)
            offset += EVENT_HEADER.size
            name = data[offset:offset + length].split(b"\0", 1)[0]
            offset += length
            events.append((wd, mask, os.fsdecode(name)))
            if mask & IN_IGNORED:
                self.refs.pop(wd, None)
        return events

    def poll_timeout(self):
        return None

    def close(self):
        os.close(self.fd)


def folder_snapshot(path):
    """What changes in a folder when anything in it changes: its entries with their kind, size and modification
    time. A folder that is gone raises `OSError`."""
    found = []
    with os.scandir(path) as scan:
        for entry in scan:
            try:
                info = entry.stat(follow_symlinks=False)
            except OSError:
                continue
            found.append((entry.name, stat.S_IFMT(info.st_mode), info.st_size, info.st_mtime_ns))
    return sorted(found)


class PollWatcher:
    """Watches folders by looking at them every `POLL_S` seconds (macOS and others without inotify). It has the
    interface of `Inotify`: `add` gives a `wd` per folder (references counted), `read` the folders that changed."""

    fd = None

    def __init__(self, clock=time.monotonic):
        self.clock = clock
        self.refs = {}  # wd -> number of references
        self.paths = {}  # wd -> path
        self.wds = {}  # path -> wd
        self.snapshots = {}  # wd -> the last snapshot
        self.next_wd = 1
        self.next_look = clock() + POLL_S

    def add(self, path):
        path = os.path.realpath(path)
        snapshot = folder_snapshot(path)
        wd = self.wds.get(path)
        if wd is None:
            wd = self.next_wd
            self.next_wd += 1
            self.wds[path], self.paths[wd], self.snapshots[wd] = wd, path, snapshot
        self.refs[wd] = self.refs.get(wd, 0) + 1
        return wd

    def remove(self, wd):
        count = self.refs.get(wd)
        if count is None:
            return
        if count > 1:
            self.refs[wd] = count - 1
            return
        del self.refs[wd]
        path = self.paths.pop(wd)
        self.wds.pop(path, None)
        self.snapshots.pop(wd, None)

    def read(self):
        """`(wd, mask, "")` of every folder that changed since the last look; a folder that is gone loses its watch,
        as inotify does."""
        if self.clock() < self.next_look:
            return []
        self.next_look = self.clock() + POLL_S
        events = []
        for wd, path in list(self.paths.items()):
            try:
                snapshot = folder_snapshot(path)
            except OSError:
                events.append((wd, IN_DELETE_SELF | IN_IGNORED, ""))
                self.refs.pop(wd, None)
                self.paths.pop(wd, None)
                self.wds.pop(path, None)
                self.snapshots.pop(wd, None)
                continue
            if snapshot != self.snapshots.get(wd):
                self.snapshots[wd] = snapshot
                events.append((wd, IN_MODIFY, ""))
        return events

    def poll_timeout(self):
        return max(0.0, self.next_look - self.clock())

    def close(self):
        pass


def make_watcher():
    """Inotify on Linux, otherwise the polling watcher."""
    if sys.platform.startswith("linux"):
        return Inotify()
    return PollWatcher()


def make_pipe():
    """A non-blocking self-pipe that is not inherited (`os.pipe2` is Linux only)."""
    read, write = os.pipe()
    for descriptor in (read, write):
        os.set_blocking(descriptor, False)
        os.set_inheritable(descriptor, False)
    return read, write


def valid_tree_width(width):
    """`bool` is an `int`, so the type is compared exactly; `300.0` is refused."""
    return type(width) is int and TREE_WIDTH_MIN <= width <= TREE_WIDTH_MAX


def valid_split(value):
    """The ratio of the splitter: a number (not a `bool`) from `SPLIT_MIN` to `SPLIT_MAX`."""
    return type(value) in (int, float) and SPLIT_MIN <= value <= SPLIT_MAX


def sha256_file(path):
    """The SHA-256 of a file on disk; `None` when it is gone."""
    digest = hashlib.sha256()
    try:
        with open(path, "rb") as handle:
            for chunk in iter(lambda: handle.read(1 << 20), b""):
                digest.update(chunk)
    except FileNotFoundError:
        return None
    return digest.hexdigest()


def atomic_write(target, data, mode):
    """Writes `data` through a temporary file in the target's folder and `os.replace`; on an error the temporary
    file goes."""
    directory, name = os.path.split(target)
    temp = os.path.join(directory, f".{name}.{secrets.token_hex(6)}.tmp")
    descriptor = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_CLOEXEC, 0o600)
    try:
        with os.fdopen(descriptor, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
            os.fchmod(handle.fileno(), mode)
        os.replace(temp, target)
    except BaseException:
        try:
            os.unlink(temp)
        except FileNotFoundError:
            pass
        raise


def read_text(path):
    """A file for the window: `{text, version, eol, bom}`, or `{error, size}`."""
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_CLOEXEC)
    except FileNotFoundError:
        return {"error": "missing", "size": None}
    except IsADirectoryError:
        return {"error": "not_file", "size": None}
    except OSError as error:
        return {"error": error.strerror or str(error), "size": None}
    try:
        with os.fdopen(descriptor, "rb") as handle:
            info = os.fstat(handle.fileno())
            if not stat.S_ISREG(info.st_mode):
                return {"error": "not_file", "size": None}
            data = handle.read(MAX_FILE + 1)
    except IsADirectoryError:
        return {"error": "not_file", "size": None}
    except OSError as error:
        return {"error": error.strerror or str(error), "size": None}
    if len(data) > MAX_FILE:
        return {"error": "too_large", "size": info.st_size}
    if b"\0" in data:
        return {"error": "binary", "size": info.st_size}
    version = hashlib.sha256(data).hexdigest()
    bom = data.startswith(BOM)
    body = data[len(BOM):] if bom else data
    try:
        text = body.decode("utf-8")
    except UnicodeDecodeError:
        return {"error": "not_utf8", "size": info.st_size}
    crlf = body.count(b"\r\n")
    eol = "crlf" if crlf > body.count(b"\n") - crlf else "lf"
    return {"text": text.replace("\r\n", "\n"), "version": version, "eol": eol, "bom": bom}


def encode_text(text, eol, bom):
    """The bytes to write: `\\n` back to `\\r\\n` with `crlf`, a BOM with `bom`."""
    if eol == "crlf":
        text = text.replace("\n", "\r\n")
    return (BOM if bom else b"") + text.encode("utf-8")


def signature(result):
    """What changed between two reads: the version, or the reason and size of a file that cannot be opened."""
    return result["version"] if "error" not in result else (result["error"], result["size"])


def name_is_utf8(name):
    try:
        name.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


def list_directory(path):
    """`(entries, truncated)` of a folder; `kind` by the target of a symlink, a broken symlink is `other`."""
    found = []
    with os.scandir(path) as scan:
        for entry in scan:
            if entry.name == HIDDEN:
                continue
            try:
                kind = "dir" if entry.is_dir() else "file" if entry.is_file() else "other"
            except OSError:
                kind = "other"
            if kind != "other" and not name_is_utf8(entry.name):
                kind = "other"  # the window can neither open it nor send it back
            found.append((kind != "dir", entry.name.casefold(), entry, kind))
    found.sort(key=lambda item: item[:2])
    entries = []
    for _group, _key, entry, kind in found[:MAX_ENTRIES]:
        size = None
        if kind == "file":
            try:
                size = entry.stat().st_size
            except OSError:
                kind = "other"
        name = entry.name.encode("utf-8", "replace").decode("utf-8")
        entries.append({"name": name, "kind": kind, "link": entry.is_symlink(), "size": size})
    return entries, len(found) > MAX_ENTRIES


def git_files(root_path, env):
    """The paths of files under `root_path` from `git ls-files -co --exclude-standard` (sorted, without entries
    ending in `/` and names that are not UTF-8), or `None` when `root_path` is in no work tree or git failed. A
    failure of git writes one line to stderr."""
    def run(args, timeout):
        return subprocess.run(["git", *args], cwd=root_path, env=env, stdin=subprocess.DEVNULL,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=timeout, check=False)

    def failed(reason):
        print(f"error: search: git in {root_path}: {reason}", file=sys.stderr)

    def last_line(result):
        lines = result.stderr.decode("utf-8", "replace").strip().splitlines()
        return lines[-1] if lines else f"exit {result.returncode}"
    try:
        probe = run(["rev-parse", "--is-inside-work-tree"], GIT_PROBE_TIMEOUT_S)
        if probe.returncode != 0 and b"not a git repository" in probe.stderr:
            return None
        if probe.returncode != 0:
            failed(last_line(probe))
            return None
        if probe.stdout.strip() != b"true":
            return None
        listing = run(["-c", "core.fsmonitor=false", "ls-files", "-z", "-co", "--exclude-standard"],
                      GIT_LIST_TIMEOUT_S)
    except (OSError, subprocess.SubprocessError) as error:
        failed(error)
        return None
    if listing.returncode != 0:
        failed(last_line(listing))
        return None
    names = (os.fsdecode(item) for item in listing.stdout.split(b"\0") if item and not item.endswith(b"/"))
    return sorted(name for name in names if name_is_utf8(name))


def walk_files(root_path):
    """Relative paths of the files under `root_path`, without the `.git` folder and without following symlinks of
    folders."""
    for directory, dirs, names in os.walk(root_path, followlinks=False):
        dirs[:] = sorted(item for item in dirs if item != HIDDEN)
        for name in sorted(names):
            path = os.path.relpath(os.path.join(directory, name), root_path)
            if name_is_utf8(path):
                yield path.replace(os.sep, "/")


def search_text(full):
    """The text of a file to search (without a BOM; `\\r\\n` and a lone `\\r` are `\\n`, as the editor splits
    lines), or `None` when the file is skipped: no regular file (a symlink is not followed), over
    `SEARCH_MAX_FILE`, a `\\0` in its first 8 KiB, or not UTF-8."""
    try:
        descriptor = os.open(full, os.O_RDONLY | os.O_NONBLOCK | os.O_CLOEXEC | os.O_NOFOLLOW)
    except OSError:
        return None
    try:
        with os.fdopen(descriptor, "rb") as handle:
            if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
                return None
            data = handle.read(SEARCH_MAX_FILE + 1)
    except OSError:
        return None
    if len(data) > SEARCH_MAX_FILE or b"\0" in data[:SEARCH_BINARY_PROBE]:
        return None
    if data.startswith(BOM):
        data = data[len(BOM):]
    try:
        return data.decode("utf-8").replace("\r\n", "\n").replace("\r", "\n")
    except UnicodeDecodeError:
        return None


def utf16_offsets(text):
    """`offsets[i]` is the number of UTF-16 units before character `i`; the last is the length of `text`."""
    offsets = [0]
    for char in text:
        offsets.append(offsets[-1] + (2 if ord(char) > 0xFFFF else 1))
    return offsets


def line_match(line, pattern):
    """The match of a line for a search result, or `None` when it has no match of nonzero length: `{col, end, text,
    ranges}` (positions in UTF-16 units, `text` a snippet of at most `SNIPPET_MAX` characters around the first
    match)."""
    matches = [(item.start(), item.end()) for item in pattern.finditer(line) if item.end() > item.start()]
    if not matches:
        return None
    first_start, first_end = matches[0]
    start, end = 0, len(line)
    if len(line) > SNIPPET_MAX:
        window = SNIPPET_MAX - 2  # room for `…` on both sides
        start = max(0, first_start - max(0, window - (first_end - first_start)) // 2)
        end = min(len(line), start + window)
        start = max(0, end - window)
    prefix, suffix = "…" if start > 0 else "", "…" if end < len(line) else ""
    text = prefix + line[start:end] + suffix
    local = utf16_offsets(text)
    shift = len(prefix)
    ranges = []
    for begin, finish in matches:
        begin, finish = max(begin, start), min(finish, end)
        if finish > begin:
            ranges.append([local[begin - start + shift], local[finish - start + shift]])
    whole = utf16_offsets(line[:first_end])
    return {"col": whole[first_start], "end": whole[first_end], "text": text, "ranges": ranges}


def kill_group(process):
    """`SIGKILL` of the whole process group of the search (the child and its `git`)."""
    try:
        os.killpg(process.pid, signal.SIGKILL)
    except OSError:
        pass


class SearchLimit(Exception):
    """The search reached its limit of files or time; the result is incomplete."""


def search_candidates(roots, env, expired):
    """`(root, path, full path)` of the regular files of every root in the order of the roots; the same file
    (realpath) comes only under its first root. Raises `SearchLimit` before each root (and before git) when
    `expired()`."""
    seen = set()
    for root, root_path in roots:
        if expired():
            raise SearchLimit
        names = git_files(root_path, env)
        for name in walk_files(root_path) if names is None else names:
            full = os.path.join(root_path, name)
            try:
                if not stat.S_ISREG(os.lstat(full).st_mode):
                    continue
            except OSError:
                continue
            real = os.path.realpath(full)
            if real not in seen:
                seen.add(real)
                yield root, name, full


def search_files(request, env, clock=time.monotonic):
    """The search in the child: `{results, truncated, error}` for `request` (`roots`: a list of `[id, path]`,
    `query`, `case`, `regex`). At the limit of files or time it gives what it found, with `truncated`."""
    try:
        pattern = re.compile(request["query"] if request["regex"] else re.escape(request["query"]),
                             0 if request["case"] else re.IGNORECASE)
    except (re.error, ValueError, RecursionError, OverflowError) as error:
        return {"results": [], "truncated": False, "error": f"Invalid regular expression: {error}"}
    deadline = clock() + SEARCH_TIME_S
    results, matches, visited, truncated = [], 0, 0, False
    try:
        for root, path, full in search_candidates(request["roots"], env, lambda: clock() > deadline):
            if visited >= SEARCH_MAX_FILES or clock() > deadline:
                raise SearchLimit
            visited += 1
            text = search_text(full)
            if text is None:
                continue
            lines = []
            for number, line in enumerate(text.split("\n"), 1):
                if len(line) > SEARCH_MAX_LINE:
                    continue
                found = line_match(line, pattern)
                if found is None:
                    continue
                if matches >= SEARCH_MAX_MATCHES:
                    truncated = True
                    break
                matches += 1
                lines.append({"line": number, **found})
            if lines:
                results.append({"root": root, "path": path, "lines": lines})
            if truncated:
                break
    except SearchLimit:
        truncated = True
    return {"results": results, "truncated": truncated, "error": None}


def search_main(argv):
    """The search child: a JSON request on stdin, the result as JSON on stdout."""
    if argv != ["--search"]:
        print("usage: backend.py --search (JSON request on stdin)", file=sys.stderr)
        return 2
    signal.alarm(SEARCH_KILL_S + 5)  # a safety net when the backend goes without killing the child
    json.dump(search_files(json.load(sys.stdin), os.environ), sys.stdout)
    return 0


def same_real(a, b):
    return os.path.realpath(a) == os.path.realpath(b)


class Files:
    def __init__(self, store, send, search_command, clock=time.monotonic, env=None, watcher=None):
        self.store = Path(store)  # `files.json` in the window's folder
        self.send = send
        self.search_command = search_command  # the command line of the search child
        self.clock = clock
        self.env = {"HOME": os.path.expanduser("~"), "PATH": DEFAULT_PATH, **(env or {}),
                    "GIT_TERMINAL_PROMPT": "0", "GIT_OPTIONAL_LOCKS": "0", "LC_ALL": "C"}  # git of the search
        self.search_lock = threading.Lock()
        self.search_generation = 0  # every `search` raises it; an older search sends nothing
        self.search_process = None  # the running search child
        self.sessions = []  # the folders of the sessions in the layout, in their order
        self.added = []  # absolute paths of the added roots
        self.tree_width = None  # the kept width of the tree in px; `None` is the default
        self.split = None  # the kept ratio of the splitter; `None` is the default
        self.startup_errors = []
        self.dirs = {}  # (root, path) -> {"wds", "last"}
        self.opened = {}  # (root, path) -> {"wds", "sig", "version", "eol", "bom"}
        self.pending = set()  # wds with an event since the last pass
        self.pending_since = None
        self.watcher = watcher if watcher is not None else make_watcher()
        self.inbox = queue.Queue()
        self.wake_read, self.wake_write = make_pipe()

    # --- start and roots ---

    def error(self, text):
        print(f"error: {text}", file=sys.stderr)
        self.send({"type": "files_error", "error": text})

    def start(self):
        """Reads the kept settings; the window shows their errors at `roots`."""
        self.load_settings()

    def read_settings(self):
        """`(added roots, tree width, ratio, errors of the roots, other errors)` from the kept settings. An invalid
        part gives an empty list or `None`; a missing file has no errors. An unreadable file, invalid JSON or JSON
        that is no object gives one error of the roots."""
        path = self.store
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return [], None, None, [], []
        except (OSError, ValueError) as error:
            return [], None, None, [f"cannot read {path}: {error}"], []
        if not isinstance(data, dict):
            return [], None, None, [f"{path} must contain {{\"roots\": [absolute paths]}}"], []
        root_errors, other_errors = [], []
        roots = data.get("roots")
        if not isinstance(roots, list) or not all(isinstance(item, str) and os.path.isabs(item) for item in roots):
            roots = []
            root_errors.append(f"{path} must contain {{\"roots\": [absolute paths]}}")
        width = data.get("tree_width")
        if width is not None and not valid_tree_width(width):
            width = None
            other_errors.append(f"{path}: tree_width must be an integer from {TREE_WIDTH_MIN} to {TREE_WIDTH_MAX}")
        split = data.get("split")
        if split is not None and not valid_split(split):
            split = None
            other_errors.append(f"{path}: split must be a number from {SPLIT_MIN} to {SPLIT_MAX}")
        return list(dict.fromkeys(roots)), width, split, root_errors, other_errors

    def load_settings(self):
        self.added, self.tree_width, self.split, root_errors, other_errors = self.read_settings()
        self.startup_errors.extend(root_errors + other_errors)

    def update_settings(self, change=None, width=KEEP, split=KEEP):
        """Changes the kept settings under a lock of their folder: reads them again, calls `change(roots)` and
        writes the whole object (roots, and the width and ratio when set). `change` returns `None` when nothing is
        to be written; without `change` the roots stay. `width` and `split` are a new value (`None` removes it) or
        `KEEP`. A file with invalid roots is not written (they would be lost). A change of only the width or ratio
        does not change `self.added`."""
        directory = self.store.parent
        directory.mkdir(parents=True, exist_ok=True)
        descriptor = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX)
            fresh, fresh_width, fresh_split, root_errors, _ = self.read_settings()
            if root_errors:
                raise FilesError(f"{root_errors[0]}; changes cannot be saved")
            roots = fresh if change is None else change(fresh)
            new_width = fresh_width if width is KEEP else width
            new_split = fresh_split if split is KEEP else split
            if roots is None:
                self.added, self.tree_width, self.split = fresh, fresh_width, fresh_split
                return None
            self.save_settings(roots, new_width, new_split)
            if change is not None:
                self.added = roots
            self.tree_width, self.split = new_width, new_split
            return roots
        finally:
            os.close(descriptor)

    def save_settings(self, roots, width, split):
        data = {"roots": roots}
        if width is not None:
            data["tree_width"] = width
        if split is not None:
            data["split"] = split
        atomic_write(str(self.store), (json.dumps(data, ensure_ascii=False, indent=2) + "\n").encode("utf-8"), 0o644)

    def roots(self):
        """The roots: the folders of the sessions, then the added ones; a folder (realpath) only once."""
        roots, seen = [], set()
        for source, paths, removable in (("session", self.sessions, False), ("added", self.added, True)):
            for path in paths:
                real = os.path.realpath(path)
                if real in seen:
                    continue
                seen.add(real)
                roots.append({"id": f"{source}:{path}", "label": os.path.basename(path.rstrip("/")) or path,
                              "path": path, "removable": removable})
        for root in roots:
            root["missing"] = not os.path.isdir(root["path"])
        return roots

    def send_roots(self):
        self.send({"type": "roots", "roots": self.roots(), "tree_width": self.tree_width, "split": self.split})

    def set_sessions(self, paths):
        """The folders of the sessions in the layout. Open files and watches of roots that stay are kept; a root
        that went or changed its path is forgotten. Sends `roots` when they changed."""
        paths = [path for path in dict.fromkeys(paths) if isinstance(path, str) and os.path.isabs(path)]
        if paths == self.sessions:
            return
        old = {item["id"]: item["path"] for item in self.roots()}
        self.sessions = paths
        new = {item["id"]: item["path"] for item in self.roots()}
        for root in old:
            if new.get(root) != old[root]:
                self.forget(root)
        self.send_roots()

    def resolve(self, message):
        """`(root id, path, full path)` of a window's message; the untrusted input is checked here."""
        root, path = message.get("root"), message.get("path")
        if not isinstance(root, str) or not isinstance(path, str):
            raise FilesError("invalid window message: root and path must be strings")
        known = {item["id"]: item["path"] for item in self.roots()}
        if root not in known:
            raise FilesError(f"unknown root {root}")
        if "\0" in path or path.startswith("/") or ".." in posixpath.normpath(path).split("/"):
            raise FilesError(f"invalid path {path!r}")
        return root, path, os.path.join(known[root], path)

    # --- watching ---

    def watch(self, paths):
        wds = []
        try:
            for path in paths:
                wds.append(self.watcher.add(path))
        except OSError as error:
            for wd in wds:
                self.watcher.remove(wd)
            raise FilesError(f"watching {error.filename}: {error.strerror}") from error
        return wds

    def watch_ancestors(self, paths):
        """A watch of each of `paths`, and of the nearest existing ancestor of a folder that does not exist."""
        wds = []
        try:
            for path in paths:
                while True:
                    try:
                        wds.append(self.watcher.add(path))
                        break
                    except OSError as error:
                        parent = os.path.dirname(path)
                        if error.errno != errno.ENOENT or parent == path:
                            raise
                        path = parent
        except OSError as error:
            for wd in wds:
                self.watcher.remove(wd)
            raise FilesError(f"watching {error.filename}: {error.strerror}") from error
        return wds

    def rewatch(self, state, paths):
        """The watch of a deleted folder goes. When the folder is there again, watches `paths` again.

        While it is not, the state watches its nearest ancestor (`degraded`); an event of the ancestor tries again.
        """
        if state["wds"] and not state.get("degraded") and all(wd in self.watcher.refs for wd in state["wds"]):
            return
        self.unwatch(state["wds"])
        state["wds"] = []
        state["degraded"] = False
        try:
            state["wds"] = self.watch(paths)
        except FilesError as error:
            if getattr(error.__cause__, "errno", None) != errno.ENOENT:
                raise
            state["wds"] = self.watch_ancestors(paths)
            state["degraded"] = True

    def rewatch_quietly(self, state, paths):
        try:
            self.rewatch(state, paths)
        except FilesError as error:
            self.error(str(error))

    def full_path(self, root, path):
        known = {item["id"]: item["path"] for item in self.roots()}
        return os.path.join(known[root], path) if root in known else None

    def unwatch(self, wds):
        for wd in wds:
            self.watcher.remove(wd)

    def forget(self, root=None):
        """Forgets open files and watched folders (all, or those of `root`)."""
        for table in (self.dirs, self.opened):
            for key in [key for key in table if root is None or key[0] == root]:
                self.unwatch(table.pop(key)["wds"])
        if root is None:
            self.pending.clear()
            self.pending_since = None

    def on_events(self):
        events = self.watcher.read()
        if not events:
            return
        self.pending.update(wd for wd, _mask, _name in events)
        if any(mask & IN_Q_OVERFLOW for _wd, mask, _name in events):
            # The kernel dropped events: everything watched is read again.
            print("error: inotify queue overflowed, watched paths are read again", file=sys.stderr)
            for table in (self.dirs, self.opened):
                for state in table.values():
                    self.pending.update(state["wds"])
        if self.pending_since is None:
            self.pending_since = self.clock()

    def timeout(self):
        """Seconds to the next pass after events, or to the next look of the polling watcher; `None` when nothing
        waits."""
        waits = [self.watcher.poll_timeout()]
        if self.pending_since is not None:
            waits.append(max(0.0, self.pending_since + DEBOUNCE_S - self.clock()))
        waits = [wait for wait in waits if wait is not None]
        return min(waits) if waits else None

    def flush(self):
        """200 ms after the first event, lists the touched folders again and reads the touched files."""
        if self.pending_since is None or self.clock() < self.pending_since + DEBOUNCE_S:
            return
        dirty, self.pending, self.pending_since = self.pending, set(), None
        for key, state in list(self.dirs.items()):
            if dirty.intersection(state["wds"]):
                full = self.full_path(*key)
                if full is not None:
                    self.rewatch_quietly(state, [full])
                self.send_listing(*key, force=False)
        for key, state in list(self.opened.items()):
            if dirty.intersection(state["wds"]):
                full = self.full_path(*key)
                if full is not None:
                    self.rewatch_quietly(state, self.file_watch_paths(full))
                self.refresh_file(*key)

    # --- folders ---

    def build_listing(self, root, path):
        known = {item["id"]: item["path"] for item in self.roots()}
        message = {"type": "listing", "root": root, "path": path, "entries": [], "truncated": False}
        try:
            message["entries"], message["truncated"] = list_directory(os.path.join(known[root], path))
        except (KeyError, OSError) as error:
            message["error"] = getattr(error, "strerror", None) or "root does not exist"
        return message

    def send_listing(self, root, path, force):
        """Sends a listing when it is new or differs from the last one sent; returns it."""
        message = self.build_listing(root, path)
        marker = json.dumps(message, sort_keys=True)
        state = self.dirs.get((root, path))
        if force or state is None or state["last"] != marker:
            if state is not None:
                state["last"] = marker
            self.send(message)
        return message

    def handle_list(self, message):
        root, path, full = self.resolve(message)
        listing = self.send_listing(root, path, force=True)
        if "error" in listing:
            return
        state = self.dirs.get((root, path))
        if state is not None:
            self.rewatch(state, [full])
            return
        wds = self.watch([full])
        self.dirs[(root, path)] = {"wds": wds, "last": json.dumps(listing, sort_keys=True)}
        self.send_listing(root, path, force=False)  # a change between the listing and the watch

    def handle_unwatch(self, message):
        root, path, _full = self.resolve(message)
        state = self.dirs.pop((root, path), None)
        if state:
            self.unwatch(state["wds"])

    # --- files ---

    def file_message(self, kind, root, path, result):
        message = {"type": kind, "root": root, "path": path, **result}
        if len(json.dumps(message, ensure_ascii=False).encode("utf-8")) > MAX_MESSAGE:
            size = len(encode_text(result["text"], result["eol"], result["bom"]))
            message = {"type": kind, "root": root, "path": path, "error": "too_large", "size": size}
        return message

    @staticmethod
    def file_watch_paths(full):
        parents = [os.path.dirname(full)]
        real = os.path.dirname(os.path.realpath(full))
        if real != parents[0]:
            parents.append(real)
        return parents

    def handle_open(self, message):
        root, path, full = self.resolve(message)
        line = message.get("line")
        if "line" in message and (type(line) is not int or line < 1):
            raise FilesError("invalid window message: line must be an integer from 1")
        result = read_text(full)
        state = self.opened.get((root, path))
        watch_error = None
        if state is None:
            state = self.opened[(root, path)] = {"wds": []}
        try:
            self.rewatch(state, self.file_watch_paths(full))
        except FilesError as error:
            watch_error = error
        self.store_file_state(state, result)
        reply = self.file_message("file", root, path, result)
        if line is not None:
            reply["line"] = line
        self.send(reply)
        if watch_error:
            raise watch_error

    def store_file_state(self, state, result):
        state["sig"] = signature(result)
        state["version"] = result.get("version")
        # A deleted or unreadable file keeps the shape the window opened it in; saving writes it so.
        state["eol"] = result.get("eol", state.get("eol", "lf"))
        state["bom"] = result.get("bom", state.get("bom", False))

    def handle_close(self, message):
        root, path, _full = self.resolve(message)
        state = self.opened.pop((root, path), None)
        if state:
            self.unwatch(state["wds"])

    def refresh_file(self, root, path):
        state = self.opened[(root, path)]
        known = {item["id"]: item["path"] for item in self.roots()}
        if root not in known:
            return
        result = read_text(os.path.join(known[root], path))
        if signature(result) == state["sig"]:
            return
        self.store_file_state(state, result)
        if result.get("error") == "missing":
            self.send({"type": "deleted", "root": root, "path": path})
        else:
            self.send(self.file_message("changed", root, path, result))

    def handle_save(self, message):
        root, path, full = self.resolve(message)
        text, base = message.get("text"), message.get("base")
        if not isinstance(text, str) or not (base is None or isinstance(base, str)):
            raise FilesError("invalid window message: text must be a string and base a string or null")
        state = self.opened.get((root, path))
        if state is None:
            raise FilesError(f"file {path} is not open")
        target = os.path.realpath(full)
        try:
            disk = sha256_file(target)
        except OSError as error:
            self.send({"type": "save_error", "root": root, "path": path, "error": error.strerror or str(error)})
            return
        if disk != base:
            self.send({"type": "conflict", "root": root, "path": path, "version": disk})
            return
        try:
            data = encode_text(text, state["eol"], state["bom"])
            try:
                mode = stat.S_IMODE(os.stat(target).st_mode)
            except FileNotFoundError:
                mode = 0o644
            atomic_write(target, data, mode)
        except (OSError, UnicodeError) as error:
            self.send({"type": "save_error", "root": root, "path": path,
                       "error": getattr(error, "strerror", None) or str(error)})
            return
        version = hashlib.sha256(data).hexdigest()
        state["sig"] = state["version"] = version
        self.send({"type": "saved", "root": root, "path": path, "version": version})

    # --- search ---

    def cancel_search(self):
        """Cancels a running search: raises the generation and kills the child. Returns the new generation."""
        with self.search_lock:
            self.search_generation += 1
            process = self.search_process
            if process is not None and process.poll() is None:
                kill_group(process)
            return self.search_generation

    def send_search_result(self, generation, search_id, results=(), truncated=False, error=None):
        """Sends a result when no new `search` came since `generation`; the check and `send` are under one lock."""
        message = {"type": "search_result", "id": search_id, "results": list(results), "truncated": truncated,
                   "error": error}
        results = message["results"]

        def fits(count):
            return len(json.dumps({**message, "results": results[:count]}, ensure_ascii=False)
                       .encode("utf-8")) <= MAX_MESSAGE
        if not fits(len(results)):  # the message must stay under `MAX_MESSAGE`: the last files go
            low, high = 0, len(results) - 1
            while low < high:
                middle = (low + high + 1) // 2
                low, high = (middle, high) if fits(middle) else (low, middle - 1)
            message["results"], message["truncated"] = results[:low], True
        with self.search_lock:
            if generation == self.search_generation:
                self.send(message)

    def handle_search(self, message):
        """Checks the input and starts the search thread; the `Files` thread does not wait. Each message cancels the
        one before."""
        generation = self.cancel_search()
        search_id, query = message.get("id"), message.get("query")
        reply_id = search_id if type(search_id) is int else None
        flags = (message.get("case"), message.get("regex"))
        if type(search_id) is not int or not isinstance(query, str) or not 1 <= len(query) <= QUERY_MAX \
                or not all(type(flag) is bool for flag in flags):
            self.send_search_result(generation, reply_id, error="invalid window message: search needs an integer id, "
                                    f"a query of 1 to {QUERY_MAX} characters, and boolean case and regex")
            return
        request = {"roots": [[item["id"], item["path"]] for item in self.roots() if not item["missing"]],
                   "query": query, "case": flags[0], "regex": flags[1]}
        threading.Thread(target=self.run_search, args=(generation, search_id, request), daemon=True).start()

    def run_search(self, generation, search_id, request):
        """The search thread: starts the child, waits for its result and sends it while `generation` is current."""
        try:
            with self.search_lock:
                if generation != self.search_generation:
                    return
                process = self.search_process = subprocess.Popen(
                    self.search_command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                    env=self.env, start_new_session=True)
            try:
                stdout, stderr = process.communicate(json.dumps(request).encode(), timeout=SEARCH_KILL_S)
            except subprocess.TimeoutExpired:
                kill_group(process)
                stdout, stderr = process.communicate()
                sys.stderr.write(stderr.decode("utf-8", "replace"))
                self.send_search_result(generation, search_id, truncated=True,
                                        error=f"Search stopped after {SEARCH_KILL_S:g} s.")
                return
            finally:
                with self.search_lock:
                    if self.search_process is process:
                        self.search_process = None
            messages = stderr.decode("utf-8", "replace").strip().splitlines()
            sys.stderr.write("".join(f"{line}\n" for line in messages))
            try:
                reply = json.loads(stdout)
                if process.returncode != 0 or not isinstance(reply, dict) or not isinstance(reply["results"], list):
                    raise ValueError
            except (ValueError, KeyError):
                raise RuntimeError(messages[-1] if messages else f"search process exited with {process.returncode}")
            self.send_search_result(generation, search_id, reply["results"], bool(reply.get("truncated")),
                                    reply.get("error"))
        except Exception as error:
            self.send_search_result(generation, search_id, error=f"Search failed: {error}")

    # --- roots of the window ---

    def handle_roots(self, _message):
        self.forget()
        self.send_roots()
        for text in self.startup_errors:
            self.error(text)

    def handle_remove_root(self, message):
        root = message.get("root")
        match = [item for item in self.roots() if item["id"] == root]
        if not isinstance(root, str) or not match or not match[0]["removable"]:
            raise FilesError(f"root {root!r} cannot be removed")
        self.update_settings(lambda fresh: [path for path in fresh if f"added:{path}" != root])
        self.forget(root)
        self.send_roots()

    def handle_add_root(self, message):
        """Checks the path from the window (Panesmith's dialog does not) and adds it as a root."""
        def report(status, error=None):
            reply = {"type": "add_root", "status": status}
            if error:
                reply["error"] = error
                print(f"error: {error}", file=sys.stderr)
            self.send(reply)

        path = message.get("path")
        if not isinstance(path, str) or "\0" in path:
            return report("error", "invalid window message: path must be a string without \\0")
        if not os.path.isabs(path):
            return report("error", f"path {path!r} is not absolute")
        if not os.path.isdir(path):
            return report("error", f"{path} is not an existing folder")
        path = os.path.normpath(path)
        real = os.path.realpath(path)
        if any(os.path.realpath(root["path"]) == real for root in self.roots()):
            return report("exists")
        try:
            saved = self.update_settings(
                lambda fresh: None if any(os.path.realpath(item) == real for item in fresh) else [*fresh, path])
        except OSError as error:
            return report("error", f"cannot write {self.store}: {error.strerror or error}")
        except FilesError as error:
            return report("error", str(error))
        if saved is None:
            return report("exists")
        report("added")
        self.send_roots()

    def handle_tree_width(self, message):
        """Keeps the width of the tree from the window: checks first, then writes."""
        width = message.get("width", KEEP)
        if width is KEEP or (width is not None and not valid_tree_width(width)):
            raise FilesError(
                f"invalid window message: width must be null or an integer from {TREE_WIDTH_MIN} to {TREE_WIDTH_MAX}")
        try:
            self.update_settings(width=width)
        except OSError as error:
            raise FilesError(f"cannot write {self.store}: {error.strerror or error}") from error

    def handle_split(self, message):
        """Keeps the ratio of the splitter from the window: checks first, then writes."""
        split = message.get("split", KEEP)
        if split is KEEP or (split is not None and not valid_split(split)):
            raise FilesError(f"invalid window message: split must be null or a number from {SPLIT_MIN} to {SPLIT_MAX}")
        try:
            self.update_settings(split=split)
        except OSError as error:
            raise FilesError(f"cannot write {self.store}: {error.strerror or error}") from error

    # --- messages of the window ---

    def handle(self, message):
        handlers = {
            "roots": self.handle_roots, "list": self.handle_list, "unwatch": self.handle_unwatch,
            "open": self.handle_open, "close": self.handle_close, "save": self.handle_save,
            "add_root": self.handle_add_root, "remove_root": self.handle_remove_root,
            "tree_width": self.handle_tree_width, "split": self.handle_split, "search": self.handle_search,
        }
        kind = message.get("type") if isinstance(message, dict) else None
        handler = handlers.get(kind) if isinstance(kind, str) else None
        if handler is None:
            self.error("invalid window message")
            return
        try:
            handler(message)
        except FilesError as error:
            self.error(str(error))
        except OSError as error:
            self.error(f"{error.filename or kind}: {error.strerror or error}")
        except UnicodeError:
            self.error("invalid window message: path is not valid text")

    # --- the thread ---

    def post(self, item):
        """From another thread: `("message", a window's message)`, `("sessions", [folders])` or `None` (the end of
        the thread)."""
        self.inbox.put(item)
        try:
            os.write(self.wake_write, b"\0")
        except BlockingIOError:
            pass  # the pipe is full, the thread is awake already

    def dispatch(self, item):
        if item[0] == "message":
            self.handle(item[1])
        elif item[0] == "sessions":
            self.set_sessions(item[1])

    def serve(self):
        """The loop of the `Files` thread: `select` over the watcher and the pipe of `post`; ends at `None`."""
        while True:
            watched = [self.watcher.fd] if self.watcher.fd is not None else []
            ready, _, _ = select.select([self.wake_read, *watched], [], [], self.timeout())
            try:  # one error does not end the thread
                if self.watcher.fd is None or self.watcher.fd in ready:
                    self.on_events()
                if self.wake_read in ready:
                    try:
                        while os.read(self.wake_read, 4096):
                            pass
                    except BlockingIOError:
                        pass
                    while True:
                        try:
                            item = self.inbox.get_nowait()
                        except queue.Empty:
                            break
                        if item is None:
                            self.cancel_search()
                            return
                        self.dispatch(item)
                self.flush()
            except Exception as error:
                self.error(f"internal error: {error!r}")

    def close(self):
        self.cancel_search()
        self.watcher.close()
        for descriptor in (self.wake_read, self.wake_write):
            os.close(descriptor)
'''

SOURCES['git'] = r'''"""Git of the cockpit: the repositories of the agent sessions in the window's layout, as tabs.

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
'''

SOURCES['agents'] = r'''"""The agent sessions of the cockpit's layout: Claude Code sessions in its terminals, their subagents and workflows.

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
'''

SOURCES['main'] = r'''"""The backend of the cockpit window: the agent sessions of its layout, Files and Git.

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
'''


def load():
    package = types.ModuleType("cockpit")
    package.__path__ = []
    sys.modules["cockpit"] = package
    for name, source in SOURCES.items():
        module = types.ModuleType(f"cockpit.{name}")
        module.__file__ = __file__
        sys.modules[module.__name__] = module
        setattr(package, name, module)
        exec(compile(source, f"src/cockpit/{name}.py", "exec"), module.__dict__)


if __name__ == "__main__":
    load()
    sys.exit(sys.modules["cockpit.main"].main(sys.argv, __file__))
