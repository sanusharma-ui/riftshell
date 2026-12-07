"""ai/engine/diff_review.py - Deterministic AST architectural & contract reviewer.

Catches real coding mistakes made by local & cloud LLMs BEFORE writing to disk:
- Hallucinated local imports (importing a module or symbol that does not exist in the repo)
- Breaking public API deletions (removing a function/class still imported by other files)
- Newly introduced silent exception swallowing (`except: pass` / `except Exception: pass`)
"""
from __future__ import annotations

import ast
import re
from pathlib import Path

from ai.engine.repo_index import RepoIndex

_HTML_ASSET_REF_RE = re.compile(
    r"""<(?:script[^>]+src|link[^>]+href)\s*=\s*['"](?P<ref>[^'"#?]+)['"]""",
    re.IGNORECASE,
)
_HTML_ID_DEF_RE = re.compile(r"""\bid\s*=\s*['"](?P<id>[A-Za-z_][\w-]*)['"]""")
_JS_DOM_ID_REF_RE = re.compile(
    r"""(?:getElementById\(\s*['"](?P<gid>[A-Za-z_][\w-]*)['"]\s*\)|querySelector\(\s*['"]#(?P<qid>[A-Za-z_][\w-]*)['"]\s*\))"""
)
_JS_ID_ASSIGN_RE = re.compile(r"""(?:\.id\s*=\s*['"](?P<aid>[A-Za-z_][\w-]*)['"]|\bid\s*=\s*['"](?P<hid>[A-Za-z_][\w-]*)['"])""")


def _top_level_defined_names(source: str) -> set[str]:
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return set()
    names: set[str] = set()
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            names.add(node.name)
        elif isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name):
                    names.add(target.id)
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            names.add(node.target.id)
    return names


def _silent_except_lines(source: str) -> set[int]:
    """Return line numbers of `except ...: pass` handlers that silently swallow exceptions."""
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return set()
    lines: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ExceptHandler):
            if len(node.body) == 1 and isinstance(node.body[0], ast.Pass):
                # Allow narrow ValueError/KeyError/OSError? Still flag bare except & broad Exception: pass
                if node.type is None:
                    lines.add(node.lineno)
                elif isinstance(node.type, ast.Name) and node.type.id in {"Exception", "BaseException"}:
                    lines.add(node.lineno)
    return lines


