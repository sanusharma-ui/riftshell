"""Tests for the Calm Copilot-style Agentic UI, automatic Files/Changes explorer, and live execution timeline."""
from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import Mock, patch

from PySide6.QtWidgets import QApplication


def test_workspace_explorer_auto_tracks_project_folders_lazy_expand_and_changes(tmp_path: Path) -> None:
    from ui.workspace_explorer import WorkspaceExplorer

    _ = QApplication.instance() or QApplication(["calm-ui-test", "-platform", "offscreen"])

    proj_a = tmp_path / "coffee_shop"
    (proj_a / "src").mkdir(parents=True)
    (proj_a / "__pycache__").mkdir(parents=True)
    (proj_a / ".riftshell").mkdir(parents=True)
    (proj_a / "index.html").write_text("<html></html>\n", encoding="utf-8")
    (proj_a / "src" / "styles.css").write_text("body { margin: 0; }\n", encoding="utf-8")
    (proj_a / ".riftshell" / "recent_context.json").write_text(
        json.dumps({"files_changed": ["src/styles.css"]}),
        encoding="utf-8",
    )

    explorer = WorkspaceExplorer()
    explorer.set_root(proj_a)
    assert "coffee_shop" in explorer.project_header.text()

    top_names = [explorer.tree.topLevelItem(i).text(0) for i in range(explorer.tree.topLevelItemCount())]
    assert "src" in top_names
    assert "index.html" in top_names
    # Directories are sorted before files
    assert top_names.index("src") < top_names.index("index.html")

    # Lazy expansion loads src/styles.css on demand
    src_item = next(
        explorer.tree.topLevelItem(i)
        for i in range(explorer.tree.topLevelItemCount())
        if explorer.tree.topLevelItem(i).text(0) == "src"
    )
    explorer._on_item_expanded(src_item)
    child_names = [src_item.child(i).text(0) for i in range(src_item.childCount())]
    assert "styles.css" in child_names

    # Changes tab surfaces recent AI / git changes
    explorer.select_tab("changes")
    assert explorer.changes_list.count() == 1
    assert "src/styles.css" in explorer.changes_list.item(0).text()

    # Switching directory automatically re-binds explorer to the new connected project!
    proj_b = tmp_path / "next_api"
    proj_b.mkdir()
    (proj_b / "server.py").write_text("print('ok')\n", encoding="utf-8")
    explorer.set_root(proj_b)
    assert "next_api" in explorer.project_header.text()
    top_b = [explorer.tree.topLevelItem(i).text(0) for i in range(explorer.tree.topLevelItemCount())]
    assert "server.py" in top_b
    explorer.deleteLater()


def test_main_window_calm_hero_context_strip_explorer_sync_and_live_progress(tmp_path: Path) -> None:
    from ui.main_window import MainWindow

    app = QApplication.instance() or QApplication(["calm-mw-test", "-platform", "offscreen"])
    with patch("ui.main_window.native_dependency_error", return_value="no native"), patch(
        "ui.main_window.UpdateController"
    ) as fake_updater:
        fake_updater.return_value.check = Mock()
        window = MainWindow()
    try:
        session = window.current_session()
        assert session is not None
        # Universal clean greeting without leaking git/OS handles like Sanu00
        assert session.hero_title.text() == "What are we building today?"
        assert not window.file_explorer.isHidden()

        # Bulky left & right vertical icon rails are completely hidden when collapsed; Hamburger menu replaces them
        assert window.left_panel_stack.isHidden()
        assert window.right_panel_stack.isHidden()
        assert window.title_bar.menu_btn is not None
        # Floating composer embeds context chips inside the container (no separate tab strip)
        assert not hasattr(session, "context_strip")
        assert session.attach_btn is not None
        assert "Agent" in session.agent_mode_chip.text()
        assert session.model_chip is not None
        assert session.run_button.text() == ""
        assert session.dock_container.maximumWidth() == 820

        # Switching active project updates terminal cwd, explorer header, and persists to recent_projects()
        new_proj = tmp_path / "my_webapp"
        new_proj.mkdir()
        (new_proj / "app.js").write_text("console.log(1);\n", encoding="utf-8")
        assert window.switch_active_project(new_proj) is True
        app.processEvents()

        assert session.shell.ctx.cwd == new_proj.resolve(strict=False)
        assert "my_webapp" in session.ctx_project_pill.text()
        assert "my_webapp" in window.file_explorer.project_header.text()
        assert "my_webapp" in window.title_bar.center_pill.text()
        assert any("my_webapp" in p for p in window.recent_projects())

        # Double-clicking a file in Explorer inserts `@orbit app.js ` into the composer
        window._on_explorer_file_activated("app.js", str(new_proj / "app.js"))
        assert session.input.text() == "@orbit app.js "

        # Live execution timeline shows clear human stages & step progress bar
        drawer = session.orbit_drawer
        drawer.reset_run("Implementing roadmap")
        drawer.add_event("step", "Step 1/2: Update app.js")
        assert 20 <= drawer.progress_bar.value() <= 92
        assert "[Step]" in drawer.activity_view.toPlainText()
        drawer.finish_run("DONE", "Completed")
        assert drawer.progress_bar.value() == 100
    finally:
        window.orbit.stop_task()
        window.close()
        window.deleteLater()
        app.processEvents()
