"""Check that every Lambda requirement is pinned and matches the backend lock (02-architecture.md).

In local mode the backend runs the checkin, notifications and search_indexer handlers in-process,
so each package in lambdas/<name>/requirements.txt must be pinned (name==version) and present in
backend/uv.lock at the same version. Run with `make lambdas-deps-check`. Exit 1 on any mismatch.
"""

import re
import sys
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PIN = re.compile(r"^([A-Za-z0-9][A-Za-z0-9._-]*)(\[[^\]]*\])?==([^\s;#]+)")


def normalise(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def backend_versions() -> dict[str, str]:
    lock = tomllib.loads((ROOT / "backend" / "uv.lock").read_text())
    return {normalise(p["name"]): p["version"] for p in lock.get("package", []) if "version" in p}


def main() -> int:
    locked = backend_versions()
    files = sorted((ROOT / "lambdas").glob("*/requirements.txt"))
    if not files:
        sys.stdout.write("lambdas-deps-check: no lambdas/<name>/requirements.txt yet, nothing to check\n")
        return 0
    problems: list[str] = []
    for path in files:
        for number, raw in enumerate(path.read_text().splitlines(), start=1):
            line = raw.split("#", 1)[0].strip()
            if not line or line.startswith("-"):
                continue
            where = f"{path.relative_to(ROOT)}:{number}"
            match = PIN.match(line)
            if match is None:
                problems.append(f"{where}: not pinned with == ({line})")
                continue
            name, version = normalise(match.group(1)), match.group(3)
            if name not in locked:
                problems.append(f"{where}: {name} is not a backend dependency")
            elif locked[name] != version:
                problems.append(f"{where}: {name}=={version}, backend has {locked[name]}")
    for problem in problems:
        sys.stdout.write(f"{problem}\n")
    sys.stdout.write(f"lambdas-deps-check: {len(files)} file(s), {len(problems)} problem(s)\n")
    return 1 if problems else 0


if __name__ == "__main__":
    raise SystemExit(main())
