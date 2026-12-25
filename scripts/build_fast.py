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


def _cargo_cdylib_name() -> str:
    """Return the platform-specific cdylib filename emitted by Cargo."""
    if sys.platform == "win32":
        return "trimtok_fast.dll"
    if sys.platform == "darwin":
        return "libtrimtok_fast.dylib"
    return "libtrimtok_fast.so"


def _abi3_target_name() -> str:
    """Return the universal abi3 extension filename loaded by Python 3.10+."""
    if sys.platform == "win32":
        return "trimtok_fast.pyd"
    return "trimtok_fast.abi3.so"


def _park_or_remove(path: str) -> None:
    """Remove a file, parking it in the OS temp dir if locked on Windows."""
    if not os.path.exists(path):
        return
    try:
        os.remove(path)
    except PermissionError:
        parked = os.path.join(
            tempfile.gettempdir(),
            f"{os.path.basename(path)}.{os.getpid()}.locked",
        )
        os.replace(path, parked)
        print(f"note: {path} was mapped by another process; parked at {parked}")


def main() -> int:
    repo = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    # Cargo workspace at rust/: one shared target dir, adapter is the
    # `trimtok_fast` package inside it.
    workspace = os.path.join(repo, "rust")
    dest_dir = os.path.join(repo, "trimtok")
    cargo = shutil.which("cargo")
    if not cargo:
        print("error: cargo not found on PATH. Install Rust (https://rustup.rs), then re-run.", file=sys.stderr)
        return 2
    # pyo3's build script must target the interpreter running this script, not
    # whatever `python` happens to be first on PATH.
    env = dict(os.environ)
    env["PYO3_PYTHON"] = sys.executable
    if sys.platform == "darwin":
        # macOS cdylibs built directly with cargo need dynamic_lookup for CPython symbols.
        existing = env.get("RUSTFLAGS", "").strip()
        flag = "-C link-arg=-undefined -C link-arg=dynamic_lookup"
        if "dynamic_lookup" not in existing:
            env["RUSTFLAGS"] = f"{existing} {flag}".strip()
    build = subprocess.run([cargo, "build", "--release", "-p", "trimtok_fast"], cwd=workspace, env=env)
    if build.returncode != 0:
        return build.returncode
    built = os.path.join(workspace, "target", "release", _cargo_cdylib_name())
    if not os.path.exists(built):
        print(f"error: build output missing: {built}", file=sys.stderr)
        return 3
    target_name = _abi3_target_name()
    target = os.path.join(dest_dir, target_name)
    # Remove any legacy version-pinned extension (e.g. trimtok_fast.cp314-win_amd64.pyd)
    # so it does not shadow the universal abi3 binary.
    for entry in os.listdir(dest_dir):
        if entry == target_name:
            continue
        if entry.startswith("trimtok_fast.") and entry.endswith((".pyd", ".so")):
            _park_or_remove(os.path.join(dest_dir, entry))
    try:
        shutil.copy2(built, target)
    except PermissionError:
        # Windows: a process that already imported trimtok_fast keeps the old
        # image mapped, so it cannot be overwritten in place (WinError 32). A
        # rename is allowed, so park the locked image in the OS temp dir and put
        # the new one in place; the holder keeps running on its old image until
        # it restarts.
        parked = os.path.join(
            tempfile.gettempdir(), f"trimtok_fast.{os.getpid()}.locked{os.path.splitext(target_name)[1]}"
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
