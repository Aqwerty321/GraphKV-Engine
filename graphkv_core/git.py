"""graphkv_core.git: moved verbatim from mcp-server/server.py (no behaviour change)."""
from __future__ import annotations

import subprocess
from pathlib import Path


def git_heat_scores(root: Path, limit: int = 240) -> dict[str, tuple[int, int]]:
    try:
        completed = subprocess.run(
            ["git", "log", f"-n{limit}", "--name-only", "--format=__GRAPHKV_TS__%ct"],
            cwd=root,
            text=True,
            capture_output=True,
            timeout=1.0,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return {}
    if completed.returncode != 0:
        return {}
    heat: dict[str, tuple[int, int]] = {}
    commit_timestamp = 0
    for raw_line in completed.stdout.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if line.startswith("__GRAPHKV_TS__"):
            try:
                commit_timestamp = int(line.removeprefix("__GRAPHKV_TS__"))
            except ValueError:
                commit_timestamp = 0
            continue
        latest_timestamp, touches = heat.get(line, (0, 0))
        heat[line] = (max(latest_timestamp, commit_timestamp), touches + 1)
    return heat
