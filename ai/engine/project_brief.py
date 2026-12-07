"""ai/engine/project_brief.py - Persistent architectural brief & conventions cache for any workspace.

Automatically derives and caches a compact, high-signal project mental model in
``.riftshell/project_brief.json`` (invalidated automatically when manifests or top-level
structure change) so every agent turn starts with accurate knowledge of:
- Languages, frameworks, and key dependencies
- Entry points and top-level directory responsibilities
- Verification commands (test runner, linter, typecheck, build)
- Observed coding conventions (type hints, dataclasses, async, etc.)
"""
from __future__ import annotations

import hashlib
import json
import re
from collections import Counter
from dataclasses import asdict, dataclass, field
from pathlib import Path

from ai.engine.repo_index import RepoIndex

_ENTRY_CANDIDATES = (
    "main.py", "app.py", "manage.py", "run.py", "server.py", "__main__.py", "cli.py",
    "src/main.py", "src/app.py", "index.html", "src/index.html", "public/index.html",
    "index.js", "src/index.js", "src/main.ts", "src/index.ts",
    "src/main.tsx", "src/App.tsx", "src/App.jsx", "main.go", "src/main.rs", "Program.cs",
)

_DIR_ROLE_HINTS: dict[str, str] = {
    "ai": "AI / LLM orchestration & agent logic",
    "core": "Core application engine / runtime",
    "ui": "User interface / views / widgets",
    "commands": "CLI / custom command handlers",
    "tests": "Automated test suite",
    "test": "Automated test suite",
    "src": "Primary application source",
    "lib": "Shared library modules",
    "api": "API routes / controllers / schemas",
    "routes": "HTTP / router definitions",
    "models": "Data models & schemas",
    "services": "Business logic / external service clients",
    "utils": "Shared helper utilities",
    "scripts": "Automation / build scripts",
    "docs": "Project documentation",
    "plugins": "Plugin / extension modules",
    "components": "Reusable UI components",
    "pages": "Application pages / views",
    "hooks": "Reusable state / lifecycle hooks",
}

_MANIFEST_FILES = (
    "pyproject.toml",
    "requirements.txt",
    "package.json",
    "Cargo.toml",
    "go.mod",
    "pytest.ini",
    "setup.cfg",
    "tsconfig.json",
)

_PROJECT_RULE_FILES = (
    "RIFTSHELL.md",
    "AGENTS.md",
    "CLAUDE.md",
    ".riftshell/rules.md",
    ".cursorrules",
)


@dataclass
class ProjectBrief:
    project_name: str
    fingerprint: str
    languages: list[str] = field(default_factory=list)
    frameworks: list[str] = field(default_factory=list)
    entry_points: list[str] = field(default_factory=list)
    directory_roles: dict[str, str] = field(default_factory=dict)
    test_command: str = ""
    lint_command: str = ""
    build_command: str = ""
    conventions: list[str] = field(default_factory=list)
    file_count: int = 0
    rules_file: str = ""
    custom_rules: str = ""

    def to_prompt_block(self, *, max_chars: int = 3600) -> str:
        lines = [f"Project: **{self.project_name}** ({self.file_count} files)"]
        if self.languages:
            lines.append(f"- Languages: {', '.join(self.languages)}")
        if self.frameworks:
            lines.append(f"- Stack / Libraries: {', '.join(self.frameworks[:10])}")
        if self.entry_points:
            lines.append(f"- Entry points: {', '.join(f'`{e}`' for e in self.entry_points[:5])}")
        cmds: list[str] = []
        if self.test_command:
            cmds.append(f"test=`{self.test_command}`")
        if self.lint_command:
            cmds.append(f"lint=`{self.lint_command}`")
        if self.build_command:
            cmds.append(f"build=`{self.build_command}`")
        if cmds:
            lines.append(f"- Verification commands: {' · '.join(cmds)}")
        if self.directory_roles:
            dir_parts = [f"`{d}/` ({role})" for d, role in list(self.directory_roles.items())[:8]]
            lines.append(f"- Layout: {', '.join(dir_parts)}")
        if self.conventions:
            lines.append(f"- Conventions: {'; '.join(self.conventions[:5])}")
        if self.custom_rules.strip():
            lines.append(f"\n### Project instructions (`{self.rules_file}`)\n{self.custom_rules.strip()[:2200]}")
        text = "\n".join(lines)
        return text[:max_chars]


