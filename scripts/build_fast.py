#!/usr/bin/env python3
"""Build trimtok_fast for this interpreter.

Rust owns selected hot-path batches and six pruner APIs; see rust/PORT_PLAN.md.
Those APIs have no Python implementation fallback. Other pipeline layers remain
Python. If the vendored extension is missing or ABI-mismatched, build it here
(needs Rust: https://rustup.rs). Output follows sysconfig EXT_SUFFIX.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import sysconfig
import tempfile


def main() -> int:
    repo = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    # Cargo workspace at rust/: one shared target dir, adapter is the
    # `trimtok_fast` package inside it.
    workspace = os.path.join(repo, "rust")
    dest_dir = os.path.join(repo, "trimtok")
    ext_suffix = sysconfig.get_config_var("EXT_SUFFIX") or ".so"
    cargo = shutil.which("cargo")
    if not cargo:
        print("error: cargo not found on PATH. Install Rust (https://rustup.rs), then re-run.", file=sys.stderr)
        return 2
    # pyo3's build script must target the interpreter running this script, not
    # whatever `python` happens to be first on PATH.
    env = dict(os.environ)
    env["PYO3_PYTHON"] = sys.executable
    build = subprocess.run([cargo, "build", "--release", "-p", "trimtok_fast"], cwd=workspace, env=env)
    if build.returncode != 0:
        return build.returncode
    dll_ext = ".dll" if sys.platform == "win32" else ".so"
    built = os.path.join(workspace, "target", "release", f"trimtok_fast{dll_ext}")
    if not os.path.exists(built):
        print(f"error: build output missing: {built}", file=sys.stderr)
        return 3
    target = os.path.join(dest_dir, f"trimtok_fast{ext_suffix}")
    try:
        shutil.copy2(built, target)
    except PermissionError:
        # Windows: a process that already imported trimtok_fast keeps the old
        # image mapped, so it cannot be overwritten in place (WinError 32). A
        # rename is allowed, so park the locked image in the OS temp dir and put
        # the new one in place; the holder keeps running on its old image until
        # it restarts.
        parked = os.path.join(
            tempfile.gettempdir(), f"trimtok_fast.{os.getpid()}.locked{ext_suffix}"
        )
        os.replace(target, parked)
        shutil.copy2(built, target)
        print(f"note: {target} was mapped by another process; parked the old image at {parked}")
        print("      that process keeps the old extension until it restarts.")
    print(f"built -> {target}")
    print("verify: python -c \"from trimtok import trimtok_fast; print(trimtok_fast.is_exempt('port 8080'))\"")
    return 0


if __name__ == "__main__":
    sys.exit(main())
