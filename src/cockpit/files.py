"""Files of the cockpit: the folders of the agent sessions in the window's layout and the folders the user added.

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
