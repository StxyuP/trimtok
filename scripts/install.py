#!/usr/bin/env python3
"""Cross-platform one-shot installer for trimtok (no Rust required when prebuilts exist).

Usage:
    python scripts/install.py
    python scripts/install.py --tag v5.15.0
    python scripts/install.py --no-agy
    python scripts/install.py --force-download

What it does:
    1. Detects OS/arch and downloads matching prebuilt binaries (`trimtok_fast` abi3 +
       `trimtok-hook`) from GitHub Releases when missing or mismatched.
    2. Falls back to local Cargo builds (`build_fast.py` + `build_hook.py`) if no
       prebuilt release asset is available for this platform.
    3. Installs Python runtime dependencies from `requirements.txt`.
    4. Installs the Antigravity plugin via `agy plugin install ./agy-plugin` if `agy` is on PATH.
"""

from __future__ import annotations

import argparse
import hashlib
import os
import platform
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile
import urllib.error
import urllib.request
import zipfile

DEFAULT_REPO = "StxyuP/trimtok"
ALLOWLIST = {
    "trimtok/trimtok_fast.pyd",
    "trimtok/trimtok_fast.abi3.so",
    "agy-plugin/bin/trimtok-hook.exe",
    "agy-plugin/bin/trimtok-hook",
}


def detect_target() -> tuple[str, str] | None:
    """Return (target_slug, archive_ext) or None if unsupported."""
    sys_name = platform.system().lower()
    machine = platform.machine().lower()
    if machine in ("amd64", "x86_64", "x64"):
        arch = "x86_64"
    elif machine in ("arm64", "aarch64"):
        arch = "arm64"
    else:
        return None

    if sys_name == "windows" and arch == "x86_64":
        return ("windows-x86_64", "zip")
    if sys_name == "darwin" and arch in ("arm64", "x86_64"):
        return (f"macos-{arch}", "tar.gz")
    if sys_name == "linux" and arch == "x86_64":
        return ("linux-x86_64", "tar.gz")
    return None


