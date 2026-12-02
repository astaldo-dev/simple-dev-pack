# Simple dev pack

A pack for [Panesmith](https://astaldo.dev): a terminal for your agent beside
a **Cockpit**, one window with

- **Agents:** the Claude Code sessions running in the terminals of the
  cockpit's layout, each a node with its name and state above it (working,
  waiting for input, ⚑ waiting for your permission, ended) and, while it
  runs, its running subagents and workflows to its right as a live graph;
  those that ended fold into `+N finished`, an ended session is only its
  node. Click a session to show its terminal. The size of a node is its
  output tokens. Only Claude Code is known so far, and only sessions running
  in a terminal of the layout; other agents and background sessions do not
  show.
- **Files:** the folders the sessions work in, and folders you add. Browse,
  edit and save files with syntax highlighting, Markdown with a preview and
  Mermaid diagrams, find in a file (Ctrl+F) and in all of them
  (Ctrl+Shift+F).
- **Git:** every repository of those folders, and others you open, as a tab.
  Local and remote branches, worktrees, stashes and tags, the graph with the
  authors' initials, a commit's details and a file's diff. Check out, stash,
  apply, delete, fetch, pull (fast-forward) and push.

The agents graph is on top, Files and Git below it side by side; drag the
dividers, double-click them to make one part fill the window.

## Needs

- Panesmith with `here` in the terminals an app sees.
- git and Python 3 on Linux or macOS.
- Claude Code for the Agents part. It reads Claude Code's files in
  `~/.claude` (the registry of running sessions and their transcripts) and
  never changes them.

The cockpit's backend runs as you, without a sandbox: it reads `~/.claude`,
saves the files you edit and runs git, also with your SSH keys for fetch,
pull and push. Panesmith shows this and asks you before its first window.

## Layout

- `panesmith-pack.json`: the pack, its app and its layout.
- `apps/cockpit`: the window (`index.html`) and its backend (`backend.py`,
  written by `dev/bundle.py` from `src/cockpit`; change it there).
- `layouts/cockpit.json`: the terminal on the left, the cockpit on the
  right.

## Develop

- `python3 dev/bundle.py`: writes `apps/cockpit/backend.py` after a change in
  `src/cockpit`.
- `python3 -m unittest discover -s tests` and `node --test tests/*.test.mjs`:
  the tests, among them that the bundle is current.
- `python3 dev/preview.py --folder <a repository> --terminals '[{"id":
  "t1", "shell": <the pid of the shell claude runs in>}]'`: the cockpit in a
  browser at http://127.0.0.1:8765, with its backend, without Panesmith.