def _workspace_fingerprint(root: Path, repo_index: RepoIndex) -> str:
    h = hashlib.sha256()
    h.update(str(len(repo_index.all_paths)).encode("utf-8"))
    for rel in (*_MANIFEST_FILES, *_PROJECT_RULE_FILES):
        p = root / rel
        if p.is_file():
            try:
                st = p.stat()
                h.update(f"{rel}:{st.st_size}:{st.st_mtime_ns};".encode("utf-8"))
            except OSError:
                pass
    top_dirs = sorted({rel.split("/", 1)[0] for rel, _ in repo_index.all_paths if "/" in rel})
    h.update(",".join(top_dirs).encode("utf-8"))
    return h.hexdigest()[:16]


def _read_text_safe(path: Path, max_bytes: int = 32_000) -> str:
    if not path.is_file():
        return ""
    try:
        with path.open("rb") as fh:
            return fh.read(max_bytes).decode("utf-8", errors="replace")
    except OSError:
        return ""


def _detect_frameworks_and_commands(root: Path, repo_index: RepoIndex) -> tuple[list[str], str, str, str]:
    frameworks: list[str] = []
    test_cmd = ""
    lint_cmd = ""
    build_cmd = ""
    known = {rel for rel, _ in repo_index.all_paths}

    # Python manifests
    py_manifest = _read_text_safe(root / "pyproject.toml") + "\n" + _read_text_safe(root / "requirements.txt")
    py_low = py_manifest.lower()
    for name, label in (
        ("pyside6", "PySide6 (Qt6)"),
        ("pyqt6", "PyQt6"),
        ("fastapi", "FastAPI"),
        ("django", "Django"),
        ("flask", "Flask"),
        ("pydantic", "Pydantic"),
        ("sqlalchemy", "SQLAlchemy"),
        ("pytest", "pytest"),
        ("ruff", "ruff"),
        ("mypy", "mypy"),
        ("typer", "Typer"),
        ("click", "Click"),
        ("rich", "Rich"),
        ("httpx", "httpx"),
        ("aiohttp", "aiohttp"),
    ):
        if name in py_low and label not in frameworks:
            frameworks.append(label)

    has_py = any(f.language == "python" for f in repo_index.files.values())
    has_tests_dir = any(rel.startswith(("tests/", "test/")) or Path(rel).name.startswith("test_") for rel in known)
    if has_py:
        if "pytest" in py_low or "pytest.ini" in known or has_tests_dir:
            test_cmd = "python -m pytest -q"
        if "ruff" in py_low:
            lint_cmd = "ruff check ."
        elif "mypy" in py_low:
            lint_cmd = "mypy ."
        else:
            lint_cmd = "python -m compileall -q ."

    # Node / JS / TS manifests
    pkg_text = _read_text_safe(root / "package.json")
    if pkg_text:
        try:
            pkg = json.loads(pkg_text)
        except json.JSONDecodeError:
            pkg = {}
        deps = {
            **{k.lower(): v for k, v in (pkg.get("dependencies") or {}).items()},
            **{k.lower(): v for k, v in (pkg.get("devDependencies") or {}).items()},
        }
        for dep, label in (
            ("next", "Next.js"),
            ("react", "React"),
            ("vue", "Vue"),
            ("svelte", "Svelte"),
            ("express", "Express"),
            ("tailwindcss", "Tailwind CSS"),
            ("vite", "Vite"),
            ("typescript", "TypeScript"),
            ("vitest", "Vitest"),
            ("jest", "Jest"),
        ):
            if dep in deps and label not in frameworks:
                frameworks.append(label)
        scripts = pkg.get("scripts") or {}
        if isinstance(scripts, dict):
            if "test" in scripts and not test_cmd:
                test_cmd = "npm test"
            if "lint" in scripts and not lint_cmd:
                lint_cmd = "npm run lint"
            if "build" in scripts and not build_cmd:
                build_cmd = "npm run build"

    # Rust / Go
    if "Cargo.toml" in known:
        if "Rust/Cargo" not in frameworks:
            frameworks.append("Rust/Cargo")
        test_cmd = test_cmd or "cargo test"
        build_cmd = build_cmd or "cargo check"
    if "go.mod" in known:
        if "Go modules" not in frameworks:
            frameworks.append("Go modules")
        test_cmd = test_cmd or "go test ./..."

    return frameworks, test_cmd, lint_cmd, build_cmd


