#!/usr/bin/env python3
"""Writes apps/cockpit/backend.py from src/cockpit: Panesmith installs one file as an app's backend, so the modules go
into it as texts, each loaded as a module of its own. `python3 dev/bundle.py --check` fails when the file is old."""

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
MODULES = ("files", "git", "agents", "main")
TARGET = ROOT / "apps" / "cockpit" / "backend.py"

HEAD = '''#!/usr/bin/env python3
"""The backend of the cockpit window (Simple dev pack): the agent sessions of its layout, Files and Git.

Written by dev/bundle.py from src/cockpit; change it there. Each module below is loaded as a module of its own."""

import sys
import types

SOURCES = {}
'''

TAIL = '''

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
'''


def bundle():
    parts = [HEAD]
    for name in MODULES:
        source = (ROOT / "src" / "cockpit" / f"{name}.py").read_text(encoding="utf-8")
        if "'''" in source or source.endswith("\\\\"):
            raise SystemExit(f"src/cockpit/{name}.py cannot go into a raw string: it has ''' or ends with a backslash")
        parts.append(f"\nSOURCES[{name!r}] = r'''{source}'''\n")
    parts.append(TAIL)
    return "".join(parts)


def main(argv):
    text = bundle()
    if argv[1:] == ["--check"]:
        if not TARGET.exists() or TARGET.read_text(encoding="utf-8") != text:
            print(f"{TARGET.relative_to(ROOT)} is old: run python3 dev/bundle.py", file=sys.stderr)
            return 1
        return 0
    TARGET.parent.mkdir(parents=True, exist_ok=True)
    TARGET.write_text(text, encoding="utf-8")
    TARGET.chmod(0o755)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
