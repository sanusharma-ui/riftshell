"""temp_monitor/pdf_report.py - Pure-Python in-memory diagnostic report.pdf generator.

Zero external dependencies, zero disk writes: returns valid multi-page PDF 1.4 bytes
directly in memory for download from the temporary Web Control Panel.
"""
from __future__ import annotations

import json
import textwrap
import zlib
from datetime import datetime
from typing import Any

# A4 geometry in points
PAGE_W = 595.28
PAGE_H = 841.89
MARGIN_L = 42.0
MARGIN_R = 42.0
MARGIN_T = 46.0
MARGIN_B = 46.0
CONTENT_W = PAGE_W - MARGIN_L - MARGIN_R

# Clean ASCII transliteration for standard PDF Type1 fonts (WinAnsiEncoding)
_UNICODE_REPLACEMENTS = {
    "\u2014": "--",
    "\u2013": "-",
    "\u2018": "'",
    "\u2019": "'",
    "\u201c": '"',
    "\u201d": '"',
    "\u2026": "...",
    "\u2022": "*",
    "\u00b7": "|",
    "\u2192": "->",
    "\u2190": "<-",
    "\u2713": "[OK]",
    "\u2715": "[X]",
    "\u2212": "-",
    "\u00d7": "x",
    "\u25c8": "*",
    "\u25c6": "*",
    "\u25b6": ">",
    "\u203a": ">",
    "\u26a1": "[!]",
    "\u26e8": "[SEC]",
    "\u2699": "[CFG]",
    "\u2315": "[?]",
    "\u25b3": "[!]",
    "\u25f7": "[T]",
    "\u00a0": " ",
}


def _to_pdf_text(text: Any) -> str:
    raw = str(text or "")
    for src, dst in _UNICODE_REPLACEMENTS.items():
        raw = raw.replace(src, dst)
    # Keep printable Latin-1 / ASCII; replace unsupported codepoints safely
    cleaned_chars: list[str] = []
    for ch in raw:
        code = ord(ch)
        if ch in "\t\n\r":
            cleaned_chars.append(" " if ch == "\t" else ch)
        elif 32 <= code <= 126 or 160 <= code <= 255:
            cleaned_chars.append(ch)
        else:
            cleaned_chars.append("?")
    return "".join(cleaned_chars)


def _escape_pdf_literal(s: str) -> str:
    return s.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")


