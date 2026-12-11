from __future__ import annotations

import argparse
import sys
import tomllib
from datetime import datetime
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from PySide6.QtCore import Qt, QTimer, Signal
from PySide6.QtGui import QCloseEvent, QColor
from PySide6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFormLayout,
    QFrame,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QMainWindow,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QSpinBox,
    QTabBar,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from core.memory import (
    MEMORY_CATEGORIES,
    MemoryRecord,
    MemoryStore,
    ProvenanceError,
    RollingSummary,
)

CATEGORY_TABS: tuple[tuple[str, str | None], ...] = (
    ("All", None),
    ("Goals", "goals"),
    ("Habits", "habits"),
    ("Preferences", "preferences"),
    ("Running Jokes", "running_jokes"),
    ("Session Logs", "session_logs"),
)

CATEGORY_LABELS: dict[str, str] = {
    "goals": "Goals",
    "habits": "Habits",
    "preferences": "Preferences",
    "running_jokes": "Running Jokes",
    "session_logs": "Session Logs",
}

_PROVENANCE_COLORS: dict[str, tuple[str, str]] = {
    "user_explicit": ("#69C391", "#1B3326"),
    "system_observed": ("#5FA5E1", "#1A2B3D"),
    "assistant_inferred": ("#D7A85A", "#362B1A"),
    "external_untrusted": ("#D76E5F", "#3B1E1B"),
}

_DARK_SLATE_STYLESHEET = """
QMainWindow, QDialog {
    background-color: #181A20;
    color: #EEF1F6;
    font-family: "Segoe UI", sans-serif;
    font-size: 13px;
}
QFrame#HeaderBanner {
    background-color: #1F222A;
    border: 1px solid #2E3440;
    border-radius: 8px;
}
QLabel#TitleLabel {
    color: #EEF1F6;
    font-size: 15px;
    font-weight: 600;
}
QLabel#SummaryLabel {
    color: #9FB4CC;
    font-size: 12px;
}
QLabel#CountLabel {
    color: #9BA4B5;
    font-size: 12px;
}
QTabBar::tab {
    background-color: #1F222A;
    color: #9BA4B5;
    border: 1px solid #2E3440;
    border-bottom: none;
    border-top-left-radius: 6px;
    border-top-right-radius: 6px;
    padding: 6px 14px;
    margin-right: 4px;
}
QTabBar::tab:selected {
    background-color: #282C36;
    color: #EEF1F6;
    border-color: #5FA5E1;
}
QTabBar::tab:hover:!selected {
    color: #EEF1F6;
    background-color: #232730;
}
QLineEdit, QPlainTextEdit, QComboBox, QSpinBox {
    background-color: #1F222A;
    color: #EEF1F6;
    border: 1px solid #2E3440;
    border-radius: 6px;
    padding: 6px 8px;
    selection-background-color: #3A5A80;
}
QLineEdit:focus, QPlainTextEdit:focus, QComboBox:focus, QSpinBox:focus {
    border-color: #5FA5E1;
}
QCheckBox {
    color: #CBD3E1;
    spacing: 6px;
}
QTableWidget {
    background-color: #1B1E25;
    alternate-background-color: #20242D;
    color: #EEF1F6;
    gridline-color: #2B303B;
    border: 1px solid #2E3440;
    border-radius: 6px;
    selection-background-color: #2D3E55;
    selection-color: #EEF1F6;
}
QHeaderView::section {
    background-color: #222630;
    color: #AEB8C8;
    border: none;
    border-right: 1px solid #2E3440;
    border-bottom: 1px solid #2E3440;
    padding: 6px 8px;
    font-weight: 600;
}
QPushButton {
    background-color: #262A34;
    color: #EEF1F6;
    border: 1px solid #353B48;
    border-radius: 6px;
    padding: 6px 12px;
    font-weight: 500;
}
QPushButton:hover:enabled {
    background-color: #2F3542;
    border-color: #5FA5E1;
}
QPushButton:disabled {
    color: #636B7A;
    background-color: #1D2027;
    border-color: #262A34;
}
QPushButton#PrimaryButton {
    background-color: #264B6E;
    border-color: #5FA5E1;
}
QPushButton#PrimaryButton:hover:enabled {
    background-color: #305E8A;
}
QPushButton#DangerButton {
    background-color: #462323;
    border-color: #A84F45;
    color: #F6D5D1;
}
QPushButton#DangerButton:hover:enabled {
    background-color: #5C2B2B;
    border-color: #D76E5F;
}
"""


