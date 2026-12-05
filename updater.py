"""updater.py - Core RiftShell update checker, downloader, and installer.

Supports both `--onefile` (`.exe`) and `--onedir` (`.zip` directory bundle)
releases with mandatory SHA-256 verification and Zip-Slip traversal protection.
Plain Python module: NO Qt imports.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import urllib.parse
import urllib.request
import uuid
import zipfile
from collections.abc import Callable
from pathlib import Path

from version import __version__

MANIFEST_URL = "https://raw.githubusercontent.com/sanusharma-ui/riftshell/main/version.json"


def parse_version(version_str: str) -> tuple[int, ...]:
    """Parse a version string like '1.1.0' into an integer tuple for comparison."""
    parts = re.findall(r"\d+", str(version_str))
    return tuple(int(p) for p in parts) if parts else (0,)


def is_zip_manifest(manifest: dict) -> bool:
    """Return True when an update manifest describes an `--onedir` `.zip` bundle."""
    pkg_type = str(manifest.get("package_type", "")).strip().lower()
    if pkg_type in {"zip", "onedir"}:
        return True
    url = str(manifest.get("url", "")).strip()
    path = urllib.parse.urlparse(url).path.lower()
    return path.endswith(".zip")


def check_update(timeout: int = 5) -> dict | None:
    """Fetch update manifest and return it if a newer version is available.

    Returns None on any network or parse error silently.
    """
    try:
        req = urllib.request.Request(
            MANIFEST_URL,
            headers={"User-Agent": f"RiftShell/{__version__}"},
        )
        with urllib.request.urlopen(req, timeout=timeout) as response:
            data = json.loads(response.read().decode("utf-8"))
        if not isinstance(data, dict):
            return None
        remote_version = data.get("version")
        if not remote_version:
            return None
        if parse_version(remote_version) > parse_version(__version__):
            return data
        return None
    except Exception:
        return None


def download_update(
    manifest: dict,
    on_progress: Callable[[int], None] | None = None,
    is_cancelled: Callable[[], bool] | None = None,
) -> str:
    """Download the new release asset (`.exe` or `.zip`) to temp directory, reporting 0-100.

    Verifies SHA-256 against manifest['sha256'] (case-insensitive).
    On mismatch or failure, deletes the file and raises RuntimeError.
    """
    url = manifest.get("url")
    if not url:
        raise ValueError("Update manifest does not contain a download URL.")

    filename = "RiftShell_update.zip" if is_zip_manifest(manifest) else "RiftShell_new.exe"
    dest = os.path.join(tempfile.gettempdir(), filename)
    req = urllib.request.Request(
        url,
        headers={"User-Agent": f"RiftShell/{__version__}"},
    )

    try:
        with urllib.request.urlopen(req, timeout=30) as response:
            total = int(response.headers.get("Content-Length", 0))
            downloaded = 0
            hasher = hashlib.sha256()

            with open(dest, "wb") as f:
                while True:
                    if is_cancelled and is_cancelled():
                        raise RuntimeError("Update download cancelled by user.")
                    chunk = response.read(65536)
                    if not chunk:
                        break
                    f.write(chunk)
                    hasher.update(chunk)
                    downloaded += len(chunk)
                    if total > 0 and on_progress:
                        pct = min(100, int((downloaded / total) * 100))
                        on_progress(pct)

            if on_progress:
                on_progress(100)

        expected_sha = manifest.get("sha256", "").strip().lower()
        actual_sha = hasher.hexdigest().lower()
        if not expected_sha:
            raise RuntimeError("Update manifest is missing required SHA-256 checksum.")
        if actual_sha != expected_sha:
            raise RuntimeError("Checksum mismatch, update cancelled.")

        return dest
    except Exception:
        if os.path.exists(dest):
            try:
                os.remove(dest)
            except OSError:
                pass
        raise


def extract_update_archive(zip_path: str | Path, staging_dir: str | Path) -> Path:
    """Safely extract an `--onedir` update `.zip` and return the inner bundle root.

    Rejects Zip-Slip path traversal (`..`, drive letters, absolute paths) and
    verifies that `RiftShell.exe` exists in the extracted payload.
    """
    staging_root = Path(staging_dir).resolve()
    staging_root.mkdir(parents=True, exist_ok=True)

    with zipfile.ZipFile(zip_path, "r") as archive:
        for member in archive.infolist():
            raw_name = member.filename.replace("\\", "/")
            if not raw_name or raw_name.startswith("/") or ":" in raw_name.split("/")[0]:
                raise RuntimeError(f"Unsafe archive member blocked: {member.filename}")
            target = (staging_root / raw_name).resolve()
            try:
                target.relative_to(staging_root)
            except ValueError as exc:
                raise RuntimeError(f"Zip-Slip path traversal blocked: {member.filename}") from exc

            if member.is_dir() or raw_name.endswith("/"):
                target.mkdir(parents=True, exist_ok=True)
            else:
                target.parent.mkdir(parents=True, exist_ok=True)
                with archive.open(member, "r") as src, target.open("wb") as dst:
                    shutil.copyfileobj(src, dst)

    if (staging_root / "RiftShell.exe").is_file():
        return staging_root

    subdirs = [p for p in staging_root.iterdir() if p.is_dir()]
    if len(subdirs) == 1 and (subdirs[0] / "RiftShell.exe").is_file():
        return subdirs[0]

    raise RuntimeError("Update archive does not contain RiftShell.exe.")


def apply_update(new_package: str) -> None:
    """Apply the downloaded `.exe` (`--onefile`) or `.zip` (`--onedir`) update.

    Only valid when running as a frozen executable (`sys.frozen == True`).
    Does NOT call `sys.exit()`; the caller is responsible for quitting the application.
    """
    if not getattr(sys, "frozen", False):
        raise RuntimeError("Updates work only in the built exe.")

    current_exe = os.path.abspath(sys.executable)

    # Refuse updates when launched directly inside Windows Explorer's temp ZIP view
    exe_lower = current_exe.lower()
    if any(sub in exe_lower for sub in ("temp1_", "temp2_", "temp3_", "temp\\zip", "\\temp\\rar")):
        raise RuntimeError(
            "RiftShell cannot update while running directly inside a ZIP file.\n"
            "Please extract the RiftShell folder to your computer first."
        )

    bat_path = os.path.join(tempfile.gettempdir(), "riftshell_update.bat")

    if str(new_package).lower().endswith(".zip"):
        staging_dir = Path(tempfile.gettempdir()) / f"riftshell_stage_{uuid.uuid4().hex[:8]}"
        try:
            bundle_root = extract_update_archive(new_package, staging_dir)
        except Exception:
            shutil.rmtree(staging_dir, ignore_errors=True)
            raise
        target_dir = os.path.dirname(current_exe)
        bat_content = f"""@echo off