def _detect_conventions(repo_index: RepoIndex) -> list[str]:
    conventions: list[str] = []
    py_files = [f for f in repo_index.files.values() if f.language == "python"]
    if py_files:
        typed_sigs = 0
        total_sigs = 0
        async_count = 0
        for finfo in py_files[:40]:
            for sym in finfo.symbols:
                if sym.kind in {"function", "method"}:
                    total_sigs += 1
                    if "->" in sym.signature or ": " in sym.signature:
                        typed_sigs += 1
                    if sym.signature.startswith("async def"):
                        async_count += 1
        if total_sigs >= 5 and (typed_sigs / total_sigs) >= 0.45:
            conventions.append("Use Python type annotations on function signatures")
        if async_count >= 3:
            conventions.append("Uses async/await idioms where appropriate")
        # Check for dataclasses / future annotations in a small sample
        dc_hits = 0
        future_hits = 0
        for finfo in py_files[:15]:
            p = repo_index.resolve(finfo.rel_path)
            if p and p.is_file():
                head = _read_text_safe(p, max_bytes=2000)
                if "from __future__ import annotations" in head:
                    future_hits += 1
                if "@dataclass" in head:
                    dc_hits += 1
        if future_hits >= 3:
            conventions.append("Uses `from __future__ import annotations`")
        if dc_hits >= 3:
            conventions.append("Uses `@dataclass` for structured data models")
    return conventions


def build_project_brief(root: Path, repo_index: RepoIndex) -> ProjectBrief:
    """Build a fresh ProjectBrief from ``repo_index`` and workspace manifests."""
    repo_index.ensure_indexed()
    fingerprint = _workspace_fingerprint(root, repo_index)

    lang_counts = Counter(finfo.language for finfo in repo_index.files.values())
    languages = [lang for lang, _ in lang_counts.most_common(4)]

    known = {rel for rel, _ in repo_index.all_paths}
    entry_points = [cand for cand in _ENTRY_CANDIDATES if cand in known]

    dir_counts: Counter[str] = Counter()
    for rel, _ in repo_index.all_paths:
        if "/" in rel:
            top = rel.split("/", 1)[0]
            dir_counts[top] += 1
    directory_roles: dict[str, str] = {}
    for top, count in dir_counts.most_common(10):
        role = _DIR_ROLE_HINTS.get(top.lower(), f"{count} file(s)")
        directory_roles[top] = role

    frameworks, test_cmd, lint_cmd, build_cmd = _detect_frameworks_and_commands(root, repo_index)
    conventions = _detect_conventions(repo_index)

    # Derive clean project name from pyproject.toml / package.json / folder name
    project_name = root.name
    py_toml = _read_text_safe(root / "pyproject.toml", max_bytes=4000)
    if m := re.search(r'^\s*name\s*=\s*["\']([^"\']+)["\']', py_toml, flags=re.MULTILINE):
        project_name = m.group(1)
    else:
        pkg_text = _read_text_safe(root / "package.json", max_bytes=4000)
        if pkg_text:
            try:
                pkg_name = json.loads(pkg_text).get("name")
                if isinstance(pkg_name, str) and pkg_name.strip():
                    project_name = pkg_name.strip()
            except json.JSONDecodeError:
                pass

    rules_file = ""
    custom_rules = ""
    for candidate in _PROJECT_RULE_FILES:
        p = root / candidate
        if p.is_file():
            content = _read_text_safe(p, max_bytes=4096).strip()
            if content:
                rules_file = candidate
                custom_rules = content[:2400]
                break

    return ProjectBrief(
        project_name=project_name,
        fingerprint=fingerprint,
        languages=languages,
        frameworks=frameworks,
        entry_points=entry_points,
        directory_roles=directory_roles,
        test_command=test_cmd,
        lint_command=lint_cmd,
        build_command=build_cmd,
        conventions=conventions,
        file_count=len(repo_index.all_paths),
        rules_file=rules_file,
        custom_rules=custom_rules,
    )


def load_or_build_project_brief(root: Path, repo_index: RepoIndex, *, persist: bool = True) -> ProjectBrief:
    """Return cached ProjectBrief if fingerprint matches, otherwise rebuild and cache it."""
    repo_index.ensure_indexed()
    expected_fp = _workspace_fingerprint(root, repo_index)
    cache_path = root / ".riftshell" / "project_brief.json"
    if cache_path.is_file():
        try:
            data = json.loads(cache_path.read_text(encoding="utf-8"))
            if isinstance(data, dict) and data.get("fingerprint") == expected_fp:
                valid = set(ProjectBrief.__dataclass_fields__)
                return ProjectBrief(**{k: v for k, v in data.items() if k in valid})
        except Exception:
            pass

    brief = build_project_brief(root, repo_index)
    if persist:
        try:
            cache_path.parent.mkdir(parents=True, exist_ok=True)
            cache_path.write_text(json.dumps(asdict(brief), indent=2, ensure_ascii=False), encoding="utf-8")
        except OSError:
            pass
    return brief
