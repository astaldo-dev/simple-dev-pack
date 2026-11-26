# Simple harness

A harness for [Panesmith](https://astaldo.dev): a terminal for your agent
beside **Files & Git**, one window with

- **Files:** open folders, browse, edit and save files with syntax
  highlighting, pretty print JSON and XML, Markdown with a preview, search
  in a file (Ctrl+F) and in everything open (the search at the top, also
  in the commits). Files your agent session (Claude Code, Codex) in a
  terminal reads or changes appear under Session on their own; add others
  by their path.
- **Git:** any repository; a folder opened in Files that is in one gets its
  tab. Local and remote branches, worktrees, stashes and tags on the left
  (it folds away); branches, the graph with the authors' initials and the
  descriptions in three columns you can resize; a commit's details and its
  changed files on the right, and a file's diff in the middle. Check out,
  delete, fetch, pull and push.

Git and Files show one at a time or side by side (Git, Both, Files), with
the divider in the middle.

## Needs

- git and Python 3 on Linux or macOS.

## Layout

- `panesmith-harness.json`: the harness, its apps and its layouts.
- `apps/workspace`: Files & Git, its page (`index.html`) and its backend
  (`backend.py`), which reads and writes files and runs git as you.
- `apps/empty`: a window that holds the place of what comes next.
- `layouts/workspace.json`: the terminal on the left, the two windows on
  the right.

## Develop

- `python3 -m unittest discover -s tests`: the tests of the backend.
- `python3 dev/preview.py --folder <a repository>`: the window in a
  browser at http://127.0.0.1:8765, with its backend, without Panesmith.