def review_working_changes(
    working: dict[str, str],
    originals: dict[str, str | None],
    repo_index: RepoIndex,
    *,
    expected_targets: list[str] | None = None,
) -> list[str]:
    """Run fast deterministic AST + web cross-file contract checks on modified files.

    Returns a list of concrete, actionable review findings (empty if clean).
    """
    repo_index.ensure_indexed()
    findings: list[str] = []

    # 0. Multi-file completeness check: if a step explicitly targeted multiple files, ensure coupled files weren't silently skipped
    if expected_targets and len(expected_targets) >= 2:
        touched = {
            rel for rel, content in working.items()
            if content != (originals.get(rel) or "") or originals.get(rel) is None
        }
        missing_targets = [t for t in expected_targets if t not in touched]
        if touched and missing_targets:
            findings.append(
                "This multi-file step targeted "
                + ", ".join(f"`{t}`" for t in expected_targets)
                + ", but you did NOT update "
                + ", ".join(f"`{m}`" for m in missing_targets)
                + ". Update all coupled files so HTML, CSS, JS, and callers stay wired together."
            )

    # Build a lookup of symbols including newly written/edited files in this batch
    batch_names: dict[str, set[str]] = {}
    for rel, content in working.items():
        if Path(rel).suffix.lower() in {".py", ".pyw"}:
            batch_names[rel] = _top_level_defined_names(content)

    known_files = {rel for rel, _ in repo_index.all_paths} | set(working.keys())

    for rel, content in working.items():
        if Path(rel).suffix.lower() not in {".py", ".pyw"}:
            continue
        before = originals.get(rel) or ""
        if content == before and originals.get(rel) is not None:
            continue
        try:
            tree = ast.parse(content, filename=rel)
        except SyntaxError:
            continue  # Handled by validate_source

        # 1. Check for accidental removal of public functions/classes imported by other files
        if before:
            importers = repo_index.importers_of(rel)
            if importers:
                old_defs = _top_level_defined_names(before)
                new_defs = batch_names.get(rel, set())
                removed_public = sorted(
                    name for name in (old_defs - new_defs) if not name.startswith("_")
                )
                if removed_public:
                    sample_callers = ", ".join(f"`{c}`" for c in importers[:3])
                    findings.append(
                        f"`{rel}` removed public symbol(s) {', '.join(f'`{n}`' for n in removed_public[:5])} "
                        f"while other files import it ({sample_callers}); preserve backwards-compatible APIs."
                    )

        # 2. Check for hallucinated symbols imported from local workspace modules
        for node in tree.body:
            if isinstance(node, ast.ImportFrom) and node.module:
                prefix = "." * (node.level or 0)
                spec = f"{prefix}{node.module}"
                target_rel = repo_index._resolve_import(rel, spec, "python", known_files)
                if not target_rel:
                    continue
                # Determine available symbols in target_rel (from working batch or RepoIndex)
                if target_rel in batch_names:
                    available = batch_names[target_rel]
                else:
                    finfo = repo_index.files.get(target_rel)
                    if finfo is None:
                        continue
                    target_path = repo_index.resolve(target_rel)
                    if target_path and target_path.is_file():
                        try:
                            available = _top_level_defined_names(
                                target_path.read_text(encoding="utf-8", errors="replace")
                            )
                        except OSError:
                            continue
                    else:
                        available = {s.name for s in finfo.symbols}
                    # Also allow submodule names if target is a package __init__.py
                    if target_rel.endswith("/__init__.py"):
                        pkg_dir = target_rel[: -len("/__init__.py")] + "/"
                        for k in known_files:
                            if k.startswith(pkg_dir):
                                sub = k[len(pkg_dir):].split("/", 1)[0]
                                available.add(Path(sub).stem)
                if not available:
                    continue
                # Skip __init__.py re-exports if target_rel imports them (handled by checking ast.ImportFrom in target)
                target_imports = set()
                if target_rel not in batch_names:
                    tp = repo_index.resolve(target_rel)
                    if tp and tp.is_file():
                        try:
                            t_tree = ast.parse(tp.read_text(encoding="utf-8", errors="replace"))
                            for tn in t_tree.body:
                                if isinstance(tn, ast.ImportFrom):
                                    for a in tn.names:
                                        target_imports.add(a.asname or a.name)
                                elif isinstance(tn, ast.Import):
                                    for a in tn.names:
                                        target_imports.add(a.asname or a.name.split(".")[0])
                        except (OSError, SyntaxError):
                            pass
                known_in_target = available | target_imports
                for alias in node.names:
                    if alias.name == "*":
                        continue
                    if alias.name not in known_in_target:
                        findings.append(
                            f"`{rel}` line {node.lineno} imports `{alias.name}` from `{node.module}` "
                            f"(`{target_rel}`), which does not define `{alias.name}`."
                        )

        # 3. Newly introduced silent `except Exception: pass` / bare `except: pass`
        old_silent = _silent_except_lines(before) if before else set()
        new_silent = _silent_except_lines(content)
        if len(new_silent) > len(old_silent):
            added_lines = sorted(new_silent - old_silent)[:3]
            findings.append(
                f"`{rel}` introduced silent `except: pass` at line(s) {', '.join(str(n) for n in added_lines)}; "
                "handle or log errors explicitly instead of swallowing them."
            )

    # 4. Web cross-file wiring checks (HTML <-> CSS <-> JS)
    html_files = {
        rel for rel in known_files if Path(rel).suffix.lower() in {".html", ".htm"}
    }
    html_ids: set[str] = set()
    for hrel in html_files:
        if hrel in working:
            htext = working[hrel]
        else:
            hp = repo_index.resolve(hrel)
            if not hp or not hp.is_file():
                continue
            try:
                htext = hp.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
        for m in _HTML_ID_DEF_RE.finditer(htext):
            html_ids.add(m.group("id"))
        if hrel in working:
            for m in _HTML_ASSET_REF_RE.finditer(htext):
                ref = m.group("ref").strip()
                if not ref or ref.startswith(("http://", "https://", "//", "data:")):
                    continue
                resolved = repo_index._resolve_import(hrel, ref, "html", known_files)
                if not resolved:
                    findings.append(
                        f"`{hrel}` references missing local asset `{ref}`; fix the relative path or create the file."
                    )

    if html_files:
        # Collect dynamically assigned IDs across modified JS files too
        dynamic_ids: set[str] = set()
        for rel, content in working.items():
            if Path(rel).suffix.lower() in {".js", ".jsx", ".ts", ".tsx", ".mjs"}:
                for m in _JS_ID_ASSIGN_RE.finditer(content):
                    if aid := (m.group("aid") or m.group("hid")):
                        dynamic_ids.add(aid)
        valid_ids = html_ids | dynamic_ids
        for rel, content in working.items():
            if Path(rel).suffix.lower() not in {".js", ".jsx", ".ts", ".tsx", ".mjs"}:
                continue
            before = originals.get(rel) or ""
            if content == before and originals.get(rel) is not None:
                continue
            missing_ids: list[str] = []
            for m in _JS_DOM_ID_REF_RE.finditer(content):
                ref_id = m.group("gid") or m.group("qid")
                if ref_id and ref_id not in valid_ids and ref_id not in missing_ids:
                    missing_ids.append(ref_id)
            if missing_ids:
                findings.append(
                    f"`{rel}` queries DOM id(s) {', '.join(f'`#{i}`' for i in missing_ids[:5])} "
                    "which do not exist in any HTML file; wire matching `id=...` attributes in your HTML or fix the selector."
                )

    return findings[:8]
