"""ai/engine/repo_index.py - AST & multi-language repo indexer with exact symbol/file reading tools.

Provides:
- Fast incremental indexing (cached by file mtime + size)
- Exact Python AST symbol extraction (full signatures, return types, docstrings, line ranges, imports)
- Multi-language symbol + relative-import extraction (JS/TS, Go, Rust, Java, C/C#, Dart)
- Bidirectional local dependency graph (imports_of & importers_of)
- Exact tools: ``read_file_lines``, ``read_symbol``, ``find_symbol``, ``render_repo_map``,
  and ``build_dependency_context``.
"""
from __future__ import annotations

import ast
import os
import re
from dataclasses import dataclass, field
from pathlib import Path

from ai.workspace_reader import BINARY_SUFFIXES, IGNORED_DIRECTORIES
from ai.workspace_tools import _is_sensitive_file

IGNORED_INDEX_DIRS: frozenset[str] = frozenset(IGNORED_DIRECTORIES) | {
    ".riftshell",
    ".mypy_cache",
    ".ruff_cache",
    ".tox",
    ".next",
    ".nuxt",
    "target",
    "out",
    "coverage",
    ".gradle",
    ".venv-build",
}

MAX_INDEX_FILES = 2000
MAX_INDEX_FILE_BYTES = 600_000

_LANG_BY_SUFFIX: dict[str, str] = {
    ".py": "python",
    ".pyw": "python",
    ".js": "javascript",
    ".jsx": "javascript",
    ".mjs": "javascript",
    ".cjs": "javascript",
    ".ts": "typescript",
    ".tsx": "typescript",
    ".html": "html",
    ".htm": "html",
    ".css": "css",
    ".scss": "css",
    ".go": "go",
    ".rs": "rust",
    ".java": "java",
    ".kt": "kotlin",
    ".cs": "csharp",
    ".c": "c",
    ".h": "c",
    ".cpp": "cpp",
    ".hpp": "cpp",
    ".dart": "dart",
}

_HTML_LINK_RE = re.compile(
    r"""<(?:script[^>]+src|link[^>]+href)\s*=\s*['"](?P<ref>[^'"#?]+)['"]""",
    re.IGNORECASE,
)
_HTML_ID_RE = re.compile(
    r"""<(?P<tag>[a-zA-Z][\w-]*)\b[^>]*\bid\s*=\s*['"](?P<id>[^'"]+)['"]""",
    re.IGNORECASE,
)
_CSS_IMPORT_RE = re.compile(r"""@import\s+(?:url\(\s*)?['"](?P<ref>[^'"]+)['"]""", re.IGNORECASE)
_CSS_SELECTOR_RE = re.compile(r"^(?P<sel>(?:[#.][A-Za-z_][\w-]*|:root)[^{};/@]*?)\s*\{")

_JS_FUNC_RE = re.compile(
    r"^(?P<indent>[ \t]*)(?:export\s+)?(?:default\s+)?(?:async\s+)?"
    r"(?:function\*?\s+(?P<fname>\w+)\s*(?P<fparams>\([^)]*\))(?:\s*:\s*(?P<fret>[^\{;]+))?"
    r"|class\s+(?P<cname>\w+)(?:\s+extends\s+(?P<cbase>[\w.]+))?"
    r"|(?:interface|type)\s+(?P<tname>\w+)"
    r"|(?:const|let|var)\s+(?P<vname>\w+)\s*=\s*(?:async\s*)?(?P<vparams>\([^)]*\)|\w+)\s*=>)"
)
_JS_IMPORT_RE = re.compile(
    r"""(?:import\s+.*?\s+from\s+|require\s*\()\s*['"](?P<spec>\.{1,2}/[^'"]+)['"]"""
)
_GENERIC_SYM_RE = re.compile(
    r"^(?P<indent>[ \t]*)(?:pub(?:\([^)]*\))?\s+)?(?:public|private|protected|internal|static|final|abstract|override|async|\s)*"
    r"(?P<kind>fn|func|struct|enum|interface|class|trait|impl|type)\s+(?P<name>\w+)"
    r"(?P<rest>[^\n{;]*)"
)


