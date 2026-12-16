"""Fail before expensive jobs, without importing runtime plugins or writing bytecode."""
from pathlib import Path
import subprocess

from .selection import ROOT


def check(root: Path = ROOT) -> None:
    paths = subprocess.check_output(
        ["git", "ls-files", "-z", "--cached", "--others", "--exclude-standard", "--", "*.py"],
        cwd=root,
    )
    count = 0
    for raw in paths.split(b"\0"):
        if not raw:
            continue
        path = root / raw.decode("utf-8")
        if path.is_file():
            compile(path.read_bytes(), str(path), "exec", dont_inherit=True)
            count += 1
    if not count:
        raise RuntimeError("No Python sources found")
    print(f"Syntax OK: {count} Python sources")


if __name__ == "__main__":
    check()
