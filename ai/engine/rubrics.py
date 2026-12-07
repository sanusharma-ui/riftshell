"""ai/engine/rubrics.py - Domain-adaptive senior engineering & UI craftsmanship rubrics.

Provides compact, high-signal quality checklists injected during planning and code writing
so mid-size local models (like ``qwen3:14b``) and cloud models alike follow senior-level
frontend UX/CSS patterns and backend reliability standards instead of writing minimal toy stubs.
"""
from __future__ import annotations

import re
from pathlib import Path

_FRONTEND_EXTS: frozenset[str] = frozenset(
    {".html", ".htm", ".css", ".scss", ".jsx", ".tsx", ".vue", ".svelte"}
)
_FRONTEND_TASK_RE = re.compile(
    r"\b(?:ui|ux|html|css|scss|style|styles|styling|design|theme|dark\s*mode|light\s*mode|"
    r"responsive|mobile|navbar|sidebar|menu|header|footer|hero|button|buttons|card|cards|"
    r"modal|dialog|drawer|animation|animations|transition|hover|layout|flex|grid|webpage|website)\b",
    re.IGNORECASE,
)

FRONTEND_RUBRIC = (
    "### Frontend & UI Craftsmanship Standards\n"
    "- **Design Tokens & Visual Polish:** Define/reuse `:root` CSS variables (surface colors, text hierarchy, accent, "
    "border, radius, subtle layered box-shadows) with strong contrast and modern spacing (`gap`, `padding`, `clamp()`).\n"
    "- **True Smooth Animations:** Animate GPU-friendly properties (`transform`, `opacity`) with smooth easing "
    "(e.g. `cubic-bezier(0.22, 1, 0.36, 1)`). Never expect `display: none` to transition — combine `opacity: 0; "
    "visibility: hidden; pointer-events: none` for hidden overlays/menus so invisible layers never block clicks.\n"
    "- **Complete Interactive Lifecycle:** Wire both open AND close paths (toggle button, close button, Escape key, "
    "or backdrop click), plus `:hover`, `:focus-visible`, and `:active` states on buttons/links.\n"
    "- **Responsive Layout:** Use `flexbox`/`grid`, `box-sizing: border-box`, fluid widths (`max-width`, `min()`), "
    "and clean `@media (max-width: 768px)` mobile breakpoints without horizontal overflow.\n"
    "- **Cross-File Consistency:** Every DOM `id`/class referenced in JS must exist in HTML and have matching rules in CSS."
)

BACKEND_RUBRIC = (
    "### Engineering & Code Quality Standards\n"
    "- **Complete Logic & Edge Cases:** Handle empty/null inputs, boundary conditions, and error paths explicitly with "
    "clear error messages — never write placeholder stubs, `TODO`s, or silent `except Exception: pass`.\n"
    "- **Contract & Signature Integrity:** Preserve existing public function/class signatures and imports used by callers; "
    "add type annotations consistent with the codebase.\n"
    "- **Clean Modular Structure:** Keep helper functions focused, avoid duplicated magic literals, and ensure any new "
    "module/function is properly wired into its entry point or caller."
)


def detect_task_domains(
    task: str,
    target_files: list[str] | tuple[str, ...] = (),
    project_languages: list[str] | tuple[str, ...] = (),
) -> tuple[bool, bool]:
    """Return ``(is_frontend, is_backend)`` for the active task and files."""
    exts = {Path(f).suffix.lower() for f in target_files if f}
    has_fe_files = bool(exts & _FRONTEND_EXTS)
    has_js_only = bool(exts & {".js", ".ts"})
    has_be_files = bool(exts & {".py", ".pyw", ".go", ".rs", ".java", ".kt", ".cs", ".c", ".cpp"})

    fe_task = bool(_FRONTEND_TASK_RE.search(task or ""))
    langs = {lang.lower() for lang in project_languages}
    is_web_repo = bool(langs & {"html", "css"})

    is_frontend = has_fe_files or (fe_task and (has_js_only or is_web_repo or not target_files))
    is_backend = has_be_files or (not is_frontend)
    return is_frontend, is_backend


def build_craftsmanship_rubric(
    task: str,
    target_files: list[str] | tuple[str, ...] = (),
    project_languages: list[str] | tuple[str, ...] = (),
) -> str:
    """Return a compact domain-matched quality rubric for planning and code generation."""
    is_fe, is_be = detect_task_domains(task, target_files, project_languages)
    blocks: list[str] = []
    if is_fe:
        blocks.append(FRONTEND_RUBRIC)
    if is_be:
        blocks.append(BACKEND_RUBRIC)
    return "\n\n".join(blocks)