class _PDFBuilder:
    """Lightweight multi-page PDF 1.4 layout engine using Helvetica, Helvetica-Bold, and Courier."""

    # Font keys: F1=Helvetica, F2=Helvetica-Bold, F3=Courier
    _AVG_CHAR_WIDTH = {
        "F1": 0.52,
        "F2": 0.56,
        "F3": 0.60,
    }

    def __init__(self, footer_left: str) -> None:
        self.footer_left = _to_pdf_text(footer_left)
        self.pages: list[list[str]] = []
        self.y = PAGE_H - MARGIN_T
        self._new_page()

    def _new_page(self) -> None:
        self.pages.append([])
        self.y = PAGE_H - MARGIN_T

    def _cur(self) -> list[str]:
        return self.pages[-1]

    def _ensure_space(self, needed_pt: float) -> None:
        if self.y - needed_pt < MARGIN_B + 16:
            self._new_page()

    def add_spacer(self, pt: float = 8.0) -> None:
        self.y -= pt
        if self.y < MARGIN_B + 16:
            self._new_page()

    def draw_rect(
        self,
        x: float,
        y_bottom: float,
        w: float,
        h: float,
        *,
        fill_rgb: tuple[float, float, float] | None = None,
        stroke_rgb: tuple[float, float, float] | None = None,
        line_width: float = 0.6,
    ) -> None:
        ops = ["q"]
        if fill_rgb is not None:
            ops.append(f"{fill_rgb[0]:.3f} {fill_rgb[1]:.3f} {fill_rgb[2]:.3f} rg")
        if stroke_rgb is not None:
            ops.append(f"{stroke_rgb[0]:.3f} {stroke_rgb[1]:.3f} {stroke_rgb[2]:.3f} RG")
            ops.append(f"{line_width:.2f} w")
        ops.append(f"{x:.2f} {y_bottom:.2f} {w:.2f} {h:.2f} re")
        if fill_rgb is not None and stroke_rgb is not None:
            ops.append("B")
        elif fill_rgb is not None:
            ops.append("f")
        elif stroke_rgb is not None:
            ops.append("S")
        ops.append("Q")
        self._cur().append("\n".join(ops))

    def draw_line(
        self,
        x1: float,
        y1: float,
        x2: float,
        y2: float,
        *,
        rgb: tuple[float, float, float] = (0.82, 0.85, 0.89),
        width: float = 0.6,
    ) -> None:
        self._cur().append(
            f"q {rgb[0]:.3f} {rgb[1]:.3f} {rgb[2]:.3f} RG {width:.2f} w "
            f"{x1:.2f} {y1:.2f} m {x2:.2f} {y2:.2f} l S Q"
        )

    def draw_text_line(
        self,
        text: str,
        x: float,
        y: float,
        *,
        font: str = "F1",
        size: float = 9.0,
        rgb: tuple[float, float, float] = (0.12, 0.14, 0.18),
    ) -> None:
        safe = _escape_pdf_literal(_to_pdf_text(text))
        self._cur().append(
            f"BT /{font} {size:.1f} Tf {rgb[0]:.3f} {rgb[1]:.3f} {rgb[2]:.3f} rg "
            f"1 0 0 1 {x:.2f} {y:.2f} Tm ({safe}) Tj ET"
        )

    def _wrap(self, text: str, width_pt: float, font: str, size: float) -> list[str]:
        clean = _to_pdf_text(text)
        char_w = max(1.0, self._AVG_CHAR_WIDTH.get(font, 0.55) * size)
        max_cols = max(16, int(width_pt / char_w))
        lines: list[str] = []
        for raw_line in clean.splitlines() or [""]:
            if not raw_line:
                lines.append("")
                continue
            wrapped = textwrap.wrap(
                raw_line,
                width=max_cols,
                break_long_words=True,
                break_on_hyphens=False,
                replace_whitespace=False,
            )
            lines.extend(wrapped or [""])
        return lines

    def add_banner(self, title: str, subtitle: str, status_text: str, status_rgb: tuple[float, float, float]) -> None:
        banner_h = 58.0
        self._ensure_space(banner_h + 12)
        y_bottom = self.y - banner_h
        self.draw_rect(MARGIN_L, y_bottom, CONTENT_W, banner_h, fill_rgb=(0.07, 0.10, 0.15))
        self.draw_rect(MARGIN_L, y_bottom, 4.0, banner_h, fill_rgb=status_rgb)
        self.draw_text_line(title, MARGIN_L + 14, y_bottom + 36, font="F2", size=14.0, rgb=(0.97, 0.98, 1.0))
        self.draw_text_line(subtitle, MARGIN_L + 14, y_bottom + 18, font="F1", size=8.5, rgb=(0.74, 0.80, 0.88))

        badge_w = min(130.0, max(68.0, len(status_text) * 6.4 + 18.0))
        badge_x = PAGE_W - MARGIN_R - badge_w - 10.0
        badge_y = y_bottom + 20.0
        self.draw_rect(badge_x, badge_y, badge_w, 19.0, fill_rgb=status_rgb)
        self.draw_text_line(status_text, badge_x + 9.0, badge_y + 6.0, font="F2", size=8.5, rgb=(1.0, 1.0, 1.0))
        self.y = y_bottom - 14.0

    def add_section_heading(self, title: str) -> None:
        self._ensure_space(34.0)
        self.y -= 4.0
        self.draw_text_line(title, MARGIN_L, self.y, font="F2", size=11.0, rgb=(0.08, 0.18, 0.30))
        self.y -= 5.0
        self.draw_line(MARGIN_L, self.y, PAGE_W - MARGIN_R, self.y, rgb=(0.14, 0.58, 0.48), width=1.1)
        self.y -= 12.0

    def add_kv_grid(self, rows: list[tuple[str, str]]) -> None:
        label_w = 132.0
        val_x = MARGIN_L + label_w
        val_w = CONTENT_W - label_w
        line_h = 12.5
        for key, val in rows:
            wrapped = self._wrap(val or "-", val_w, "F1", 8.8)
            needed = max(1, len(wrapped)) * line_h + 3.0
            self._ensure_space(needed)
            self.draw_text_line(f"{key}:", MARGIN_L, self.y, font="F2", size=8.8, rgb=(0.24, 0.29, 0.36))
            for i, line in enumerate(wrapped):
                self.draw_text_line(line, val_x, self.y - i * line_h, font="F1", size=8.8, rgb=(0.11, 0.13, 0.17))
            self.y -= needed
        self.y -= 4.0

    def add_paragraph(
        self,
        text: str,
        *,
        font: str = "F1",
        size: float = 8.8,
        indent: float = 0.0,
        rgb: tuple[float, float, float] = (0.14, 0.16, 0.20),
        leading: float | None = None,
    ) -> None:
        line_h = leading or (size + 3.4)
        lines = self._wrap(text, CONTENT_W - indent, font, size)
        for line in lines:
            self._ensure_space(line_h + 2.0)
            self.draw_text_line(line, MARGIN_L + indent, self.y, font=font, size=size, rgb=rgb)
            self.y -= line_h

    def add_code_block(self, text: str, *, indent: float = 10.0, max_lines: int = 38) -> None:
        size = 7.6
        line_h = 10.2
        box_x = MARGIN_L + indent
        box_w = CONTENT_W - indent
        lines = self._wrap(text, box_w - 12.0, "F3", size)
        if len(lines) > max_lines:
            omitted = len(lines) - max_lines
            lines = lines[:max_lines] + [f"... ({omitted} more wrapped lines omitted for brevity)"]

        # Render in chunks so long code blocks paginate cleanly without overflowing a page
        idx = 0
        while idx < len(lines):
            avail_h = self.y - (MARGIN_B + 22.0)
            fit = max(1, int((avail_h - 10.0) / line_h))
            if fit < 2 and avail_h < 40.0:
                self._new_page()
                continue
            chunk = lines[idx : idx + fit]
            idx += len(chunk)
            block_h = len(chunk) * line_h + 8.0
            y_bottom = self.y - block_h + 4.0
            self.draw_rect(
                box_x,
                y_bottom,
                box_w,
                block_h,
                fill_rgb=(0.95, 0.96, 0.98),
                stroke_rgb=(0.84, 0.87, 0.91),
                line_width=0.5,
            )
            ty = self.y - 6.0
            for ln in chunk:
                self.draw_text_line(ln, box_x + 6.0, ty, font="F3", size=size, rgb=(0.15, 0.18, 0.24))
                ty -= line_h
            self.y = y_bottom - 6.0

    def add_table(self, headers: list[str], rows: list[list[str]], col_widths: list[float]) -> None:
        header_h = 18.0
        row_line_h = 11.5

        def _draw_header() -> None:
            self._ensure_space(header_h + 20.0)
            y_bottom = self.y - header_h + 4.0
            self.draw_rect(MARGIN_L, y_bottom, sum(col_widths), header_h, fill_rgb=(0.11, 0.16, 0.23))
            cx = MARGIN_L + 4.0
            for hdr, cw in zip(headers, col_widths, strict=False):
                self.draw_text_line(hdr, cx, y_bottom + 5.5, font="F2", size=8.2, rgb=(0.97, 0.98, 1.0))
                cx += cw
            self.y = y_bottom - 4.0

        _draw_header()
        for r_idx, row in enumerate(rows):
            wrapped_cells = [
                self._wrap(str(cell), max(16.0, cw - 8.0), "F1", 8.0)
                for cell, cw in zip(row, col_widths, strict=False)
            ]
            max_lines = max((len(c) for c in wrapped_cells), default=1)
            row_h = max_lines * row_line_h + 6.0
            if self.y - row_h < MARGIN_B + 18.0:
                self._new_page()
                _draw_header()
            y_bottom = self.y - row_h + 4.0
            fill = (0.97, 0.98, 0.99) if r_idx % 2 == 1 else (1.0, 1.0, 1.0)
            self.draw_rect(MARGIN_L, y_bottom, sum(col_widths), row_h, fill_rgb=fill, stroke_rgb=(0.88, 0.90, 0.93), line_width=0.4)
            cx = MARGIN_L + 4.0
            for lines_cell, cw in zip(wrapped_cells, col_widths, strict=False):
                ty = self.y - 6.5
                for ln in lines_cell:
                    self.draw_text_line(ln, cx, ty, font="F1", size=8.0, rgb=(0.14, 0.17, 0.22))
                    ty -= row_line_h
                cx += cw
            self.y = y_bottom - 2.0
        self.y -= 6.0

    def build_bytes(self) -> bytes:
        total_pages = len(self.pages)
        # Stamp page footers onto every page before serializing
        for idx, ops in enumerate(self.pages, start=1):
            footer_y = MARGIN_B - 18.0
            ops.append(
                f"q 0.85 0.87 0.90 RG 0.5 w {MARGIN_L:.2f} {footer_y + 11.0:.2f} m "
                f"{PAGE_W - MARGIN_R:.2f} {footer_y + 11.0:.2f} l S Q"
            )
            left_lit = _escape_pdf_literal(self.footer_left)
            right_lit = _escape_pdf_literal(f"Page {idx} of {total_pages}")
            ops.append(
                f"BT /F1 7.8 Tf 0.45 0.49 0.55 rg 1 0 0 1 {MARGIN_L:.2f} {footer_y:.2f} Tm ({left_lit}) Tj ET"
            )
            right_x = PAGE_W - MARGIN_R - len(f"Page {idx} of {total_pages}") * 4.4
            ops.append(
                f"BT /F1 7.8 Tf 0.45 0.49 0.55 rg 1 0 0 1 {right_x:.2f} {footer_y:.2f} Tm ({right_lit}) Tj ET"
            )

        # Assemble PDF 1.4 objects
        # 1: Catalog, 2: Pages, 3: F1 Helvetica, 4: F2 Helvetica-Bold, 5: F3 Courier
        # For each page i: content_obj = 6 + 2*i, page_obj = 7 + 2*i
        objects: list[bytes] = []
        page_obj_ids = [7 + 2 * i for i in range(total_pages)]
        kids_ref = " ".join(f"{pid} 0 R" for pid in page_obj_ids)

        objects.append(b"<< /Type /Catalog /Pages 2 0 R >>")
        objects.append(f"<< /Type /Pages /Kids [{kids_ref}] /Count {total_pages} >>".encode("ascii"))
        objects.append(b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica /Encoding /WinAnsiEncoding >>")
        objects.append(b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica-Bold /Encoding /WinAnsiEncoding >>")
        objects.append(b"<< /Type /Font /Subtype /Type1 /BaseFont /Courier /Encoding /WinAnsiEncoding >>")

        for i, ops in enumerate(self.pages):
            stream_bytes = "\n".join(ops).encode("latin-1", errors="replace")
            compressed = zlib.compress(stream_bytes, level=6)
            content_obj = (
                f"<< /Length {len(compressed)} /Filter /FlateDecode >>\nstream\n".encode("ascii")
                + compressed
                + b"\nendstream"
            )
            content_id = 6 + 2 * i
            page_obj = (
                f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 {PAGE_W:.2f} {PAGE_H:.2f}] "
                f"/Resources << /Font << /F1 3 0 R /F2 4 0 R /F3 5 0 R >> >> "
                f"/Contents {content_id} 0 R >>"
            ).encode("ascii")
            objects.append(content_obj)
            objects.append(page_obj)

        out = bytearray()
        out.extend(b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n")
        offsets: list[int] = [0]
        for obj_num, body in enumerate(objects, start=1):
            offsets.append(len(out))
            out.extend(f"{obj_num} 0 obj\n".encode("ascii"))
            out.extend(body)
            out.extend(b"\nendobj\n")

        xref_pos = len(out)
        out.extend(f"xref\n0 {len(objects) + 1}\n".encode("ascii"))
        out.extend(b"0000000000 65535 f \n")
        for off in offsets[1:]:
            out.extend(f"{off:010d} 00000 n \n".encode("ascii"))
        out.extend(
            f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\n"
            f"startxref\n{xref_pos}\n%%EOF\n".encode("ascii")
        )
        return bytes(out)


def build_run_report_pdf(run: dict[str, Any]) -> bytes:
    """Build a comprehensive diagnostic report.pdf in memory from a RunRecord snapshot."""
    run_id = str(run.get("run_id") or "unknown")
    status = str(run.get("status") or "unknown").upper()
    status_rgb = {
        "COMPLETED": (0.08, 0.58, 0.42),
        "FAILED": (0.78, 0.20, 0.22),
        "STOPPED": (0.78, 0.48, 0.10),
        "DISMISSED": (0.45, 0.49, 0.56),
        "RUNNING": (0.14, 0.46, 0.78),
    }.get(status, (0.28, 0.34, 0.44))

    generated = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    pdf = _PDFBuilder(footer_left=f"RiftShell Orbit Diagnostic Report | Run {run_id} | Generated {generated}")

    pdf.add_banner(
        "RiftShell Orbit - Execution Diagnostic Report",
        f"Run ID: {run_id}  |  Duration: {run.get('duration_text') or '0ms'}  |  Generated: {generated}",
        status,
        status_rgb,
    )

    # 1. Executive Summary & Metadata
    pdf.add_section_heading("1. Run Overview & Environment Metadata")
    provider_model = (
        f"{run.get('active_provider') or 'none'} / {run.get('active_model') or 'n/a'}"
        if run.get("active_provider") or run.get("active_model")
        else "None (local / offline path)"
    )
    file_edit = run.get("file_edit_report") or {}
    file_edit_status = str(file_edit.get("status_label") or ("YES" if run.get("files_applied") else "NO (No file was edited)"))
    file_edit_reason = str(file_edit.get("reason") or "-")

    pdf.add_kv_grid([
        ("User Prompt", str(run.get("prompt") or "")),
        ("Run Source", str(run.get("source") or "orbit")),
        ("Status", f"{status}  (Final Action: {run.get('final_action') or 'n/a'})"),
        ("File Edited?", file_edit_status),
        ("Edit Diagnosis", file_edit_reason),
        ("Started / Ended", f"{run.get('started_at') or '-'}  ->  {run.get('ended_at') or '(in progress)'}"),
        ("Total Duration", f"{run.get('duration_text') or '0ms'} ({run.get('duration_ms', 0)} ms)"),
        ("Active Provider/Model", provider_model),
        ("Provider Order", " -> ".join(run.get("provider_order") or []) or "-"),
        ("Configured Providers", ", ".join(run.get("configured_providers") or []) or "-"),
        ("Orbit Mode", str(run.get("orbit_mode") or "-")),
        ("Workspace Root", str(run.get("workspace_root") or "-")),
        ("Working Directory", str(run.get("cwd") or "-")),
        (
            "Execution Totals",
            f"{run.get('step_count', 0)} timeline events | "
            f"{run.get('llm_call_count', 0)} LLM call(s) | "
            f"{run.get('total_tool_calls', 0)} tool call(s) "
            f"({run.get('total_tool_failures', 0)} failed)",
        ),
        (
            "Edit Attempts",
            f"{file_edit.get('edit_attempts', 0)} total "
            f"({file_edit.get('edit_succeeded', 0)} ok, {file_edit.get('edit_failed', 0)} failed) | "
            f"Staged: {', '.join(file_edit.get('files_staged') or []) or 'none'} | "
            f"Applied: {', '.join(file_edit.get('files_applied') or []) or 'none'}",
        ),
    ])

    # 1B. Failure & Root-Cause Diagnosis (whenever a run failed, stopped, or recorded errors)
    fail_diag = run.get("failure_diagnosis") or {}
    if fail_diag and (fail_diag.get("failed") or fail_diag.get("severity") in {"error", "warn"}):
        pdf.add_section_heading("Failure & Root-Cause Diagnosis")
        diag_rows = [
            ("Headline", str(fail_diag.get("headline") or "-")),
            ("Category", str(fail_diag.get("category") or "-")),
            ("Why It Failed", str(fail_diag.get("why") or "-")),
            ("Where It Went Wrong", str(fail_diag.get("where") or "-")),
        ]
        if fail_diag.get("culprit_event_seq") is not None:
            diag_rows.append(("Culprit Step", f"Event #{fail_diag.get('culprit_event_seq')}"))
        if fail_diag.get("suggested_fix"):
            diag_rows.append(("Suggested Fix", str(fail_diag.get("suggested_fix"))))
        pdf.add_kv_grid(diag_rows)
        ev_bullets = fail_diag.get("evidence") or []
        if ev_bullets:
            pdf.add_paragraph("Diagnostic Evidence:", font="F2", size=8.6, rgb=(0.24, 0.29, 0.36))
            for item in ev_bullets[:10]:
                pdf.add_paragraph(f"- {item}", indent=8.0, size=8.1, rgb=(0.22, 0.25, 0.32))
            pdf.add_spacer(4)

    # 2. Routing & AI Decision Summary
    routing = run.get("routing") or {}
    if routing:
        pdf.add_section_heading("2. Routing & Intent Classification")
        cand_list = routing.get("candidates") or []
        cand_summary = ", ".join(
            f"{c.get('intent', '?')}->{c.get('command', '?')} ({c.get('source', '?')})"
            for c in cand_list[:5]
            if isinstance(c, dict)
        ) or "None"
        pdf.add_kv_grid([
            ("Selected Path", str(routing.get("selected_path") or "-")),
            ("Decision Reason", str(routing.get("reason") or "-")),
            ("Query Intent", f"{routing.get('query_kind') or 'n/a'} (score={routing.get('score')}, margin={routing.get('margin')})"),
            ("Workspace Edit Flag", str(bool(routing.get("workspace_action", False)))),
            ("Explicit Command Flag", str(bool(routing.get("explicit_command", False)))),
            ("Extracted Candidates", cand_summary),
        ])

    # 3. Tool Usage Summary Table
    tool_stats = run.get("tool_stats") or {}
    pdf.add_section_heading("3. Tool Usage & Performance Summary")
    if tool_stats:
        rows: list[list[str]] = []
        for tname, st in tool_stats.items():
            rows.append([
                str(tname),
                str(st.get("calls", 0)),
                str(st.get("succeeded", 0)),
                str(st.get("failed", 0)),
                str(st.get("skipped", 0)),
                str(st.get("total_text") or "0ms"),
                str(st.get("avg_text") or "0ms"),
            ])
        pdf.add_table(
            ["Tool Name", "Calls", "OK", "Fail", "Skip", "Total Time", "Avg Time"],
            rows,
            [175.0, 48.0, 44.0, 44.0, 44.0, 78.0, 78.0],
        )
    else:
        pdf.add_paragraph("No tools were invoked during this run.", rgb=(0.42, 0.46, 0.52))
        pdf.add_spacer(4)

    # 4. Provider & LLM Call Breakdown
    provider_calls = run.get("provider_calls") or []
    pdf.add_section_heading("4. Provider & Model Calls")
    if provider_calls:
        p_rows: list[list[str]] = []
        for pc in provider_calls:
            tools_req = ", ".join(pc.get("tool_calls_returned") or []) or "-"
            p_rows.append([
                f"#{pc.get('index', '?')}",
                f"{pc.get('provider', '')}\n{pc.get('model', '')}",
                "chat" if pc.get("conversation") else f"tools({pc.get('tools_count', 0)})",
                f"~{pc.get('estimated_prompt_tokens', 0)} tok\n({pc.get('prompt_chars', 0)} ch)",
                str(pc.get("duration_text") or "0ms"),
                f"{pc.get('outcome', '')}\n{pc.get('finish_reason', '')}".strip(),
                tools_req if not pc.get("error") else f"ERR: {str(pc.get('error'))[:90]}",
            ])
        pdf.add_table(
            ["#", "Provider / Model", "Mode", "Prompt", "Time", "Outcome", "Tools / Error"],
            p_rows,
            [26.0, 114.0, 54.0, 68.0, 52.0, 68.0, 129.0],
        )
    else:
        pdf.add_paragraph("No external LLM provider calls were made during this run.", rgb=(0.42, 0.46, 0.52))
        pdf.add_spacer(4)

    # 5. Plan Checklist, Workspace Files & Recorded Errors
    plan_items = run.get("plan_items") or []
    files_inspected = run.get("files_inspected") or []
    files_modified = run.get("files_modified") or []
    errors = run.get("errors") or []
    if plan_items or files_inspected or files_modified or errors:
        pdf.add_section_heading("5. Plan Checklist, Files & Errors")
        if plan_items:
            pdf.add_paragraph("Execution Plan Checklist:", font="F2", size=9.0)
            for idx, item in enumerate(plan_items, start=1):
                if isinstance(item, dict):
                    st = str(item.get("status") or "pending").upper()
                    label = str(item.get("title") or item.get("step") or item.get("description") or item)
                else:
                    st = "STEP"
                    label = str(item)
                pdf.add_paragraph(f"  {idx}. [{st}] {label}", indent=6.0, size=8.4)
            pdf.add_spacer(4)
        if files_inspected:
            pdf.add_paragraph("Files Inspected: " + ", ".join(files_inspected), size=8.4)
        if files_modified:
            pdf.add_paragraph("Files Staged / Modified: " + ", ".join(files_modified), size=8.4)
        if errors:
            pdf.add_spacer(3)
            pdf.add_paragraph(f"Recorded Errors ({len(errors)}):", font="F2", size=8.8, rgb=(0.74, 0.16, 0.18))
            for err in errors:
                pdf.add_paragraph(f"- {err}", indent=6.0, size=8.2, rgb=(0.68, 0.15, 0.17))
        pdf.add_spacer(4)

    # 6. Full Chronological Step-by-Step Diagnostic Trace
    events = run.get("events") or []
    pdf.add_section_heading(f"6. Chronological Step-by-Step Trace ({len(events)} events)")
    for ev in events:
        seq = ev.get("seq", "?")
        ts = ev.get("timestamp", "")
        offset_ms = ev.get("offset_ms", 0)
        dur_txt = ev.get("duration_text") or ""
        cat = str(ev.get("category") or "info").upper()
        st = str(ev.get("status") or "info").upper()
        title = str(ev.get("title") or "")
        badge = str(ev.get("badge") or "")
        tool_idx = ev.get("tool_call_index")
        tool_name = ev.get("tool_name") or ""

        head_bits = [f"#{seq}", f"+{int(round(float(offset_ms or 0)))}ms", f"[{cat}/{st}]"]
        if tool_name and tool_idx:
            head_bits.append(f"({tool_name} #{tool_idx})")
        if dur_txt:
            head_bits.append(f"- {dur_txt}")
        header_line = " ".join(head_bits) + f"  {title}"

        head_rgb = (
            (0.74, 0.16, 0.18) if st == "ERROR"
            else (0.68, 0.42, 0.06) if st == "WARN"
            else (0.07, 0.48, 0.36) if st == "OK"
            else (0.14, 0.24, 0.38)
        )
        pdf.add_paragraph(header_line, font="F2", size=8.7, rgb=head_rgb)
        meta_line = f"Timestamp: {ts}"
        if badge:
            meta_line += f"  |  Target / Info: {badge}"
        pdf.add_paragraph(meta_line, font="F1", size=7.9, indent=10.0, rgb=(0.38, 0.42, 0.48))

        details = ev.get("details") or {}
        if isinstance(details, dict):
            # Show structured arguments, reasoning/thought, output, and error cleanly
            if details.get("decision_summary"):
                pdf.add_paragraph("LLM Decision Interpretation:", font="F2", size=7.8, indent=10.0, rgb=(0.12, 0.36, 0.62))
                pdf.add_paragraph(str(details["decision_summary"]), font="F1", size=8.0, indent=14.0, rgb=(0.15, 0.19, 0.26))

            if details.get("thinking_text"):
                pdf.add_paragraph("LLM Internal Thinking (<think> / Reasoning):", font="F2", size=7.8, indent=10.0, rgb=(0.42, 0.20, 0.62))
                pdf.add_code_block(str(details["thinking_text"]), indent=14.0, max_lines=22)

            if details.get("arguments"):
                try:
                    arg_dump = json.dumps(details["arguments"], ensure_ascii=False, indent=2)
                except Exception:
                    arg_dump = str(details["arguments"])
                pdf.add_paragraph("Arguments:", font="F2", size=7.8, indent=10.0, rgb=(0.25, 0.30, 0.38))
                pdf.add_code_block(arg_dump, indent=14.0, max_lines=16)

            if details.get("assistant_text"):
                pdf.add_paragraph("Model Raw Output / Decision Payload:", font="F2", size=7.8, indent=10.0, rgb=(0.25, 0.30, 0.38))
                pdf.add_code_block(str(details["assistant_text"]), indent=14.0, max_lines=14)

            if details.get("output"):
                pdf.add_paragraph("Tool / Step Output:", font="F2", size=7.8, indent=10.0, rgb=(0.25, 0.30, 0.38))
                pdf.add_code_block(str(details["output"]), indent=14.0, max_lines=20)

            if details.get("error"):
                pdf.add_paragraph("Error Detail:", font="F2", size=7.8, indent=10.0, rgb=(0.74, 0.16, 0.18))
                pdf.add_code_block(str(details["error"]), indent=14.0, max_lines=14)

            if details.get("provider_diagnostics"):
                try:
                    diag_dump = json.dumps(details["provider_diagnostics"], ensure_ascii=False)
                except Exception:
                    diag_dump = str(details["provider_diagnostics"])
                pdf.add_paragraph(f"Provider Diagnostics: {diag_dump[:480]}", font="F1", size=7.7, indent=10.0, rgb=(0.30, 0.36, 0.44))

            extra_keys = {
                k: v
                for k, v in details.items()
                if k not in {
                    "arguments", "assistant_text", "output", "error", "prompt",
                    "thinking_text", "decision_summary", "provider_diagnostics", "prompt_preview",
                    "tool_call_id", "tool_name", "call_number", "round",
                    "result_status", "duration_ms", "provider", "model",
                }
                and v not in ("", None, [], {})
            }
            if extra_keys:
                try:
                    extra_dump = json.dumps(extra_keys, ensure_ascii=False)
                except Exception:
                    extra_dump = str(extra_keys)
                pdf.add_paragraph(f"Metadata: {extra_dump[:600]}", font="F1", size=7.7, indent=10.0, rgb=(0.35, 0.40, 0.47))

        pdf.add_spacer(4)

    # 7. Final Output / Response
    pdf.add_section_heading("7. Final Action & Output")
    if run.get("final_command"):
        pdf.add_paragraph(f"Final Command: {run['final_command']}", font="F2", size=8.6)
    final_msg = str(run.get("final_message") or "(No final text response recorded)")
    pdf.add_code_block(final_msg, indent=4.0, max_lines=45)

    return pdf.build_bytes()