@dataclass(frozen=True)
class SymbolInfo:
    name: str
    qualified_name: str
    kind: str  # "class" | "function" | "method" | "interface" | "struct" | "type" | "const"
    file: str
    start_line: int
    end_line: int
    signature: str
    docstring: str = ""
    parent: str = ""

    @property
    def line_span(self) -> str:
        return f"L{self.start_line}-L{self.end_line}"


@dataclass
class FileIndex:
    rel_path: str
    language: str
    line_count: int
    size_bytes: int
    mtime_ns: int
    symbols: list[SymbolInfo] = field(default_factory=list)
    raw_imports: list[str] = field(default_factory=list)
    local_imports: list[str] = field(default_factory=list)


def _first_doc_line(doc: str | None, max_len: int = 110) -> str:
    if not doc:
        return ""
    for line in doc.strip().splitlines():
        cleaned = line.strip()
        if cleaned:
            return cleaned[:max_len] + ("…" if len(cleaned) > max_len else "")
    return ""


def _unparse_safe(node: ast.AST | None) -> str:
    if node is None:
        return ""
    try:
        text = ast.unparse(node)
        return text if len(text) <= 60 else text[:57] + "..."
    except Exception:
        return ""


def _format_py_args(args: ast.arguments) -> str:
    parts: list[str] = []
    pos_all = list(args.posonlyargs) + list(args.args)
    defaults = [None] * (len(pos_all) - len(args.defaults)) + list(args.defaults)
    for idx, (arg, default) in enumerate(zip(pos_all, defaults)):
        item = arg.arg
        if arg.annotation is not None:
            ann = _unparse_safe(arg.annotation)
            if ann:
                item += f": {ann}"
        if default is not None:
            dv = _unparse_safe(default)
            item += f"={dv}" if dv else "=..."
        parts.append(item)
        if args.posonlyargs and idx == len(args.posonlyargs) - 1:
            parts.append("/")
    if args.vararg is not None:
        va = f"*{args.vararg.arg}"
        if args.vararg.annotation is not None:
            ann = _unparse_safe(args.vararg.annotation)
            if ann:
                va += f": {ann}"
        parts.append(va)
    elif args.kwonlyargs:
        parts.append("*")
    for arg, default in zip(args.kwonlyargs, args.kw_defaults):
        item = arg.arg
        if arg.annotation is not None:
            ann = _unparse_safe(arg.annotation)
            if ann:
                item += f": {ann}"
        if default is not None:
            dv = _unparse_safe(default)
            item += f"={dv}" if dv else "=..."
        parts.append(item)
    if args.kwarg is not None:
        kw = f"**{args.kwarg.arg}"
        if args.kwarg.annotation is not None:
            ann = _unparse_safe(args.kwarg.annotation)
            if ann:
                kw += f": {ann}"
        parts.append(kw)
    joined = ", ".join(parts)
    return joined if len(joined) <= 140 else joined[:137] + "..."


def _node_start_line(node: ast.AST) -> int:
    start = getattr(node, "lineno", 1)
    for dec in getattr(node, "decorator_list", ()):
        dec_line = getattr(dec, "lineno", start)
        if dec_line < start:
            start = dec_line
    return start


