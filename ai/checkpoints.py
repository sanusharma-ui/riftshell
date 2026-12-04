"""ai/checkpoints.py - Cryptographic SHA-256 Time-Travel Checkpoints & Atomic Rollback.

Supports:
  1. Automatic AI write checkpoints (`auto_ai_write`) recorded on every approved
     `apply_file_writes` transaction (including newly created files so rollback removes them!).
  2. Manual developer snapshots (`/checkpoint create [label] [paths...]`).
  3. One-command atomic SHA-256 verified restoration (`/rollback [latest | <id>] [--force]`)
     with conflict detection if a file was edited manually after the checkpoint.
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import tempfile
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from ai.runtime.state_store import CheckpointRecord, RunStateStore
from ai.workspace_reader import BINARY_SUFFIXES, IGNORED_DIRECTORIES

MANIFEST_FILENAME = ".riftshell_manifest.json"
EXCLUDED_DIRS = IGNORED_DIRECTORIES | {".riftshell_state", ".riftshell_notes"}


@dataclass(frozen=True)
class CheckpointResult:
    """Result of creating or rolling back a workspace checkpoint."""

    success: bool
    checkpoint_id: str
    output: str
    files_affected: tuple[str, ...] = ()


def _sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _is_relative_to(path: Path, base: Path) -> bool:
    try:
        path.relative_to(base)
        return True
    except ValueError:
        return False


def _backup_rel_path(target: Path, workspace_root: Path) -> Path:
    if _is_relative_to(target, workspace_root):
        return target.relative_to(workspace_root)
    drive = target.drive.replace(":", "") if target.drive else "root"
    parts = [part for part in target.parts if part not in {target.anchor, target.drive, "\\"}]
    return Path("outside_workspace") / drive / Path(*parts)


def write_checkpoint_manifest(
    backup_root: Path,
    *,
    checkpoint_id: str,
    label: str,
    kind: str,
    workspace_root: Path,
    entries: list[dict[str, Any]],
    run_id: str = "",
) -> dict[str, Any]:
    """Write `.riftshell_manifest.json` inside `backup_root` and index in SQLite if active."""
    backup_root.mkdir(parents=True, exist_ok=True)
    created_at = datetime.now(timezone.utc).isoformat()
    doc = {
        "checkpoint_id": checkpoint_id,
        "label": label,
        "kind": kind,
        "run_id": run_id,
        "workspace_root": str(workspace_root),
        "created_at": created_at,
        "files": entries,
    }
    manifest_path = backup_root / MANIFEST_FILENAME
    manifest_path.write_text(json.dumps(doc, indent=2, ensure_ascii=False), encoding="utf-8")

    # Index in SQLite state store if `.riftshell_state` already exists or for manual checkpoints
    state_dir = workspace_root / ".riftshell_state"
    if kind == "manual" or state_dir.is_dir():
        try:
            store = RunStateStore(workspace_root)
            store.register_checkpoint(
                checkpoint_id=checkpoint_id,
                label=label,
                kind=kind,
                workspace_root=workspace_root,
                backup_dir=backup_root,
                manifest=entries,
                run_id=run_id,
                created_at=created_at,
            )
        except Exception:
            pass
    return doc


class CheckpointManager:
    """Creates, lists, and atomically restores SHA-256 workspace checkpoints."""

    def __init__(self, workspace_root: Path | str) -> None:
        self.workspace_root = Path(workspace_root).resolve(strict=False)
        self.backups_root = self.workspace_root / ".ai_backups"

    def _collect_default_workspace_files(
        self, max_files: int = 200, max_total_bytes: int = 25 * 1024 * 1024
    ) -> list[Path]:
        collected: list[Path] = []
        total_bytes = 0
        if not self.workspace_root.is_dir():
            return collected
        for item in sorted(self.workspace_root.rglob("*")):
            if any(part in EXCLUDED_DIRS for part in item.parts):
                continue
            if not item.is_file():
                continue
            if item.name in {".env", ".riftshell_ai_memory.json", ".sanushell_ai_memory.json"}:
                continue
            if item.suffix.lower() in BINARY_SUFFIXES:
                continue
            try:
                sz = item.stat().st_size
            except OSError:
                continue
            if sz > 2 * 1024 * 1024 or (total_bytes + sz) > max_total_bytes:
                continue
            collected.append(item)
            total_bytes += sz
            if len(collected) >= max_files:
                break
        return collected

    def create_manual_checkpoint(
        self,
        label: str = "manual-snapshot",
        paths: list[str] | tuple[str, ...] = (),
        *,
        current_dir: Path | None = None,
    ) -> CheckpointResult:
        """Create an immediate SHA-256 snapshot of specified paths (or workspace source files)."""
        base_dir = (current_dir or self.workspace_root).resolve(strict=False)
        targets: list[Path] = []
        if paths:
            for raw in paths:
                candidate = Path(raw).expanduser()
                if not candidate.is_absolute():
                    candidate = base_dir / candidate
                resolved = candidate.resolve(strict=False)
                if not _is_relative_to(resolved, self.workspace_root):
                    return CheckpointResult(
                        False,
                        "",
                        f"Blocked checkpoint path outside workspace: {resolved}",
                    )
                if resolved.is_file():
                    targets.append(resolved)
                elif resolved.is_dir():
                    for sub in sorted(resolved.rglob("*")):
                        if sub.is_file() and not any(p in EXCLUDED_DIRS for p in sub.parts):
                            targets.append(sub)
        else:
            targets = self._collect_default_workspace_files()

        if not targets:
            return CheckpointResult(
                False,
                "",
                "No eligible text/source files found to snapshot in this workspace.",
            )

        cp_id = (
            datetime.now().strftime("%Y%m%d_%H%M%S_%f")
            + f"_{uuid.uuid4().hex[:8]}"
        )
        backup_dir = self.backups_root / cp_id
        manifest_entries: list[dict[str, Any]] = []

        try:
            for target in targets:
                rel = _backup_rel_path(target, self.workspace_root)
                backup_file = backup_dir / rel
                backup_file.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(target, backup_file)
                digest = _sha256_file(target)
                manifest_entries.append(
                    {
                        "target_path": str(target),
                        "backup_rel_path": str(rel),
                        "existed_before": True,
                        "before_sha256": digest,
                        "after_sha256": digest,
                    }
                )
            write_checkpoint_manifest(
                backup_dir,
                checkpoint_id=cp_id,
                label=label or "manual-snapshot",
                kind="manual",
                workspace_root=self.workspace_root,
                entries=manifest_entries,
            )
        except Exception as exc:
            shutil.rmtree(backup_dir, ignore_errors=True)
            return CheckpointResult(False, "", f"Failed to create checkpoint: {exc}")

        return CheckpointResult(
            True,
            cp_id,
            (
                f"Checkpoint created: `{cp_id}` ({label or 'manual-snapshot'})\n"
                f"  Snapshotted {len(manifest_entries)} file(s) with SHA-256 verification.\n"
                f"  Restore anytime with: `/rollback {cp_id}` (or `/rollback latest`)"
            ),
            files_affected=tuple(str(t) for t in targets),
        )

    def list_checkpoints(self) -> list[CheckpointRecord]:
        """Return merged list of checkpoints from `.ai_backups/` manifests and legacy folders."""
        records: dict[str, CheckpointRecord] = {}

        # 1. Read SQLite records if DB exists
        state_db = self.workspace_root / ".riftshell_state" / "runtime.sqlite3"
        if state_db.is_file():
            try:
                for rec in RunStateStore(self.workspace_root).list_checkpoints(limit=50):
                    if Path(rec.backup_dir).is_dir():
                        records[rec.checkpoint_id] = rec
            except Exception:
                pass

        # 2. Scan `.ai_backups/` for manifests or legacy pre-Step-4 backup folders
        if self.backups_root.is_dir():
            for folder in sorted(self.backups_root.iterdir(), key=lambda p: p.name, reverse=True):
                if not folder.is_dir():
                    continue
                cp_id = folder.name
                manifest_file = folder / MANIFEST_FILENAME
                if manifest_file.is_file():
                    try:
                        data = json.loads(manifest_file.read_text(encoding="utf-8"))
                        rolled_back = bool(data.get("rolled_back", False)) or (
                            cp_id in records and records[cp_id].rolled_back
                        )
                        records[cp_id] = CheckpointRecord(
                            checkpoint_id=cp_id,
                            label=str(data.get("label", cp_id)),
                            kind=str(data.get("kind", "auto_ai_write")),
                            run_id=str(data.get("run_id", "")),
                            workspace_root=str(data.get("workspace_root", self.workspace_root)),
                            backup_dir=str(folder),
                            file_count=len(data.get("files", [])),
                            rolled_back=rolled_back,
                            created_at=str(data.get("created_at", cp_id)),
                        )
                        continue
                    except Exception:
                        pass
                if cp_id not in records:
                    payload_files = [
                        f for f in folder.rglob("*") if f.is_file() and f.name != MANIFEST_FILENAME
                    ]
                    records[cp_id] = CheckpointRecord(
                        checkpoint_id=cp_id,
                        label="legacy-ai-backup",
                        kind="auto_ai_write",
                        run_id="",
                        workspace_root=str(self.workspace_root),
                        backup_dir=str(folder),
                        file_count=len(payload_files),
                        rolled_back=False,
                        created_at=cp_id,
                    )

        return sorted(records.values(), key=lambda r: (r.checkpoint_id, r.created_at), reverse=True)

    def resolve_checkpoint_dir(self, selector: str) -> tuple[Path | None, str]:
        """Resolve `'latest'`, exact ID, or unique ID prefix to a `.ai_backups/<id>` folder."""
        items = self.list_checkpoints()
        if not items:
            return None, "No workspace checkpoints exist yet."

        key = (selector or "latest").strip()
        if key.lower() == "latest":
            for item in items:
                if not item.rolled_back:
                    return Path(item.backup_dir), ""
            return Path(items[0].backup_dir), ""

        exact = [item for item in items if item.checkpoint_id.lower() == key.lower()]
        if len(exact) == 1:
            return Path(exact[0].backup_dir), ""

        prefix_matches = [item for item in items if item.checkpoint_id.lower().startswith(key.lower())]
        if len(prefix_matches) == 1:
            return Path(prefix_matches[0].backup_dir), ""
        if len(prefix_matches) > 1:
            ids = ", ".join(m.checkpoint_id for m in prefix_matches[:5])
            return None, f"Ambiguous checkpoint prefix '{key}'. Matches: {ids}"
        return None, f"Checkpoint '{key}' was not found. Run `/checkpoint` to list available IDs."

    def rollback(self, selector: str = "latest", *, force: bool = False) -> CheckpointResult:
        """Atomically restore all files from the selected checkpoint with SHA-256 CAS verification."""
        backup_dir, err = self.resolve_checkpoint_dir(selector)
        if err or backup_dir is None:
            return CheckpointResult(False, "", err)

        cp_id = backup_dir.name
        manifest_path = backup_dir / MANIFEST_FILENAME
        entries: list[dict[str, Any]] = []
        manifest_doc: dict[str, Any] | None = None

        if manifest_path.is_file():
            try:
                manifest_doc = json.loads(manifest_path.read_text(encoding="utf-8"))
                entries = list(manifest_doc.get("files", []))
            except Exception as exc:
                return CheckpointResult(False, cp_id, f"Corrupted checkpoint manifest in {cp_id}: {exc}")
        else:
            # Reconstruct entries from legacy backup directory layout
            for bfile in sorted(backup_dir.rglob("*")):
                if not bfile.is_file() or bfile.name == MANIFEST_FILENAME:
                    continue
                rel = bfile.relative_to(backup_dir)
                parts = rel.parts
                if len(parts) >= 3 and parts[0] == "outside_workspace":
                    drive = f"{parts[1]}:\\"
                    target = Path(drive) / Path(*parts[2:])
                else:
                    target = self.workspace_root / rel
                entries.append(
                    {
                        "target_path": str(target),
                        "backup_rel_path": str(rel),
                        "existed_before": True,
                        "before_sha256": _sha256_file(bfile),
                        "after_sha256": "",
                    }
                )

        if not entries:
            return CheckpointResult(False, cp_id, f"Checkpoint `{cp_id}` contains no file records.")

        # 1. Pre-flight conflict & integrity check before touching a single byte on disk
        conflicts: list[str] = []
        plan_restore: list[tuple[Path, Path, str]] = []  # (target, backup_source, expected_before_sha)
        plan_delete: list[Path] = []  # newly created files that did not exist before checkpoint

        for item in entries:
            target = Path(str(item["target_path"]))
            existed_before = bool(item.get("existed_before", True))
            after_sha = str(item.get("after_sha256", "") or "")
            before_sha = str(item.get("before_sha256", "") or "")

            if not force and after_sha and target.is_file():
                current_sha = _sha256_file(target)
                if current_sha != after_sha and current_sha != before_sha:
                    conflicts.append(str(target))

            if existed_before:
                rel_str = str(item.get("backup_rel_path", ""))
                bfile = (backup_dir / rel_str).resolve()
                try:
                    bfile.relative_to(backup_dir.resolve())
                except ValueError:
                    return CheckpointResult(False, cp_id, f"Blocked unsafe backup path in manifest: {rel_str}")
                if not bfile.is_file():
                    return CheckpointResult(False, cp_id, f"Missing backup payload file: {bfile}")
                if before_sha and _sha256_file(bfile) != before_sha:
                    return CheckpointResult(
                        False,
                        cp_id,
                        f"Backup payload SHA-256 mismatch for {rel_str}; rollback aborted to protect workspace.",
                    )
                plan_restore.append((target, bfile, before_sha))
            else:
                plan_delete.append(target)

        if conflicts:
            bullet_list = "\n".join(f"  - {c}" for c in conflicts[:10])
            return CheckpointResult(
                False,
                cp_id,
                (
                    f"Rollback paused: {len(conflicts)} file(s) were modified manually after checkpoint `{cp_id}`:\n"
                    f"{bullet_list}\n\n"
                    f"Re-run `/rollback {cp_id} --force` if you want to overwrite those manual edits."
                ),
            )

        # 2. Stage all replacements first, keeping in-memory emergency backups of current target states
        previous_bytes: dict[Path, bytes | None] = {}
        staged: dict[Path, Path] = {}
        touched: list[Path] = []

        try:
            for target, bfile, _ in plan_restore:
                previous_bytes[target] = target.read_bytes() if target.is_file() else None
                target.parent.mkdir(parents=True, exist_ok=True)
                fd, tmp_name = tempfile.mkstemp(
                    prefix=f".{target.name}.rb-", suffix=".tmp", dir=target.parent
                )
                tmp_path = Path(tmp_name)
                with os.fdopen(fd, "wb") as handle:
                    handle.write(bfile.read_bytes())
                    handle.flush()
                    os.fsync(handle.fileno())
                staged[target] = tmp_path

            for target in plan_delete:
                previous_bytes[target] = target.read_bytes() if target.is_file() else None

            # 3. Commit replacements and deletions
            for target, _, _ in plan_restore:
                tmp_path = staged.pop(target)
                os.replace(tmp_path, target)
                touched.append(target)

            for target in plan_delete:
                if target.is_file():
                    target.unlink()
                    touched.append(target)
        except Exception as exc:
            # Emergency rollback of the rollback so workspace is never left half-restored
            for target in reversed(touched):
                orig = previous_bytes.get(target)
                try:
                    if orig is None:
                        target.unlink(missing_ok=True)
                    else:
                        target.write_bytes(orig)
                except OSError:
                    pass
            return CheckpointResult(False, cp_id, f"Rollback failed and partial changes were reverted: {exc}")
        finally:
            for leftover in staged.values():
                leftover.unlink(missing_ok=True)

        # 4. Mark checkpoint rolled back in manifest + SQLite + chained audit log
        if manifest_doc is not None:
            try:
                manifest_doc["rolled_back"] = True
                manifest_doc["rolled_back_at"] = datetime.now(timezone.utc).isoformat()
                manifest_path.write_text(json.dumps(manifest_doc, indent=2, ensure_ascii=False), encoding="utf-8")
            except OSError:
                pass
        try:
            RunStateStore(self.workspace_root).mark_checkpoint_rolled_back(cp_id)
        except Exception:
            pass
        try:
            from ai.audit import audit_action

            audit_action(
                "local",
                None,
                "checkpoint:rollback",
                1,
                "success",
                success=True,
                args=f"{cp_id} ({len(touched)} files)",
            )
        except Exception:
            pass

        lines = [
            f"Time-Travel Rollback Complete  [`{cp_id}`]",
            f"  Restored {len(plan_restore)} file(s)"
            + (f", removed {len(plan_delete)} newly-created file(s)." if plan_delete else "."),
        ]
        for target, _, _ in plan_restore[:15]:
            lines.append(f"  [RESTORED] {target}")
        for target in plan_delete[:15]:
            lines.append(f"  [REMOVED]  {target}")
        return CheckpointResult(
            True,
            cp_id,
            "\n".join(lines),
            files_affected=tuple(str(p) for p in touched),
        )