def _can_import_fast(repo: str) -> bool:
    """Return True if trimtok.trimtok_fast imports cleanly in a subprocess."""
    proc = subprocess.run(
        [sys.executable, "-c", "from trimtok import trimtok_fast; assert trimtok_fast.is_exempt('port 8080')"],
        cwd=repo,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    return proc.returncode == 0


def _hook_path(repo: str) -> str:
    exe = "trimtok-hook.exe" if sys.platform == "win32" else "trimtok-hook"
    return os.path.join(repo, "agy-plugin", "bin", exe)


def _install_file(src: str, dst: str) -> None:
    """Copy src -> dst, parking locked Windows images in temp dir if needed."""
    os.makedirs(os.path.dirname(dst), exist_ok=True)
    try:
        shutil.copy2(src, dst)
    except PermissionError:
        parked = os.path.join(
            tempfile.gettempdir(),
            f"{os.path.basename(dst)}.{os.getpid()}.locked",
        )
        os.replace(dst, parked)
        shutil.copy2(src, dst)
        print(f"note: parked locked file at {parked}")


def _cleanup_legacy_fast(repo: str) -> None:
    """Remove old version-pinned trimtok_fast.cp* binaries so abi3 is loaded."""
    dest_dir = os.path.join(repo, "trimtok")
    keep = "trimtok_fast.pyd" if sys.platform == "win32" else "trimtok_fast.abi3.so"
    for entry in os.listdir(dest_dir):
        if entry == keep:
            continue
        if entry.startswith("trimtok_fast.") and entry.endswith((".pyd", ".so")):
            path = os.path.join(dest_dir, entry)
            try:
                os.remove(path)
            except PermissionError:
                parked = os.path.join(tempfile.gettempdir(), f"{entry}.{os.getpid()}.locked")
                os.replace(path, parked)


def _download_bytes(url: str, timeout: int = 30) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": "trimtok-installer/1.0"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read()


def _verify_sha256(data: bytes, asset_name: str, base_url: str) -> None:
    """Verify asset SHA-256 against SHA256SUMS.txt if published alongside the release."""
    try:
        sums_raw = _download_bytes(f"{base_url}/SHA256SUMS.txt", timeout=15).decode("utf-8", "replace")
    except (urllib.error.URLError, OSError):
        return
    expected = None
    for line in sums_raw.splitlines():
        parts = line.strip().split()
        if len(parts) >= 2 and parts[1].lstrip("*") == asset_name:
            expected = parts[0].lower()
            break
    if expected:
        actual = hashlib.sha256(data).hexdigest().lower()
        if actual != expected:
            raise RuntimeError(f"SHA-256 mismatch for {asset_name}: expected {expected}, got {actual}")
        print(f"[ok] SHA-256 verified for {asset_name}")


def _extract_archive(archive_path: str, archive_ext: str, repo: str) -> list[str]:
    """Safely extract only allowlisted binary paths into repo."""
    extracted: list[str] = []
    with tempfile.TemporaryDirectory(prefix="trimtok-install-") as tmp:
        if archive_ext == "zip":
            with zipfile.ZipFile(archive_path, "r") as zf:
                for info in zf.infolist():
                    norm = info.filename.replace("\\", "/").lstrip("./")
                    if norm not in ALLOWLIST:
                        continue
                    out_tmp = os.path.join(tmp, os.path.basename(norm))
                    with zf.open(info) as src, open(out_tmp, "wb") as dst:
                        shutil.copyfileobj(src, dst)
                    dest = os.path.join(repo, *norm.split("/"))
                    _install_file(out_tmp, dest)
                    extracted.append(norm)
        else:
            with tarfile.open(archive_path, "r:gz") as tf:
                for member in tf.getmembers():
                    if not member.isfile():
                        continue
                    norm = member.name.replace("\\", "/").lstrip("./")
                    if norm not in ALLOWLIST:
                        continue
                    out_tmp = os.path.join(tmp, os.path.basename(norm))
                    src = tf.extractfile(member)
                    if src is None:
                        continue
                    with src, open(out_tmp, "wb") as dst:
                        shutil.copyfileobj(src, dst)
                    dest = os.path.join(repo, *norm.split("/"))
                    _install_file(out_tmp, dest)
                    extracted.append(norm)

    hook = _hook_path(repo)
    if sys.platform != "win32" and os.path.exists(hook):
        mode = os.stat(hook).st_mode
        os.chmod(hook, mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    _cleanup_legacy_fast(repo)
    return extracted


def download_prebuilt(repo_dir: str, gh_repo: str, tag: str | None) -> bool:
    """Download and extract prebuilt binaries from GitHub Releases. Returns True on success."""
    target_info = detect_target()
    if not target_info:
        print(f"[info] No prebuilt target defined for {platform.system()}/{platform.machine()}")
        return False
    target, ext = target_info
    asset_name = f"trimtok-{target}.{ext}"
    if tag:
        base_url = f"https://github.com/{gh_repo}/releases/download/{tag}"
    else:
        base_url = f"https://github.com/{gh_repo}/releases/latest/download"
    url = f"{base_url}/{asset_name}"
    print(f"[download] {url}")
    try:
        data = _download_bytes(url)
    except urllib.error.HTTPError as exc:
        print(f"[warn] Prebuilt asset unavailable (HTTP {exc.code}); will fall back to local Rust build.")
        return False
    except (urllib.error.URLError, OSError) as exc:
        print(f"[warn] Download failed ({exc}); will fall back to local Rust build.")
        return False

    _verify_sha256(data, asset_name, base_url)
    with tempfile.NamedTemporaryFile(suffix=f".{ext}", delete=False) as tf:
        tf.write(data)
        tmp_archive = tf.name
    try:
        extracted = _extract_archive(tmp_archive, ext, repo_dir)
    finally:
        os.unlink(tmp_archive)
    if not extracted:
        print("[warn] Archive contained no recognized binaries.")
        return False
    print(f"[ok] Installed prebuilt binaries: {', '.join(extracted)}")
    return True


def build_from_source(repo_dir: str) -> int:
    """Fallback: compile trimtok_fast + trimtok-hook locally with Cargo."""
    for script in ("scripts/build_fast.py", "scripts/build_hook.py"):
        rc = subprocess.run([sys.executable, os.path.join(repo_dir, script)], cwd=repo_dir).returncode
        if rc != 0:
            return rc
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Install trimtok binaries, Python deps, and Antigravity plugin.")
    parser.add_argument("--repo", default=DEFAULT_REPO, help=f"GitHub owner/repo (default: {DEFAULT_REPO})")
    parser.add_argument("--tag", default=None, help="Release tag to download (default: latest)")
    parser.add_argument("--force-download", action="store_true", help="Re-download prebuilt binaries even if present")
    parser.add_argument("--no-pip", action="store_true", help="Skip pip install -r requirements.txt")
    parser.add_argument("--no-agy", action="store_true", help="Skip agy plugin install ./agy-plugin")
    args = parser.parse_args()

    repo_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

    if not args.no_pip:
        print("[step] Installing Python runtime dependencies...")
        rc = subprocess.run(
            [sys.executable, "-m", "pip", "install", "-r", os.path.join(repo_dir, "requirements.txt")],
            cwd=repo_dir,
        ).returncode
        if rc != 0:
            return rc

    need_binaries = args.force_download or not (_can_import_fast(repo_dir) and os.path.exists(_hook_path(repo_dir)))
    if need_binaries:
        print("[step] Ensuring native binaries (trimtok_fast + trimtok-hook)...")
        if not download_prebuilt(repo_dir, args.repo, args.tag):
            rc = build_from_source(repo_dir)
            if rc != 0:
                return rc
    else:
        print("[ok] Native binaries already present and working.")

    if not _can_import_fast(repo_dir):
        print("[error] trimtok_fast still failed to import after installation.", file=sys.stderr)
        return 1

    if not args.no_agy:
        agy = shutil.which("agy")
        if agy:
            print("[step] Installing Antigravity plugin...")
            rc = subprocess.run([agy, "plugin", "install", os.path.join(repo_dir, "agy-plugin")], cwd=repo_dir).returncode
            if rc != 0:
                return rc
        else:
            print("[info] 'agy' CLI not found on PATH; skipping Antigravity plugin install.")

    print("[done] trimtok is ready. Verify with: python -m trimtok doctor --json")
    return 0


if __name__ == "__main__":
    sys.exit(main())
