"""Tests of the backend of Files & Git: python3 -m unittest discover -s tests"""

import json
import os
import subprocess
import sys
import tempfile
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "apps", "workspace"))

import backend  # noqa: E402


def run(cwd, *args):
    env = dict(os.environ, GIT_AUTHOR_DATE="2026-01-01T10:00:00", GIT_COMMITTER_DATE="2026-01-01T10:00:00")
    subprocess.run(["git"] + list(args), cwd=cwd, check=True, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE)


def head(cwd):
    return subprocess.run(["git", "rev-parse", "HEAD"], cwd=cwd, check=True, stdout=subprocess.PIPE).stdout.decode().strip()


class Repository(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.repo = os.path.realpath(self.tmp.name)
        r = self.repo
        run(r, "init", "-q", "-b", "main")
        run(r, "config", "user.name", "Ada Lovelace")
        run(r, "config", "user.email", "ada@example.test")
        run(r, "config", "commit.gpgsign", "false")
        with open(os.path.join(r, "a.txt"), "w") as f:
            f.write("one\ntwo\n")
        run(r, "add", ".")
        run(r, "commit", "-q", "-m", "First")
        self.first = head(r)
        run(r, "switch", "-q", "-c", "feature")
        with open(os.path.join(r, "a.txt"), "w") as f:
            f.write("one\nthree\n")
        os.mkdir(os.path.join(r, "src"))
        with open(os.path.join(r, "src", "b.py"), "w") as f:
            f.write("print('needle')\n")
        run(r, "add", ".")
        run(r, "commit", "-q", "-m", "Feature work", "-m", "The body.")
        self.feature = head(r)
        run(r, "switch", "-q", "main")
        run(r, "merge", "-q", "--no-ff", "-m", "Merge feature", "feature")
        self.merge = head(r)
        run(r, "tag", "v1")

    def tearDown(self):
        self.tmp.cleanup()

    def test_refs_lists_branches_tags_worktrees_and_stashes(self):
        with open(os.path.join(self.repo, "a.txt"), "a") as f:
            f.write("wip\n")
        run(self.repo, "stash", "push", "-q", "-m", "later")
        refs = backend.op_refs({"repo": self.repo})
        self.assertEqual(refs["branch"], "main")
        self.assertEqual({b["name"] for b in refs["local"]}, {"main", "feature"})
        self.assertTrue(next(b for b in refs["local"] if b["name"] == "main")["head"])
        self.assertEqual(refs["tags"], [{"name": "v1", "commit": self.merge}])
        self.assertEqual(len(refs["worktrees"]), 1)
        self.assertEqual(os.path.realpath(refs["worktrees"][0]["path"]), self.repo)
        self.assertEqual(len(refs["stashes"]), 1)
        self.assertIn("later", refs["stashes"][0]["subject"])

    def test_log_has_the_graph_and_a_stash_with_one_parent(self):
        with open(os.path.join(self.repo, "a.txt"), "a") as f:
            f.write("wip\n")
        run(self.repo, "stash", "push", "-q")
        log = backend.op_log({"repo": self.repo})["commits"]
        hashes = [c["hash"] for c in log]
        self.assertIn(self.merge, hashes)
        merge = next(c for c in log if c["hash"] == self.merge)
        self.assertEqual(len(merge["parents"]), 2)
        self.assertEqual(merge["author"], "Ada Lovelace")
        stash = next(c for c in log if c.get("stash"))
        self.assertEqual(stash["parents"], [self.merge])
        self.assertFalse([c for c in log if c["subject"].startswith("index on")], "no index commit of the stash")

    def test_commit_shows_its_files_against_its_first_parent(self):
        detail = backend.op_commit({"repo": self.repo, "commit": self.feature})
        self.assertEqual(detail["message"], "Feature work\n\nThe body.")
        files = {f["path"]: f for f in detail["files"]}
        self.assertEqual(files["a.txt"]["status"], "M")
        self.assertEqual((files["a.txt"]["added"], files["a.txt"]["removed"]), (1, 1))
        self.assertEqual(files["src/b.py"]["status"], "A")
        merge = backend.op_commit({"repo": self.repo, "commit": self.merge})
        self.assertEqual({f["path"] for f in merge["files"]}, {"a.txt", "src/b.py"})
        root = backend.op_commit({"repo": self.repo, "commit": self.first})
        self.assertEqual([f["path"] for f in root["files"]], ["a.txt"])

    def test_diff_of_one_file(self):
        diff = backend.op_diff({"repo": self.repo, "commit": self.feature, "path": "a.txt"})["diff"]
        self.assertIn("-two", diff)
        self.assertIn("+three", diff)
        root = backend.op_diff({"repo": self.repo, "commit": self.first, "path": "a.txt"})["diff"]
        self.assertIn("+one", root)

    def test_checkout_and_delete_a_branch(self):
        backend.op_checkout({"repo": self.repo, "branch": "feature"})
        self.assertEqual(backend.op_refs({"repo": self.repo})["branch"], "feature")
        backend.op_checkout({"repo": self.repo, "branch": "main"})
        run(self.repo, "branch", "lonely", self.first)
        run(self.repo, "switch", "-q", "lonely")
        with open(os.path.join(self.repo, "c.txt"), "w") as f:
            f.write("c")
        run(self.repo, "add", ".")
        run(self.repo, "commit", "-q", "-m", "Lonely")
        run(self.repo, "switch", "-q", "main")
        self.assertEqual(backend.op_delete_branch({"repo": self.repo, "branch": "lonely"}), {"unmerged": True})
        backend.op_delete_branch({"repo": self.repo, "branch": "lonely", "force": True})
        backend.op_delete_branch({"repo": self.repo, "branch": "feature"})
        self.assertEqual([b["name"] for b in backend.op_refs({"repo": self.repo})["local"]], ["main"])

    def test_push_and_pull_with_a_remote(self):
        with tempfile.TemporaryDirectory() as remote, tempfile.TemporaryDirectory() as other:
            run(remote, "init", "-q", "--bare", "-b", "main")
            run(self.repo, "remote", "add", "origin", remote)
            backend.op_push({"repo": self.repo})
            refs = backend.op_refs({"repo": self.repo})
            self.assertEqual(next(b for b in refs["local"] if b["head"])["upstream"], "origin/main")
            run(other, "clone", "-q", remote, ".")
            run(other, "config", "user.name", "Bob")
            run(other, "config", "user.email", "bob@example.test")
            run(other, "config", "commit.gpgsign", "false")
            with open(os.path.join(other, "d.txt"), "w") as f:
                f.write("d")
            run(other, "add", ".")
            run(other, "commit", "-q", "-m", "From Bob")
            run(other, "push", "-q")
            backend.op_fetch({"repo": self.repo})
            self.assertEqual(next(b for b in backend.op_refs({"repo": self.repo})["local"] if b["head"])["behind"], 1)
            backend.op_pull({"repo": self.repo})
            self.assertTrue(os.path.exists(os.path.join(self.repo, "d.txt")))
            run(self.repo, "branch", "gone-soon")
            run(self.repo, "push", "-q", "origin", "gone-soon")
            backend.op_delete_branch({"repo": self.repo, "branch": "origin/gone-soon", "remote": True})
            backend.op_fetch({"repo": self.repo})
            self.assertNotIn("origin/gone-soon", [b["name"] for b in backend.op_refs({"repo": self.repo})["remote"]])

    def test_repo_of_a_folder_inside(self):
        self.assertEqual(os.path.realpath(backend.op_repo({"path": os.path.join(self.repo, "src")})["repo"]), self.repo)
        with tempfile.TemporaryDirectory() as plain:
            self.assertIsNone(backend.op_repo({"path": plain})["repo"])

    def test_rejects_options_as_branches_and_commits(self):
        for bad in ("-D", "--force", "a b", "x..y", ""):
            with self.assertRaises(backend.Failure):
                backend.op_checkout({"repo": self.repo, "branch": bad})
        with self.assertRaises(backend.Failure):
            backend.op_commit({"repo": self.repo, "commit": "--all"})


class Files(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = os.path.realpath(self.tmp.name)
        os.makedirs(os.path.join(self.dir, "sub"))
        os.makedirs(os.path.join(self.dir, "node_modules", "x"))
        with open(os.path.join(self.dir, "sub", "notes.md"), "w") as f:
            f.write("# Title\nA needle here.\n")
        with open(os.path.join(self.dir, "node_modules", "x", "i.js"), "w") as f:
            f.write("needle")
        with open(os.path.join(self.dir, "bin.dat"), "wb") as f:
            f.write(b"\0needle")

    def tearDown(self):
        self.tmp.cleanup()

    def test_list_read_and_write(self):
        listed = backend.op_list({"path": self.dir})["entries"]
        self.assertEqual([e["name"] for e in listed], ["node_modules", "sub", "bin.dat"])
        path = os.path.join(self.dir, "sub", "notes.md")
        read = backend.op_read({"path": path})
        self.assertEqual(read["text"], "# Title\nA needle here.\n")
        self.assertTrue(backend.op_read({"path": os.path.join(self.dir, "bin.dat")})["binary"])
        written = backend.op_write({"path": path, "text": "new", "mtime": read["mtime"]})
        self.assertNotIn("changed", written)
        time.sleep(0.01)
        with open(path, "w") as f:
            f.write("by the agent")
        os.utime(path, (time.time() + 5, time.time() + 5))
        self.assertTrue(backend.op_write({"path": path, "text": "mine", "mtime": written["mtime"]})["changed"])
        backend.op_write({"path": path, "text": "mine", "mtime": written["mtime"], "force": True})
        with open(path) as f:
            self.assertEqual(f.read(), "mine")

    def test_relative_paths_are_refused(self):
        with self.assertRaises(backend.Failure):
            backend.op_read({"path": "sub/notes.md"})

    def test_search_skips_dependencies_and_binaries(self):
        found = backend.op_search({"query": "NEEDLE", "roots": [self.dir]})
        self.assertEqual([(os.path.basename(m["path"]), m["line"]) for m in found["matches"]], [("notes.md", 2)])
        self.assertEqual(found["matches"][0]["column"], 2)
        names = backend.op_search({"query": "notes", "roots": [self.dir]})["names"]
        self.assertEqual([os.path.basename(n) for n in names], ["notes.md"])
        self.assertEqual(backend.op_search({"query": "NEEDLE", "case": True, "roots": [self.dir]})["matches"], [])
        regex = backend.op_search({"query": "ne+dle", "regex": True, "roots": [self.dir]})["matches"]
        self.assertEqual(len(regex), 1)


class Sessions(unittest.TestCase):
    def test_reads_the_files_of_a_claude_transcript(self):
        with tempfile.TemporaryDirectory() as home, tempfile.TemporaryDirectory() as work:
            old_home = os.environ.get("HOME")
            self.addCleanup(lambda: os.environ.__setitem__("HOME", old_home) if old_home else os.environ.pop("HOME", None))
            os.environ["HOME"] = home
            folder = os.path.realpath(work)
            projects = os.path.join(home, ".claude", "projects", "".join(c if c.isalnum() else "-" for c in folder))
            os.makedirs(projects)
            lines = [
                {"type": "assistant", "message": {"content": [{"type": "tool_use", "name": "Read", "input": {"file_path": folder + "/a.py"}}]}},
                {"type": "assistant", "message": {"content": [{"type": "tool_use", "name": "Edit", "input": {"file_path": folder + "/b.py"}}]}},
                {"type": "assistant", "message": {"content": [{"type": "tool_use", "name": "Read", "input": {"file_path": folder + "/b.py"}}]}},
                {"type": "user", "message": {"content": "hello"}},
            ]
            with open(os.path.join(projects, "s.jsonl"), "w") as f:
                for line in lines:
                    f.write(json.dumps(line) + "\n")
            sent = []
            original = backend.send
            backend.send = sent.append
            try:
                s = backend.Sessions()
                s.watch([{"id": "t1", "name": "lead", "dir": folder, "program": "claude"}])
            finally:
                backend.send = original
            files = {f["path"]: f["kind"] for f in sent[-1]["files"]}
            self.assertEqual(files, {folder + "/a.py": "read", folder + "/b.py": "changed"})
            self.assertEqual(sent[-1]["files"][0]["terminal"], "lead")


class Protocol(unittest.TestCase):
    def test_answers_each_request_on_one_line(self):
        program = os.path.join(HERE, "..", "apps", "workspace", "backend.py")
        with tempfile.TemporaryDirectory() as d:
            p = subprocess.Popen([sys.executable, program], stdin=subprocess.PIPE, stdout=subprocess.PIPE, cwd=d)
            lines = [{"id": 1, "op": "list", "path": d}, {"id": 2, "op": "nope"}, {"panesmith": {"id": 9, "ok": True}}, {"id": 3, "op": "read", "path": "relative"}]
            out, _ = p.communicate(("\n".join(json.dumps(l) for l in lines) + "\n").encode(), timeout=20)
        answers = {m["id"]: m for m in map(json.loads, out.decode().splitlines()) if "id" in m}
        self.assertTrue(answers[1]["ok"])
        self.assertEqual(answers[1]["result"]["entries"], [])
        self.assertFalse(answers[2]["ok"])
        self.assertIn("not absolute", answers[3]["error"])
        self.assertNotIn(9, answers)


if __name__ == "__main__":
    unittest.main()
