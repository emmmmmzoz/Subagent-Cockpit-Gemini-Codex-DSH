"""Locate a Python interpreter and launch the Subagent Cockpit MCP server."""

from __future__ import annotations

import argparse
import importlib.util
import os
import shutil
import subprocess
import sys
from collections.abc import MutableMapping, Sequence
from pathlib import Path


def apply_data_dir(args: Sequence[str], env: MutableMapping[str, str]) -> None:
    parser = argparse.ArgumentParser(add_help=False, allow_abbrev=False)
    parser.add_argument("--data-dir", type=Path)
    options, _ = parser.parse_known_args(args)
    if options.data_dir is not None:
        env.setdefault("SUBAGENT_TELEMETRY_DIR", str(options.data_dir.expanduser().resolve()))


def resolve_command(root: Path) -> list[str]:
    server = str(root / "server.py")
    venv_python = root / ".venv" / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    if venv_python.is_file():
        return [str(venv_python), server]
    if sys.executable and importlib.util.find_spec("mcp") is not None:
        return [sys.executable, server]
    if uv := shutil.which("uv"):
        return [uv, "run", "--with", "mcp>=1.6.0", server]
    script = "install.ps1" if os.name == "nt" else "install.sh"
    raise FileNotFoundError(
        f"MCP is unavailable. Run {script} if supplied by your distribution, "
        "install the project requirements into .venv, or install uv and add it to PATH."
    )


def main() -> None:
    args = sys.argv[1:]
    env = os.environ.copy()
    apply_data_dir(args, env)
    try:
        command = resolve_command(Path(__file__).resolve().parent)
        code = subprocess.call([*command, *args], env=env)
    except OSError as exc:
        print(f"Subagent Cockpit: {exc}", file=sys.stderr)
        code = 1
    sys.exit(code)


if __name__ == "__main__":
    main()
