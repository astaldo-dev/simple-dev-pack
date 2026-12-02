import hashlib
import json
import os
import time

from helpers import ROOT, TempCase
from cockpit import files as files_lib


def sha(data):
    return hashlib.sha256(data).hexdigest()


class FilesCase(TempCase):
    def setUp(self):
        super().setUp()
        self.work = self.base / "work"
        self.work.mkdir()
        (self.work / "a.txt").write_text("one\n")
        self.store = self.base / "window" / "files.json"
        self.out = []

    def make(self, watcher=None):
        search = ["python3", "-I", str(ROOT / "apps" / "cockpit" / "backend.py"), "--search"]
        files = files_lib.Files(self.store, self.out.append, search, watcher=watcher)
        self.addCleanup(files.close)
        files.start()
        return files

    def sent(self, kind):
        return [m for m in self.out if m.get("type") == kind]


class Roots(FilesCase):
    def test_the_folders_of_the_sessions_and_the_added_are_roots(self):
        files = self.make()
        files.set_sessions([str(self.work)])
        roots = self.sent("roots")[-1]["roots"]
        self.assertEqual([r["id"] for r in roots], [f"session:{self.work}"])
        self.assertFalse(roots[0]["removable"])
        other = self.base / "other"
        other.mkdir()
        files.handle({"type": "add_root", "path": str(other)})
        self.assertEqual(self.sent("add_root")[-1]["status"], "added")
        self.assertEqual(json.loads(self.store.read_text())["roots"], [str(other)])
        # The same folder as a session's is listed once.
        files.handle({"type": "add_root", "path": str(self.work)})
        self.assertEqual(self.sent("add_root")[-1]["status"], "exists")
        # Read anew, the added root stays; a session that left takes its root along.
        again = self.make()
        again.handle({"type": "roots"})
        self.assertEqual([r["id"] for r in self.sent("roots")[-1]["roots"]], [f"added:{other}"])

    def test_a_relative_path_or_one_outside_the_root_is_refused(self):
        files = self.make()
        files.set_sessions([str(self.work)])
        files.handle({"type": "open", "root": f"session:{self.work}", "path": "../x"})
        self.assertIn("invalid path", self.sent("files_error")[-1]["error"])
        files.handle({"type": "add_root", "path": "relative"})
        self.assertEqual(self.sent("add_root")[-1]["status"], "error")


class OpenAndSave(FilesCase):
    def test_saves_only_from_the_version_on_disk(self):
        files = self.make()
        files.set_sessions([str(self.work)])
        root = f"session:{self.work}"
        files.handle({"type": "open", "root": root, "path": "a.txt"})
        opened = self.sent("file")[-1]
        self.assertEqual((opened["text"], opened["version"]), ("one\n", sha(b"one\n")))
        files.handle({"type": "save", "root": root, "path": "a.txt", "text": "two\n", "base": opened["version"]})
        self.assertEqual(self.sent("saved")[-1]["version"], sha(b"two\n"))
        self.assertEqual((self.work / "a.txt").read_text(), "two\n")
        files.handle({"type": "save", "root": root, "path": "a.txt", "text": "three\n", "base": opened["version"]})
        self.assertEqual(self.sent("conflict")[-1]["version"], sha(b"two\n"))


class Watching(FilesCase):
    def check_a_change_is_sent(self, watcher):
        files = self.make(watcher)
        files.set_sessions([str(self.work)])
        root = f"session:{self.work}"
        files.handle({"type": "list", "root": root, "path": ""})
        files.handle({"type": "open", "root": root, "path": "a.txt"})
        (self.work / "a.txt").write_text("changed\n")
        (self.work / "b.txt").write_text("new\n")
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and not (self.sent("changed") and len(self.sent("listing")) > 1):
            files.on_events()
            time.sleep(0.05)
            files.flush()
        self.assertEqual(self.sent("changed")[-1]["text"], "changed\n")
        self.assertIn("b.txt", [e["name"] for e in self.sent("listing")[-1]["entries"]])

    def test_the_polling_watcher_sees_changes(self):
        self.check_a_change_is_sent(files_lib.PollWatcher())

    def test_inotify_sees_changes(self):
        if not os.uname().sysname == "Linux":
            self.skipTest("inotify is Linux only")
        self.check_a_change_is_sent(files_lib.Inotify())


class Search(FilesCase):
    def test_finds_a_text_in_the_roots(self):
        files = self.make()
        files.set_sessions([str(self.work)])
        files.handle({"type": "search", "id": 1, "query": "one", "case": False, "regex": False})
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline and not self.sent("search_result"):
            time.sleep(0.05)
        result = self.sent("search_result")[-1]
        self.assertIsNone(result["error"])
        self.assertEqual([(r["path"], r["lines"][0]["line"]) for r in result["results"]], [("a.txt", 1)])