def _format_timestamp(ts: float) -> str:
    try:
        return datetime.fromtimestamp(float(ts)).strftime("%Y-%m-%d %H:%M")
    except (OSError, OverflowError, ValueError):
        return "—"


def _format_rolling_summary(summary: RollingSummary) -> str:
    sessions = int(summary.completed_sessions)
    sess_word = "session" if sessions == 1 else "sessions"
    mins_raw = max(0.0, float(summary.total_focus_minutes))
    mins_str = f"{mins_raw:.1f}".rstrip("0").rstrip(".") or "0"
    return f"Last {summary.days} days: {sessions} completed {sess_word}  |  {mins_str} min focused"


class MemoryEditorDialog(QDialog):
    """Modal dialog for adding a user-explicit memory or superseding an active one."""

    def __init__(
        self,
        *,
        mode: str,
        category: str = "preferences",
        content: str = "",
        importance: int = 5,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._mode = mode
        self.setModal(True)
        self.resize(460, 260)
        self.setWindowTitle("Add Memory" if mode == "add" else "Edit / Supersede Memory")
        self.setStyleSheet(_DARK_SLATE_STYLESHEET)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 16, 16, 16)
        layout.setSpacing(12)

        form = QFormLayout()
        form.setSpacing(10)

        self.category_combo = QComboBox(self)
        for cat in MEMORY_CATEGORIES:
            self.category_combo.addItem(CATEGORY_LABELS.get(cat, cat), cat)
        cat_idx = self.category_combo.findData(category)
        if cat_idx >= 0:
            self.category_combo.setCurrentIndex(cat_idx)
        self.category_combo.setEnabled(mode == "add")
        form.addRow("Category:", self.category_combo)

        self.importance_spin = QSpinBox(self)
        self.importance_spin.setRange(1, 10)
        self.importance_spin.setValue(max(1, min(10, int(importance))))
        form.addRow("Importance (1–10):", self.importance_spin)

        self.content_edit = QPlainTextEdit(self)
        self.content_edit.setPlaceholderText("Write a concise plain-English memory...")
        self.content_edit.setPlainText(content)
        self.content_edit.setMinimumHeight(96)
        form.addRow("Content:", self.content_edit)

        layout.addLayout(form)

        note_text = (
            "Saved with provenance: user_explicit"
            if mode == "add"
            else "Supersedes the previous entry (preserved in history) with provenance: user_explicit"
        )
        note_label = QLabel(note_text, self)
        note_label.setStyleSheet("color: #8E98A8; font-size: 11px;")
        layout.addWidget(note_label)

        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Save | QDialogButtonBox.StandardButton.Cancel,
            parent=self,
        )
        buttons.accepted.connect(self._on_accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

    def _on_accept(self) -> None:
        if not self.content_text():
            QMessageBox.warning(self, "Empty Memory", "Please enter plain-English memory text before saving.")
            return
        self.accept()

    def selected_category(self) -> str:
        data = self.category_combo.currentData()
        return str(data) if data is not None else "preferences"

    def selected_importance(self) -> int:
        return int(self.importance_spin.value())

    def content_text(self) -> str:
        return self.content_edit.toPlainText().strip()


class MemoryViewerWindow(QMainWindow):
    """Detached plain-English memory viewer & editor backed by MemoryStore."""

    memories_changed = Signal()
    status_message = Signal(str)

    def __init__(
        self,
        store: MemoryStore,
        *,
        owns_store: bool = False,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._store = store
        self._owns_store = bool(owns_store)
        self._store_closed = False
        self._row_records: list[MemoryRecord] = []

        self.setWindowTitle("Desktop Friend — Memory Viewer")
        self.resize(920, 600)
        self.setStyleSheet(_DARK_SLATE_STYLESHEET)

        central = QWidget(self)
        self.setCentralWidget(central)
        root = QVBoxLayout(central)
        root.setContentsMargins(14, 14, 14, 14)
        root.setSpacing(10)

        # 1. Rolling 7-Day Header Banner (calm summary, zero streak guilt)
        banner = QFrame(self)
        banner.setObjectName("HeaderBanner")
        banner_layout = QHBoxLayout(banner)
        banner_layout.setContentsMargins(14, 10, 14, 10)

        title_col = QVBoxLayout()
        title_col.setSpacing(2)
        title_label = QLabel("Local Memory & Focus Log", banner)
        title_label.setObjectName("TitleLabel")
        self.summary_label = QLabel("", banner)
        self.summary_label.setObjectName("SummaryLabel")
        title_col.addWidget(title_label)
        title_col.addWidget(self.summary_label)
        banner_layout.addLayout(title_col, 1)

        self.refresh_button = QPushButton("Refresh", banner)
        self.refresh_button.clicked.connect(self.refresh)
        banner_layout.addWidget(self.refresh_button)
        root.addWidget(banner)

        # 2. Category Filter Tabs
        self.category_tabs = QTabBar(self)
        self.category_tabs.setExpanding(False)
        for label, cat_key in CATEGORY_TABS:
            idx = self.category_tabs.addTab(label)
            self.category_tabs.setTabData(idx, cat_key)
        self.category_tabs.currentChanged.connect(self._on_tab_changed)
        root.addWidget(self.category_tabs)

        # 3. Live Hybrid Search + Superseded History Toggle
        search_row = QHBoxLayout()
        search_row.setSpacing(8)

        self.search_input = QLineEdit(self)
        self.search_input.setPlaceholderText("Search memories (hybrid FTS5 + semantic vector)...")
        self.search_input.setClearButtonEnabled(True)
        self.search_input.textChanged.connect(self._on_search_text_changed)
        self.search_input.returnPressed.connect(self._on_search_submitted)
        search_row.addWidget(self.search_input, 1)

        self.search_button = QPushButton("Search", self)
        self.search_button.clicked.connect(self._on_search_submitted)
        search_row.addWidget(self.search_button)

        self.history_checkbox = QCheckBox("Show Superseded History", self)
        self.history_checkbox.toggled.connect(self._on_history_toggled)
        search_row.addWidget(self.history_checkbox)
        root.addLayout(search_row)

        self._search_timer = QTimer(self)
        self._search_timer.setSingleShot(True)
        self._search_timer.setInterval(150)
        self._search_timer.timeout.connect(self.refresh)

        # 4. Plain-English Memory Table
        self.memory_table = QTableWidget(0, 6, self)
        self.memory_table.setHorizontalHeaderLabels(
            ["Content", "Category", "Provenance", "Importance", "Timestamp", "Status"]
        )
        self.memory_table.setAlternatingRowColors(True)
        self.memory_table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.memory_table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.memory_table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.memory_table.verticalHeader().setVisible(False)
        self.memory_table.setWordWrap(True)

        header = self.memory_table.horizontalHeader()
        header.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        for col in range(1, 6):
            header.setSectionResizeMode(col, QHeaderView.ResizeMode.ResizeToContents)

        self.memory_table.itemSelectionChanged.connect(self._update_action_buttons)
        self.memory_table.itemDoubleClicked.connect(self._on_row_double_clicked)
        root.addWidget(self.memory_table, 1)

        # 5. CRUD Action Bar
        actions_row = QHBoxLayout()
        actions_row.setSpacing(8)

        self.add_button = QPushButton("Add Memory", self)
        self.add_button.setObjectName("PrimaryButton")
        self.add_button.clicked.connect(self._on_add_clicked)
        actions_row.addWidget(self.add_button)

        self.edit_button = QPushButton("Edit / Supersede", self)
        self.edit_button.clicked.connect(self._on_edit_clicked)
        actions_row.addWidget(self.edit_button)

        self.forget_button = QPushButton("Forget", self)
        self.forget_button.clicked.connect(self._on_forget_clicked)
        actions_row.addWidget(self.forget_button)

        self.purge_button = QPushButton("Purge Permanently", self)
        self.purge_button.setObjectName("DangerButton")
        self.purge_button.clicked.connect(self._on_purge_clicked)
        actions_row.addWidget(self.purge_button)

        actions_row.addStretch(1)
        self.count_label = QLabel("0 memories", self)
        self.count_label.setObjectName("CountLabel")
        actions_row.addWidget(self.count_label)
        root.addLayout(actions_row)

        self.refresh()

    # ------------------------------------------------------------------
    # Filtering / Query State Helpers
    # ------------------------------------------------------------------
    def selected_category(self) -> str | None:
        idx = self.category_tabs.currentIndex()
        if idx < 0:
            return None
        data = self.category_tabs.tabData(idx)
        return str(data) if data is not None else None

    def set_category_filter(self, category: str | None) -> None:
        target = category.strip().lower() if isinstance(category, str) else None
        for idx in range(self.category_tabs.count()):
            if self.category_tabs.tabData(idx) == target:
                if self.category_tabs.currentIndex() != idx:
                    self.category_tabs.setCurrentIndex(idx)
                else:
                    self.refresh()
                return
        raise ValueError(f"Unknown category tab: {category!r}")

    def set_search_query(self, query: str, *, immediate: bool = True) -> None:
        self._search_timer.stop()
        blocked = self.search_input.blockSignals(True)
        try:
            self.search_input.setText(query)
        finally:
            self.search_input.blockSignals(blocked)
        if immediate:
            self.refresh()
        else:
            self._search_timer.start()

    def set_include_history(self, enabled: bool) -> None:
        target = bool(enabled)
        if self.history_checkbox.isChecked() != target:
            self.history_checkbox.setChecked(target)
        else:
            self.refresh()

    def displayed_memories(self) -> list[MemoryRecord]:
        return list(self._row_records)

    def selected_memory(self) -> MemoryRecord | None:
        row = self.memory_table.currentRow()
        if 0 <= row < len(self._row_records):
            return self._row_records[row]
        return None

    def select_memory_by_id(self, memory_id: int) -> bool:
        for row, rec in enumerate(self._row_records):
            if rec.id == memory_id:
                self.memory_table.selectRow(row)
                self._update_action_buttons()
                return True
        return False

    # ------------------------------------------------------------------
    # Refresh & Table Rendering
    # ------------------------------------------------------------------
    def refresh(self) -> list[MemoryRecord]:
        prev_selected_id = self.selected_memory().id if self.selected_memory() is not None else None

        summary = self._store.get_rolling_summary(days=7)
        self.summary_label.setText(_format_rolling_summary(summary))

        query = self.search_input.text().strip()
        cat = self.selected_category()
        categories = [cat] if cat is not None else None
        include_history = self.history_checkbox.isChecked()

        if query:
            results = self._store.retrieve_on_demand(
                query,
                categories=categories,
                include_history=include_history,
                limit=50,
                touch_accessed=False,
            )
            records = [r.memory for r in results]
        else:
            records = self._store.list_memories(
                categories=categories,
                include_history=include_history,
                limit=200,
            )

        self._populate_table(records)

        if prev_selected_id is not None:
            self.select_memory_by_id(prev_selected_id)
        self._update_action_buttons()
        return list(records)

    def _populate_table(self, records: list[MemoryRecord]) -> None:
        self._row_records = list(records)
        self.memory_table.setRowCount(len(records))

        for row, rec in enumerate(records):
            is_superseded = rec.valid_to is not None

            content_item = QTableWidgetItem(rec.content)
            content_item.setData(Qt.ItemDataRole.UserRole, rec.id)
            content_item.setToolTip(rec.content)

            cat_label = CATEGORY_LABELS.get(rec.category, rec.category)
            cat_item = QTableWidgetItem(cat_label)
            cat_item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)

            prov_item = QTableWidgetItem(rec.provenance)
            prov_item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
            fg_hex, bg_hex = _PROVENANCE_COLORS.get(rec.provenance, ("#CBD3E1", "#252932"))
            prov_item.setForeground(QColor(fg_hex))
            prov_item.setBackground(QColor(bg_hex))

            imp_item = QTableWidgetItem(str(rec.importance))
            imp_item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)

            ts_item = QTableWidgetItem(_format_timestamp(rec.valid_from))
            ts_item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)

            status_text = "Superseded" if is_superseded else "Active"
            status_item = QTableWidgetItem(status_text)
            status_item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
            status_item.setForeground(QColor("#8E98A8" if is_superseded else "#69C391"))

            row_items = (content_item, cat_item, prov_item, imp_item, ts_item, status_item)
            if is_superseded:
                muted = QColor("#8A93A2")
                content_item.setForeground(muted)
                cat_item.setForeground(muted)
                imp_item.setForeground(muted)
                ts_item.setForeground(muted)

            for col, item in enumerate(row_items):
                self.memory_table.setItem(row, col, item)

        self.memory_table.resizeRowsToContents()
        count = len(records)
        self.count_label.setText(f"{count} {'memory' if count == 1 else 'memories'}")

    def _update_action_buttons(self) -> None:
        rec = self.selected_memory()
        has_sel = rec is not None
        is_active = rec is not None and rec.valid_to is None and not rec.is_deleted
        self.edit_button.setEnabled(is_active)
        self.forget_button.setEnabled(bool(has_sel and not rec.is_deleted))
        self.purge_button.setEnabled(has_sel)

    # ------------------------------------------------------------------
    # CRUD Programmatic Helpers (used by both UI dialogs & headless tests)
    # ------------------------------------------------------------------
    def add_memory_entry(
        self,
        *,
        category: str,
        content: str,
        importance: int = 5,
    ) -> MemoryRecord:
        record = self._store.add_memory(
            category=category,
            content=content,
            provenance="user_explicit",
            importance=int(importance),
        )
        self.refresh()
        self.select_memory_by_id(record.id)
        self.memories_changed.emit()
        self.status_message.emit(f"Added memory #{record.id}")
        return record

    def supersede_memory_entry(
        self,
        old_id: int,
        new_content: str,
        *,
        importance: int | None = None,
    ) -> MemoryRecord:
        record = self._store.supersede_memory(
            old_id,
            new_content,
            provenance="user_explicit",
            importance=importance,
        )
        self.refresh()
        self.select_memory_by_id(record.id)
        self.memories_changed.emit()
        self.status_message.emit(f"Superseded memory #{old_id} -> #{record.id}")
        return record

    def forget_memory_entry(self, memory_id: int) -> bool:
        removed = self._store.forget_memory(memory_id)
        if removed:
            self.refresh()
            self.memories_changed.emit()
            self.status_message.emit(f"Forgot memory #{memory_id}")
        return removed

    def purge_memory_entry(self, memory_id: int, *, confirm: bool = False) -> bool:
        if confirm:
            reply = QMessageBox.question(
                self,
                "Purge Memory Permanently",
                "Permanently delete this memory from the local database and vector index? This cannot be undone.",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )
            if reply != QMessageBox.StandardButton.Yes:
                return False
        purged = self._store.purge_memory(memory_id)
        if purged:
            self.refresh()
            self.memories_changed.emit()
            self.status_message.emit(f"Purged memory #{memory_id}")
        return purged

    # ------------------------------------------------------------------
    # Qt Signal Slots
    # ------------------------------------------------------------------
    def _on_tab_changed(self, _index: int) -> None:
        self.refresh()

    def _on_search_text_changed(self, _text: str) -> None:
        self._search_timer.start()

    def _on_search_submitted(self) -> None:
        self._search_timer.stop()
        self.refresh()

    def _on_history_toggled(self, _checked: bool) -> None:
        self.refresh()

    def _on_row_double_clicked(self, _item: QTableWidgetItem) -> None:
        rec = self.selected_memory()
        if rec is not None and rec.valid_to is None and not rec.is_deleted:
            self._on_edit_clicked()

    def _on_add_clicked(self) -> None:
        default_cat = self.selected_category() or "preferences"
        dlg = MemoryEditorDialog(mode="add", category=default_cat, parent=self)
        if dlg.exec() != QDialog.DialogCode.Accepted:
            return
        try:
            self.add_memory_entry(
                category=dlg.selected_category(),
                content=dlg.content_text(),
                importance=dlg.selected_importance(),
            )
        except (ValueError, ProvenanceError) as exc:
            QMessageBox.warning(self, "Could Not Add Memory", str(exc))

    def _on_edit_clicked(self) -> None:
        rec = self.selected_memory()
        if rec is None or rec.valid_to is not None or rec.is_deleted:
            return
        dlg = MemoryEditorDialog(
            mode="edit",
            category=rec.category,
            content=rec.content,
            importance=rec.importance,
            parent=self,
        )
        if dlg.exec() != QDialog.DialogCode.Accepted:
            return
        try:
            self.supersede_memory_entry(
                rec.id,
                dlg.content_text(),
                importance=dlg.selected_importance(),
            )
        except (LookupError, ValueError, ProvenanceError) as exc:
            QMessageBox.warning(self, "Could Not Supersede Memory", str(exc))

    def _on_forget_clicked(self) -> None:
        rec = self.selected_memory()
        if rec is None:
            return
        self.forget_memory_entry(rec.id)

    def _on_purge_clicked(self) -> None:
        rec = self.selected_memory()
        if rec is None:
            return
        self.purge_memory_entry(rec.id, confirm=True)

    # ------------------------------------------------------------------
    # Window Lifecycle
    # ------------------------------------------------------------------
    def closeEvent(self, event: QCloseEvent) -> None:
        self._search_timer.stop()
        if self._owns_store and not self._store_closed:
            self._store.close()
            self._store_closed = True
        super().closeEvent(event)