def _parse_python_file(rel: str, text: str) -> tuple[list[SymbolInfo], list[str]]:
    symbols: list[SymbolInfo] = []
    imports: list[str] = []
    try:
        tree = ast.parse(text, filename=rel)
    except SyntaxError:
        return symbols, imports

    for node in tree.body:
        if isinstance(node, ast.Import):
            for alias in node.names:
                imports.append(alias.name)
        elif isinstance(node, ast.ImportFrom):
            prefix = "." * (node.level or 0)
            mod = f"{prefix}{node.module or ''}"
            if mod:
                imports.append(mod)
            if node.level and not node.module:
                for alias in node.names:
                    imports.append(f"{prefix}{alias.name}")
        elif isinstance(node, ast.ClassDef):
            bases = [_unparse_safe(b) for b in node.bases if _unparse_safe(b)]
            base_txt = f"({', '.join(bases)})" if bases else ""
            start = _node_start_line(node)
            end = getattr(node, "end_lineno", start) or start
            symbols.append(
                SymbolInfo(
                    name=node.name,
                    qualified_name=node.name,
                    kind="class",
                    file=rel,
                    start_line=start,
                    end_line=end,
                    signature=f"class {node.name}{base_txt}",
                    docstring=_first_doc_line(ast.get_docstring(node)),
                )
            )
            for item in node.body:
                if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    m_start = _node_start_line(item)
                    m_end = getattr(item, "end_lineno", m_start) or m_start
                    prefix = "async def" if isinstance(item, ast.AsyncFunctionDef) else "def"
                    ret = _unparse_safe(item.returns)
                    ret_txt = f" -> {ret}" if ret else ""
                    sig = f"{prefix} {item.name}({_format_py_args(item.args)}){ret_txt}"
                    symbols.append(
                        SymbolInfo(
                            name=item.name,
                            qualified_name=f"{node.name}.{item.name}",
                            kind="method",
                            file=rel,
                            start_line=m_start,
                            end_line=m_end,
                            signature=sig,
                            docstring=_first_doc_line(ast.get_docstring(item)),
                            parent=node.name,
                        )
                    )
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            start = _node_start_line(node)
            end = getattr(node, "end_lineno", start) or start
            prefix = "async def" if isinstance(node, ast.AsyncFunctionDef) else "def"
            ret = _unparse_safe(node.returns)
            ret_txt = f" -> {ret}" if ret else ""
            sig = f"{prefix} {node.name}({_format_py_args(node.args)}){ret_txt}"
            symbols.append(
                SymbolInfo(
                    name=node.name,
                    qualified_name=node.name,
                    kind="function",
                    file=rel,
                    start_line=start,
                    end_line=end,
                    signature=sig,
                    docstring=_first_doc_line(ast.get_docstring(node)),
                )
            )
    return symbols, imports


def _estimate_brace_end(lines: list[str], start_idx: int, max_scan: int = 300) -> int:
    depth = 0
    seen_open = False
    limit = min(len(lines), start_idx + max_scan)
    for idx in range(start_idx, limit):
        line = lines[idx]
        opens = line.count("{")
        closes = line.count("}")
        if opens:
            seen_open = True
        depth += opens - closes
        if seen_open and depth <= 0:
            return idx + 1
    return min(len(lines), start_idx + 1)


def _parse_js_ts_file(rel: str, lines: list[str]) -> tuple[list[SymbolInfo], list[str]]:
    symbols: list[SymbolInfo] = []
    imports: list[str] = []
    for line in lines[:120]:
        for match in _JS_IMPORT_RE.finditer(line):
            imports.append(match.group("spec"))
    for idx, line in enumerate(lines):
        match = _JS_FUNC_RE.match(line)
        if not match:
            continue
        start = idx + 1
        end = _estimate_brace_end(lines, idx)
        if fname := match.group("fname"):
            ret = (match.group("fret") or "").strip()
            sig = f"function {fname}{match.group('fparams')}" + (f": {ret}" if ret else "")
            symbols.append(SymbolInfo(fname, fname, "function", rel, start, end, sig[:160]))
        elif cname := match.group("cname"):
            base = match.group("cbase")
            sig = f"class {cname}" + (f" extends {base}" if base else "")
            symbols.append(SymbolInfo(cname, cname, "class", rel, start, end, sig[:160]))
        elif tname := match.group("tname"):
            symbols.append(SymbolInfo(tname, tname, "type", rel, start, end, line.strip()[:160]))
        elif vname := match.group("vname"):
            sig = f"const {vname} = {match.group('vparams')} => ..."
            symbols.append(SymbolInfo(vname, vname, "function", rel, start, end, sig[:160]))
    return symbols, imports


def _parse_html_file(rel: str, lines: list[str]) -> tuple[list[SymbolInfo], list[str]]:
    symbols: list[SymbolInfo] = []
    imports: list[str] = []
    seen_ids: set[str] = set()
    for idx, line in enumerate(lines):
        for match in _HTML_LINK_RE.finditer(line):
            ref = match.group("ref").strip()
            if ref and not ref.startswith(("http://", "https://", "//", "data:")):
                imports.append(ref)
        for match in _HTML_ID_RE.finditer(line):
            elem_id = match.group("id").strip()
            tag = match.group("tag").lower()
            if elem_id and elem_id not in seen_ids:
                seen_ids.add(elem_id)
                symbols.append(
                    SymbolInfo(
                        name=f"#{elem_id}",
                        qualified_name=f"#{elem_id}",
                        kind="element",
                        file=rel,
                        start_line=idx + 1,
                        end_line=idx + 1,
                        signature=f"<{tag} id=\"{elem_id}\">",
                    )
                )
    return symbols, imports


