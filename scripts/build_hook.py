#!/usr/bin/env python3
"""Build trimtok-hook (the native Antigravity hook binary) and vendor it.

The binary ships inside the plugin at `agy-plugin/bin/trimtok-hook(.exe)`,
which is also where the Rust side expects it: `plugin.json` is read from the
exe's grandparent and `scripts/agy_run_compressed.py` from `../scripts/`.
Needs Rust (https://rustup.rs).
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile


def main() -> int:
    """Build -p trimtok-hook in release mode and copy it into agy-plugin/bin."""
    repo = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    workspace = os.path.join(repo, "rust")
    dest_dir = os.path.join(repo, "agy-plugin", "bin")
    exe_name = "trimtok-hook.exe" if sys.platform == "win32" else "trimtok-hook"
    cargo = shutil.which("cargo")
    if not cargo:
        print("error: cargo not found on PATH. Install Rust (https://rustup.rs), then re-run.", file=sys.stderr)
        return 2
    build = subprocess.run([cargo, "build", "--release", "-p", "trimtok-hook"], cwd=workspace)
    if build.returncode != 0:
        return build.returncode
    built = os.path.join(workspace, "target", "release", exe_name)
    if not os.path.exists(built):
        print(f"error: build output missing: {built}", file=sys.stderr)
        return 3
    os.makedirs(dest_dir, exist_ok=True)
    target = os.path.join(dest_dir, exe_name)
    try:
        shutil.copy2(built, target)
    except PermissionError:
        # Windows: a running hook image cannot be overwritten in place, but a
        # rename is allowed; park the old image in the temp dir.
        parked = os.path.join(tempfile.gettempdir(), f"trimtok-hook.{os.getpid()}.locked{os.path.splitext(exe_name)[1]}")
        os.replace(target, parked)
        shutil.copy2(built, target)
        print(f"note: {target} was in use; parked the old binary at {parked}")
    print(f"built -> {target}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