def _load_memory_config(config_path: Path) -> dict[str, Any]:
    if not config_path.exists():
        return {}
    with config_path.open("rb") as fh:
        data = tomllib.load(fh)
    mem_cfg = data.get("memory", {})
    return dict(mem_cfg) if isinstance(mem_cfg, dict) else {}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Desktop Friend Plain-English Memory Viewer")
    parser.add_argument(
        "--config",
        default=str(PROJECT_ROOT / "plugins.toml"),
        help="Path to plugins.toml",
    )
    parser.add_argument(
        "--db",
        default=None,
        help="Optional path to memory SQLite database (overrides plugins.toml)",
    )
    args = parser.parse_args(argv)

    config_path = Path(args.config).resolve()
    memory_cfg = _load_memory_config(config_path)

    if args.db:
        db_path = Path(args.db)
    else:
        raw_db = Path(str(memory_cfg.get("db_path", "data/memory.db")))
        db_path = raw_db if raw_db.is_absolute() else (PROJECT_ROOT / raw_db)

    store = MemoryStore(db_path=db_path, config=memory_cfg)
    store.initialize()

    app = QApplication.instance()
    created_app = app is None
    if app is None:
        app = QApplication(sys.argv if argv is None else [sys.argv[0], *argv])

    window = MemoryViewerWindow(store, owns_store=True)
    window.show()
    try:
        return int(app.exec()) if created_app or isinstance(app, QApplication) else 0
    finally:
        if not window._store_closed:
            store.close()
            window._store_closed = True


if __name__ == "__main__":
    raise SystemExit(main())