def _parse_css_file(rel: str, lines: list[str]) -> tuple[list[SymbolInfo], list[str]]:
    symbols: list[SymbolInfo] = []
    imports: list[str] = []
    seen_sels: set[str] = set()
    for idx, line in enumerate(lines):
        for match in _CSS_IMPORT_RE.finditer(line):
            ref = match.group("ref").strip()
            if ref and not ref.startswith(("http://", "https://", "//")):
                imports.append(ref)
        stripped = line.strip()
        if m := _CSS_SELECTOR_RE.match(stripped):
            sel = re.sub(r"\s+", " ", m.group("sel")).strip()[:100]
            if sel and sel not in seen_sels:
                seen_sels.add(sel)
                end = _estimate_brace_end(lines, idx, max_scan=80)
                symbols.append(
                    SymbolInfo(
                        name=sel,
                        qualified_name=sel,
                        kind="style",
                        file=rel,
                        start_line=idx + 1,
                        end_line=end,
                        signature=sel,
                    )
                )
    return symbols, imports


def _parse_generic_file(rel: str, lines: list[str]) -> tuple[list[SymbolInfo], list[str]]:
    symbols: list[SymbolInfo] = []
    for idx, line in enumerate(lines):
        match = _GENERIC_SYM_RE.match(line)
        if not match:
            continue
        kind_raw = match.group("kind")
        name = match.group("name")
        rest = match.group("rest").strip()
        kind = "function" if kind_raw in {"fn", "func"} else kind_raw
        start = idx + 1
        end = _estimate_brace_end(lines, idx)
        sig = f"{kind_raw} {name}{(' ' + rest) if rest and not rest.startswith('(') else rest}".strip()
        symbols.append(SymbolInfo(name, name, kind, rel, start, end, sig[:160]))
    return symbols, []