set "_MEIPASS2="
set "PYTHONPATH="
set "PYTHONHOME="
set "STAGE_ROOT={staging_dir}"
set "BUNDLE_DIR={bundle_root}"
set "TARGET_DIR={target_dir}"
set "TARGET_EXE={current_exe}"
set "ZIP_FILE={new_package}"
set "COUNT=0"

:retry
timeout /t 1 /nobreak >nul 2>&1 || ping 127.0.0.1 -n 2 >nul 2>&1
robocopy "%BUNDLE_DIR%" "%TARGET_DIR%" /E /IS /IT /NFL /NDL /NJH /NJS /R:1 /W:1 >nul 2>&1
if %ERRORLEVEL% GEQ 8 (
    set /a COUNT+=1
    if %COUNT% lss 20 goto retry
    rmdir /s /q "%STAGE_ROOT%" >nul 2>&1
    del "%~f0"
    exit /b 1
)

rmdir /s /q "%STAGE_ROOT%" >nul 2>&1
del /f /q "%ZIP_FILE%" >nul 2>&1
start "" "%TARGET_EXE%"
del "%~f0"
"""
    else:
        bat_content = f"""@echo off
set "_MEIPASS2="
set "PYTHONPATH="
set "PYTHONHOME="
set "TARGET={current_exe}"
set "NEW={new_package}"
set "COUNT=0"

:retry
timeout /t 1 /nobreak >nul 2>&1 || ping 127.0.0.1 -n 2 >nul 2>&1
move /y "%NEW%" "%TARGET%" >nul 2>&1
if errorlevel 1 (
    set /a COUNT+=1
    if %COUNT% lss 20 goto retry
    del "%~f0"
    exit /b 1
)

start "" "%TARGET%"
del "%~f0"
"""

    with open(bat_path, "w", encoding="utf-8") as f:
        f.write(bat_content)

    clean_env = dict(os.environ)
    clean_env.pop("_MEIPASS2", None)
    clean_env.pop("PYTHONPATH", None)
    clean_env.pop("PYTHONHOME", None)

    flags = 0x08000000  # CREATE_NO_WINDOW
    subprocess.Popen(["cmd", "/c", bat_path], env=clean_env, creationflags=flags)
