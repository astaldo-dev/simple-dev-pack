import subprocess

from helpers import TempCase
from cockpit import git as git_lib


def git(cwd, *args):
    subprocess.run(["git", "-c", "user.name=T", "-c", "user.email=t@example.com", *args], cwd=cwd, check=True,
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


class Tabs(TempCase):
    def setUp(self):
        super().setUp()
        self.repo = self.base / "repo"
        (self.repo / "src").mkdir(parents=True)
        git(self.repo, "init", "-q", "-b", "main")
        (self.repo / "src" / "a.txt").write_text("a\n")
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-q", "-m", "first")
        git(self.repo, "branch", "feature")
        self.out = []
        self.git = git_lib.Git(self.base / "window" / "git.json", self.out.append)
        self.git.start()

    def sent(self, kind):
        return [m for m in self.out if m.get("type") == kind]

    def test_the_repository_of_a_session_folder_is_a_tab(self):
        self.git.set_roots([{"id": f"session:{self.repo / 'src'}", "path": str(self.repo / "src"), "missing": False}])
        tabs = self.sent("git_tabs")[-1]
        self.assertEqual([(t["path"], t["source"], t["closable"]) for t in tabs["tabs"]], [(str(self.repo), "session", False)])
        self.assertTrue(tabs["ready"])
        self.git.handle({"type": "git_open", "repo": str(self.repo), "limit": 300})
        state = self.sent("git_state")[-1]
        self.assertEqual(state["head"]["branch"], "main")
        self.assertEqual(sorted(b["name"] for b in state["local"]), ["feature", "main"])
        self.assertEqual([c["subject"] if "subject" in c else c.get("message") for c in state["commits"]][:1], ["first"])

    def test_checks_out_a_branch(self):
        self.git.set_roots([{"id": f"session:{self.repo}", "path": str(self.repo), "missing": False}])
        self.git.handle({"type": "git_open", "repo": str(self.repo), "limit": 300})
        self.git.handle({"type": "git_checkout", "repo": str(self.repo), "kind": "local", "name": "feature"})
        action = self.sent("git_action")[-1]
        self.assertTrue(action["ok"], action)
        self.assertEqual(self.sent("git_state")[-1]["head"]["branch"], "feature")

    def test_does_not_delete_a_protected_branch(self):
        self.git.set_roots([{"id": f"session:{self.repo}", "path": str(self.repo), "missing": False}])
        self.git.handle({"type": "git_open", "repo": str(self.repo), "limit": 300})
        self.git.handle({"type": "git_delete_branch", "repo": str(self.repo), "kind": "local", "name": "main", "force": False, "confirmed": True})
        self.assertFalse(self.sent("git_action")[-1]["ok"])