class RepoIndex:
    """AST-backed codebase index with exact symbol/file reading and dependency resolution."""

    def __init__(self, root: Path, *, allow_outside_workspace: bool = False) -> None:
        self.root = Path(root).resolve(strict=False)
        self.allow_outside_workspace = allow_outside_workspace
        self.files: dict[str, FileIndex] = {}
        self.all_paths: list[tuple[str, int]] = []
        self._importers: dict[str, list[str]] = {}
        self._indexed = False

    def _rel(self, path: Path) -> str:
        try:
            return path.resolve(strict=False).relative_to(self.root).as_posix()
        except ValueError:
            return str(path)

    def resolve(self, raw: str) -> Path | None:
        cleaned = (raw or "").strip().strip("`'\"").replace("\\", "/")
        if not cleaned:
            return None
        target = Path(cleaned)
        if not target.is_absolute():
            target = self.root / target
        target = target.resolve(strict=False)
        try:
            target.relative_to(self.root)
        except ValueError:
            if not self.allow_outside_workspace:
                return None
        if _is_sensitive_file(target):
            return None
        return target

    def find_file(self, name: str) -> str | None:
        cleaned = (name or "").strip().strip("`'\"").replace("\\", "/").lstrip("./")
        if not cleaned:
            return None
        known = {rel for rel, _ in self.all_paths}
        if cleaned in known:
            return cleaned
        lowered = cleaned.lower()
        matches = [p for p in known if p.lower() == lowered or p.lower().endswith("/" + lowered)]
        if matches:
            return sorted(matches, key=lambda p: (p.count("/"), len(p)))[0]
        return None

    def scan(self, *, force: bool = False) -> None:
        """Scan and incrementally index workspace source files + local import graph."""
        discovered: list[tuple[str, int, int, Path]] = []
        for dirpath, dirnames, filenames in os.walk(self.root):
            dirnames[:] = sorted(
                d for d in dirnames
                if d not in IGNORED_INDEX_DIRS and not (d.startswith(".") and d not in {".github"})
            )
            for name in sorted(filenames):
                path = Path(dirpath) / name
                if path.suffix.lower() in BINARY_SUFFIXES or _is_sensitive_file(path):
                    continue
                try:
                    st = path.stat()
                except OSError:
                    continue
                discovered.append((self._rel(path), st.st_size, st.st_mtime_ns, path))
                if len(discovered) >= MAX_INDEX_FILES:
                    break
            if len(discovered) >= MAX_INDEX_FILES:
                break

        discovered.sort(key=lambda item: (item[0].count("/"), item[0].lower()))
        self.all_paths = [(rel, size) for rel, size, _, _ in discovered]
        live_rels = {rel for rel, _, _, _ in discovered}
        for stale in list(self.files):
            if stale not in live_rels:
                self.files.pop(stale, None)

        for rel, size, mtime_ns, path in discovered:
            lang = _LANG_BY_SUFFIX.get(path.suffix.lower())
            if not lang or size > MAX_INDEX_FILE_BYTES:
                continue
            cached = self.files.get(rel)
            if not force and cached is not None and cached.mtime_ns == mtime_ns and cached.size_bytes == size:
                continue
            try:
                text = path.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            lines = text.replace("\r\n", "\n").split("\n")
            if lang == "python":
                syms, raw_imps = _parse_python_file(rel, text)
            elif lang in {"javascript", "typescript"}:
                syms, raw_imps = _parse_js_ts_file(rel, lines)
            elif lang == "html":
                syms, raw_imps = _parse_html_file(rel, lines)
            elif lang == "css":
                syms, raw_imps = _parse_css_file(rel, lines)
            else:
                syms, raw_imps = _parse_generic_file(rel, lines)
            self.files[rel] = FileIndex(
                rel_path=rel,
                language=lang,
                line_count=len(lines),
                size_bytes=size,
                mtime_ns=mtime_ns,
                symbols=syms,
                raw_imports=raw_imps,
            )

        self._build_import_graph()
        self._indexed = True

    def ensure_indexed(self) -> None:
        if not self._indexed:
            self.scan()

    def invalidate(self, rel: str) -> None:
        """Re-index a single modified file immediately."""
        norm = rel.replace("\\", "/").lstrip("./")
        target = self.resolve(norm)
        if target is None or not target.is_file():
            self.files.pop(norm, None)
            self._build_import_graph()
            return
        try:
            st = target.stat()
            text = target.read_text(encoding="utf-8", errors="replace")
        except OSError:
            return
        lang = _LANG_BY_SUFFIX.get(target.suffix.lower())
        if not lang or st.st_size > MAX_INDEX_FILE_BYTES:
            return
        lines = text.replace("\r\n", "\n").split("\n")
        if lang == "python":
            syms, raw_imps = _parse_python_file(norm, text)
        elif lang in {"javascript", "typescript"}:
            syms, raw_imps = _parse_js_ts_file(norm, lines)
        elif lang == "html":
            syms, raw_imps = _parse_html_file(norm, lines)
        elif lang == "css":
            syms, raw_imps = _parse_css_file(norm, lines)
        else:
            syms, raw_imps = _parse_generic_file(norm, lines)
        self.files[norm] = FileIndex(
            rel_path=norm,
            language=lang,
            line_count=len(lines),
            size_bytes=st.st_size,
            mtime_ns=st.st_mtime_ns,
            symbols=syms,
            raw_imports=raw_imps,
        )
        if not any(r == norm for r, _ in self.all_paths):
            self.all_paths.append((norm, st.st_size))
        self._build_import_graph()

    def _resolve_import(self, source_rel: str, spec: str, language: str, known: set[str]) -> str | None:
        if language == "python":
            if spec.startswith("."):
                dots = len(spec) - len(spec.lstrip("."))
                remainder = spec.lstrip(".")
                parent = Path(source_rel).parent
                for _ in range(max(0, dots - 1)):
                    parent = parent.parent
                base = (parent / remainder.replace(".", "/")).as_posix() if remainder else parent.as_posix()
            else:
                base = spec.replace(".", "/")
            for cand in (f"{base}.py", f"{base}/__init__.py"):
                cand_norm = cand.lstrip("./")
                if cand_norm in known:
                    return cand_norm
            # Try parent package if importing a symbol from module
            if "/" in base:
                parent_base = base.rsplit("/", 1)[0]
                for cand in (f"{parent_base}.py", f"{parent_base}/__init__.py"):
                    cand_norm = cand.lstrip("./")
                    if cand_norm in known:
                        return cand_norm
            return None
        if language in {"javascript", "typescript"} and spec.startswith("."):
            joined = (Path(source_rel).parent / spec).as_posix()
            # Normalize .. segments
            parts: list[str] = []
            for part in joined.split("/"):
                if part in {"", "."}:
                    continue
                if part == ".." and parts:
                    parts.pop()
                elif part != "..":
                    parts.append(part)
            norm = "/".join(parts)
            for suffix in ("", ".ts", ".tsx", ".js", ".jsx", "/index.ts", "/index.tsx", "/index.js"):
                cand = norm + suffix
                if cand in known:
                    return cand
        if language in {"html", "css"}:
            cleaned_spec = spec.strip().split("?", 1)[0].split("#", 1)[0]
            if not cleaned_spec:
                return None
            candidates_raw = (
                [cleaned_spec.lstrip("/")]
                if cleaned_spec.startswith("/")
                else [(Path(source_rel).parent / cleaned_spec).as_posix(), cleaned_spec.lstrip("./")]
            )
            for raw_cand in candidates_raw:
                parts = []
                for part in raw_cand.split("/"):
                    if part in {"", "."}:
                        continue
                    if part == ".." and parts:
                        parts.pop()
                    elif part != "..":
                        parts.append(part)
                norm = "/".join(parts)
                if norm in known:
                    return norm
        return None

    def _build_import_graph(self) -> None:
        known = {rel for rel, _ in self.all_paths}
        importers: dict[str, list[str]] = {}
        for rel, finfo in self.files.items():
            resolved_list: list[str] = []
            seen: set[str] = set()
            for spec in finfo.raw_imports:
                target = self._resolve_import(rel, spec, finfo.language, known)
                if target and target != rel and target not in seen:
                    seen.add(target)
                    resolved_list.append(target)
                    importers.setdefault(target, []).append(rel)
            finfo.local_imports = resolved_list
        self._importers = {k: sorted(set(v)) for k, v in importers.items()}

    def imports_of(self, rel: str) -> list[str]:
        finfo = self.files.get(rel)
        return list(finfo.local_imports) if finfo else []

    def importers_of(self, rel: str) -> list[str]:
        return list(self._importers.get(rel, ()))

    # ------------------------------------------------------------ Exact Tools

    def find_symbol(self, query: str, *, file_filter: str = "", limit: int = 25) -> list[SymbolInfo]:
        """Find symbols by exact, suffix, or substring match (ranked)."""
        self.ensure_indexed()
        q = (query or "").strip()
        if not q:
            return []
        q_low = q.lower()
        file_low = (file_filter or "").strip().lower().replace("\\", "/")
        scored: list[tuple[int, int, SymbolInfo]] = []
        for rel, finfo in self.files.items():
            if file_low and file_low not in rel.lower():
                continue
            for sym in finfo.symbols:
                name_low = sym.name.lower()
                qual_low = sym.qualified_name.lower()
                if qual_low == q_low or name_low == q_low:
                    rank = 0
                elif qual_low.endswith("." + q_low) or name_low.startswith(q_low):
                    rank = 1
                elif q_low in qual_low:
                    rank = 2
                else:
                    continue
                scored.append((rank, len(sym.qualified_name), sym))
        scored.sort(key=lambda item: (item[0], item[1], item[2].file, item[2].start_line))
        return [sym for _, _, sym in scored[:limit]]

    def read_symbol(self, symbol_name: str, *, rel_path: str = "", max_lines: int = 220) -> tuple[str, SymbolInfo | None]:
        """Read the exact full source code of a symbol (class, function, or Class.method) with line numbers."""
        self.ensure_indexed()
        resolved_file = self.find_file(rel_path) if rel_path else ""
        matches = self.find_symbol(symbol_name, file_filter=resolved_file or "", limit=5)
        if not matches:
            scope_hint = f" in `{rel_path}`" if rel_path else ""
            return f"Symbol `{symbol_name}` not found{scope_hint}.", None
        sym = matches[0]
        target = self.resolve(sym.file)
        if target is None or not target.is_file():
            return f"Cannot read file `{sym.file}` for symbol `{sym.qualified_name}`.", None
        try:
            lines = target.read_text(encoding="utf-8", errors="replace").replace("\r\n", "\n").split("\n")
        except OSError as exc:
            return f"Could not read `{sym.file}`: {exc}", None
        start = max(1, sym.start_line)
        end = min(len(lines), sym.end_line)
        truncated = False
        if end - start + 1 > max_lines:
            end = start + max_lines - 1
            truncated = True
        numbered = "\n".join(f"{n:>5}| {lines[n - 1]}" for n in range(start, end + 1))
        header = f"### Symbol `{sym.qualified_name}` in `{sym.file}` (lines {start}-{end} of {len(lines)})"
        if truncated:
            header += f" [truncated at {max_lines} lines; full symbol ends at L{sym.end_line}]"
        other_note = ""
        if len(matches) > 1:
            others = ", ".join(f"{m.file}:{m.start_line} ({m.qualified_name})" for m in matches[1:4])
            other_note = f"\n(Other matches: {others})"
        return f"{header}\n{numbered}{other_note}", sym

    def read_file_lines(self, rel_path: str, start_line: int = 1, end_line: int = 160) -> tuple[str, str | None, int, int, int]:
        """Read exact numbered lines of a file. Returns (formatted_text, resolved_rel, start, end, total)."""
        self.ensure_indexed()
        resolved_rel = self.find_file(rel_path) or rel_path.replace("\\", "/").lstrip("./")
        target = self.resolve(resolved_rel)
        if target is None or not target.is_file():
            return f"File not found or blocked: `{rel_path}`", None, 0, 0, 0
        try:
            lines = target.read_text(encoding="utf-8", errors="replace").replace("\r\n", "\n").split("\n")
        except OSError as exc:
            return f"Could not read `{rel_path}`: {exc}", None, 0, 0, 0
        total = len(lines)
        start = max(1, int(start_line or 1))
        end = min(total, int(end_line or (start + 159)))
        if end - start + 1 > 400:
            end = start + 399
        if start > total:
            return f"Start line {start} exceeds `{resolved_rel}` length ({total} lines).", resolved_rel, start, total, total
        numbered = "\n".join(f"{n:>5}| {lines[n - 1]}" for n in range(start, end + 1))
        enclosing = self._enclosing_symbol(resolved_rel, start)
        ctx_hint = f" · inside `{enclosing.qualified_name}` ({enclosing.line_span})" if enclosing else ""
        header = f"### {resolved_rel} (lines {start}-{end} of {total}{ctx_hint})"
        return f"{header}\n{numbered}", resolved_rel, start, end, total

    def _enclosing_symbol(self, rel: str, line_no: int) -> SymbolInfo | None:
        finfo = self.files.get(rel)
        if not finfo:
            return None
        best: SymbolInfo | None = None
        for sym in finfo.symbols:
            if sym.start_line <= line_no <= sym.end_line:
                if best is None or (sym.end_line - sym.start_line) < (best.end_line - best.start_line):
                    best = sym
        return best

    # ------------------------------------------------ High-Signal Repo Map & Contracts

    def render_repo_map(
        self,
        *,
        priority_order: list[str] | None = None,
        max_chars: int = 8_000,
        max_symbols_per_file: int = 30,
    ) -> str:
        """Render a compact, signature-rich repo map with exact line ranges."""
        self.ensure_indexed()
        ordered = priority_order if priority_order is not None else [rel for rel, _ in self.all_paths]
        parts: list[str] = []
        used = 0
        for rel in ordered:
            finfo = self.files.get(rel)
            if not finfo or not finfo.symbols:
                continue
            sym_entries: list[str] = []
            for sym in finfo.symbols[:max_symbols_per_file]:
                sig = sym.signature
                if sym.kind == "method" and sym.parent:
                    sig = f"{sym.parent}.{sig}"
                sym_entries.append(f"{sig} [{sym.line_span}]")
            if len(finfo.symbols) > max_symbols_per_file:
                sym_entries.append(f"…(+{len(finfo.symbols) - max_symbols_per_file} more)")
            imp_hint = ""
            if finfo.local_imports:
                imp_hint = f"  imports: {', '.join(finfo.local_imports[:5])}"
            block = f"{rel} ({finfo.line_count}L):{imp_hint}\n  " + "\n  ".join(sym_entries)
            if used + len(block) + 1 > max_chars:
                # Fall back to compact single-line summary if near budget
                compact = f"{rel} ({finfo.line_count}L): " + ", ".join(
                    f"{s.qualified_name}:{s.start_line}" for s in finfo.symbols[:20]
                )
                if used + len(compact) + 1 <= max_chars:
                    parts.append(compact)
                    used += len(compact) + 1
                else:
                    break
            else:
                parts.append(block)
                used += len(block) + 1
        return "\n".join(parts)

    def build_dependency_context(
        self,
        target_files: list[str],
        *,
        extra_refs: list[str] | None = None,
        max_chars: int = 7_500,
    ) -> str:
        """Build real API contracts (signatures + docstrings + callers) for files related to ``target_files``."""
        self.ensure_indexed()
        target_set = set(target_files)
        ordered_refs: list[tuple[str, str]] = []  # (rel, relation)
        seen: set[str] = set(target_set)

        for ref in extra_refs or ():
            resolved = self.find_file(ref) or ref
            if resolved not in seen and resolved in self.files:
                seen.add(resolved)
                ordered_refs.append((resolved, "referenced"))

        for target in target_files:
            for dep in self.imports_of(target):
                if dep not in seen:
                    seen.add(dep)
                    ordered_refs.append((dep, f"imported by {target}"))

        for target in target_files:
            for caller in self.importers_of(target):
                if caller not in seen:
                    seen.add(caller)
                    ordered_refs.append((caller, f"imports {target}"))

        # Web sibling coupling: if editing HTML/CSS/JS, also surface sibling HTML/CSS/entry files in the same folder
        web_langs = {"html", "css", "javascript", "typescript"}
        for target in target_files:
            t_info = self.files.get(target)
            t_lang = t_info.language if t_info else _LANG_BY_SUFFIX.get(Path(target).suffix.lower(), "")
            if t_lang not in web_langs:
                continue
            parent = Path(target).parent.as_posix()
            for rel, finfo in self.files.items():
                if rel in seen:
                    continue
                if finfo.language in web_langs and Path(rel).parent.as_posix() == parent:
                    seen.add(rel)
                    ordered_refs.append((rel, f"sibling web file in {parent or '.'}"))

        sections: list[str] = []
        used = 0
        for rel, relation in ordered_refs[:8]:
            finfo = self.files.get(rel)
            if not finfo:
                continue
            lines_out = [f"### {rel} ({relation}, {finfo.line_count} lines)"]
            # For compact HTML/CSS files, include full source so exact DOM IDs, tags, links & CSS classes are visible
            if finfo.language in {"html", "css"} and finfo.size_bytes <= 4_500:
                target_path = self.resolve(rel)
                if target_path and target_path.is_file():
                    try:
                        full_text = target_path.read_text(encoding="utf-8", errors="replace").strip()
                        lines_out.append(f"```{finfo.language}\n{full_text}\n```")
                    except OSError:
                        pass
            elif finfo.symbols:
                for sym in finfo.symbols[:35]:
                    doc = f"  # {sym.docstring}" if sym.docstring else ""
                    prefix = "  " if sym.kind == "method" else ""
                    lines_out.append(f"{prefix}{sym.signature} [{sym.line_span}]{doc}")
                if len(finfo.symbols) > 35:
                    lines_out.append(f"  … (+{len(finfo.symbols) - 35} more symbols)")
            else:
                # Non-symbol file (e.g. config/CSS): include bounded head
                target_path = self.resolve(rel)
                if target_path and target_path.is_file():
                    try:
                        head = target_path.read_text(encoding="utf-8", errors="replace").splitlines()[:40]
                        lines_out.append("```\n" + "\n".join(head) + "\n```")
                    except OSError:
                        pass
            block = "\n".join(lines_out)
            if used + len(block) + 2 > max_chars:
                break
            sections.append(block)
            used += len(block) + 2
        return "\n\n".join(sections)
