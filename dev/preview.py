#!/usr/bin/env python3
"""Shows an app of this pack in a browser, without Panesmith, while you
work on it: python3 dev/preview.py [app] [--folder DIR] [--terminals JSON] [--port N]

It serves the app's document at http://127.0.0.1:8765 with a stand-in for
`window.panesmith`: its backend runs here, in a temporary folder as its
window's folder, and talks to the page; the memory lives while the preview
runs, the folder dialog answers --folder and the terminals are the ones in
--terminals (a JSON list, each in the window's layout), for the page and for
the backend's `terminals` request. E.g. the terminal of a Claude Code
session: --terminals '[{"id": "t1", "name": "lead", "shell": <the pid of the
shell claude runs in>}]'. Only for development; in Panesmith the real
interface takes its place.
"""

import argparse
import json
import os
import queue
import subprocess
import sys
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

SHIM = """<script>
(() => {
  const post = (path, body) => fetch(path, { method: "POST", body: JSON.stringify(body) }).then((r) => r.json());
  const messages = [], exits = [];
  const events = new EventSource("/events");
  events.onmessage = (e) => { const m = JSON.parse(e.data); messages.forEach((f) => f(m)); };
  events.addEventListener("exit", (e) => exits.forEach((f) => f(JSON.parse(e.data))));
  window.panesmith = Object.freeze({
    params: null,
    memory: { load: () => post("/memory/load", null), save: (text) => post("/memory/save", String(text)) },
    pickFolder: () => post("/folder", null),
    terminals: { list: () => post("/terminals", null), show: () => Promise.resolve() },
    backend: {
      send: (m) => post("/send", m).then(() => undefined),
      onMessage: (f) => messages.push(f),
      onExit: (f) => exits.push(f),
    },
  });
})();
</script>
"""


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("app", nargs="?", default="cockpit")
    parser.add_argument("--folder", default=os.getcwd())
    parser.add_argument("--terminals", default="[]")
    parser.add_argument("--memory", default=None, help="the saved memory to start with")
    parser.add_argument("--port", type=int, default=8765)
    args = parser.parse_args()
    app_dir = os.path.join(ROOT, "apps", args.app)
    with open(os.path.join(app_dir, "panesmith-app.json")) as f:
        manifest = json.load(f)
    terminals = [{"here": True, "idle": False, **item} for item in json.loads(args.terminals)]
    outbox = queue.Queue()
    memory = {"text": args.memory}
    backend = None
    lock = threading.Lock()
    if manifest.get("backend"):
        folder = tempfile.mkdtemp(prefix="pack-preview-")
        backend = subprocess.Popen([sys.executable, os.path.join(app_dir, manifest["backend"])], cwd=folder,
                                   stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, bufsize=1)

        def pump():
            for line in backend.stdout:
                try:
                    message = json.loads(line)
                except ValueError:
                    message = None
                if isinstance(message, dict) and set(message) == {"panesmith"}:
                    # A request of the backend to Panesmith: only `terminals` is answered here.
                    request = message["panesmith"]
                    answer = {"id": request.get("id"), "ok": request.get("op") == "terminals"}
                    if answer["ok"]:
                        answer["terminals"] = terminals
                    else:
                        answer["error"] = "the preview answers only terminals"
                    with lock:
                        backend.stdin.write(json.dumps({"panesmith": answer}) + "\n")
                        backend.stdin.flush()
                    continue
                outbox.put(("message", line.strip()))
            outbox.put(("exit", json.dumps({"code": backend.wait(), "error": None})))

        threading.Thread(target=pump, daemon=True).start()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def reply(self, value, kind="application/json"):
            body = value if isinstance(value, bytes) else json.dumps(value).encode()
            self.send_response(200)
            self.send_header("Content-Type", kind)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            if self.path == "/":
                with open(os.path.join(app_dir, manifest["html"]), encoding="utf-8") as f:
                    html = f.read()
                at = html.find("<script")
                at = at if at >= 0 else html.find("</head>")
                self.reply((html[:at] + SHIM + html[at:]).encode(), "text/html; charset=utf-8")
            elif self.path == "/events":
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Cache-Control", "no-cache")
                self.end_headers()
                while True:
                    kind, data = outbox.get()
                    try:
                        if kind == "exit":
                            self.wfile.write(("event: exit\ndata: %s\n\n" % data).encode())
                        else:
                            self.wfile.write(("data: %s\n\n" % data).encode())
                        self.wfile.flush()
                    except OSError:
                        outbox.put((kind, data))
                        return
            else:
                self.send_error(404)

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or "null")
            if self.path == "/send" and backend:
                with lock:
                    backend.stdin.write(json.dumps(body) + "\n")
                    backend.stdin.flush()
                self.reply(None)
            elif self.path == "/memory/load":
                self.reply(memory["text"])
            elif self.path == "/memory/save":
                memory["text"] = body
                self.reply(None)
            elif self.path == "/folder":
                self.reply(os.path.abspath(args.folder))
            elif self.path == "/terminals":
                self.reply(terminals)
            else:
                self.send_error(404)

    print("http://127.0.0.1:%d" % args.port, flush=True)
    ThreadingHTTPServer(("127.0.0.1", args.port), Handler).serve_forever()


if __name__ == "__main__":
    main()
