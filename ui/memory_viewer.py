from __future__ import annotations

import argparse
import json
import sys
import time
import tomllib
from collections.abc import Mapping
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from PySide6.QtCore import Qt, QTimer, Signal
from PySide6.QtGui import QCloseEvent, QColor, QIcon, QPixmap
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
    QProgressBar,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QSpinBox,
    QStackedWidget,
    QTabBar,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from core.memory import (
    ACTIVITY_ACTION_TYPES,
    MEMORY_CATEGORIES,
    VALID_JOB_STATUSES,
    VALID_RSI_STATUSES,
    MemoryRecord,
    MemoryStore,
    ProvenanceError,
    RollingSummary,
    compute_familiarity_tier,
    compute_v2_familiarity_tier,
)
from ui.protocol import MEMORY_VIEWER_WINDOW_TITLE

ASSETS_DIR = Path(__file__).resolve().parent / "assets"
PROPS_DIR = ASSETS_DIR / "props"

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
    "user_explicit": ("#72C496", "#1D3428"),
    "system_observed": ("#6CAEE0", "#1A2B3A"),
    "assistant_inferred": ("#DDA95E", "#362A1B"),
    "external_untrusted": ("#D97766", "#3B1E1B"),
}

KIRI_JOURNAL_TAB_KEY = "__kiri_journal__"
ACTIVITY_LOG_TAB_KEY = "__activity_log__"
BACKGROUND_JOBS_TAB_KEY = "__background_jobs__"
RSI_RUNS_TAB_KEY = "__rsi_runs__"

_TIER_DISPLAY_NAMES: dict[str, str] = {
    "new": "New Roommate",
    "settled": "Settled In",
    "old_roommate": "Old Roommate",
}
_JOURNAL_PROPS_ORDER: tuple[tuple[str, str, str], ...] = (
    ("coffee", "Coffee", "Morning desk mug (05:00-11:00)"),
    ("notebook", "Notebook", "Active focus contract desk pad"),
    ("zzz", "Zzz", "Late-night idle drift"),
    ("headphones", "Headphones", "Settled In+ · music cadence"),
    ("rsi_wrench", "RSI Wrench", "Settled In+ · tinkering & worker jobs"),
)
_RSI_STATUS_COLORS: dict[str, tuple[str, str]] = {
    "diagnosing": ("#5FA5E1", "#1A2B3D"),
    "planning": ("#6BC6D6", "#183036"),
    "building": ("#D7A85A", "#362B1A"),
    "verifying": ("#A495EE", "#26213F"),
    "ready_to_merge": ("#69C391", "#1B3326"),
    "merged": ("#6CD4B5", "#19332D"),
    "rejected": ("#A9B4C4", "#252932"),
    "failed": ("#D76E5F", "#3B1E1B"),
    "rolled_back": ("#E08A79", "#3B1E1B"),
}
_JOB_STATUS_COLORS: dict[str, tuple[str, str]] = {
    "queued": ("#5FA5E1", "#1A2B3D"),
    "running": ("#D7A85A", "#362B1A"),
    "completed": ("#69C391", "#1B3326"),
    "failed": ("#D76E5F", "#3B1E1B"),
    "cancelled": ("#A9B4C4", "#252932"),
}
_RESTORABLE_ACTION_TYPES: frozenset[str] = frozenset({"memory_forget", "memory_clear_category"})
_ACTION_TYPE_COLORS: dict[str, tuple[str, str]] = {
    "memory_add": ("#69C391", "#1B3326"),
    "memory_forget": ("#D76E5F", "#3B1E1B"),
    "memory_clear_category": ("#E08A79", "#3B1E1B"),
    "memory_supersede": ("#D7A85A", "#362B1A"),
    "memory_restore": ("#6CD4B5", "#19332D"),
    "contract_set": ("#5FA5E1", "#1A2B3D"),
    "contract_complete": ("#69C391", "#1B3326"),
    "contract_cancel": ("#C78D75", "#35241E"),
    "contract_auto_set": ("#6BC6D6", "#183036"),
    "contract_auto_dismissed": ("#A9B4C4", "#252932"),
    "tutor_help": ("#83B8F2", "#1A2B3D"),
    "vision_help": ("#A495EE", "#26213F"),
    "quiz_asked": ("#6BC6D6", "#183036"),
    "snark_lock": ("#D7A85A", "#362B1A"),
    "privacy_mode": ("#A9B4C4", "#252932"),
    "autonomous_quip": ("#C39BD3", "#2D2136"),
    "work_state_calibrated": ("#6CD4B5", "#19332D"),
    "tool_call": ("#6BC6D6", "#183036"),
    "tool_denied": ("#E08A79", "#3B1E1B"),
    "background_job_completed": ("#69C391", "#1B3326"),
    "rsi_proposed": ("#5FA5E1", "#1A2B3D"),
    "rsi_ready_to_merge": ("#69C391", "#1B3326"),
    "rsi_build_failed": ("#D76E5F", "#3B1E1B"),
    "rsi_merged": ("#6CD4B5", "#19332D"),
    "rsi_rejected": ("#A9B4C4", "#252932"),
    "rsi_rollback": ("#E08A79", "#3B1E1B"),
}

_WARM_JOURNAL_STYLESHEET = """
QMainWindow, QDialog {
    background-color: #1A1816;
    color: #F2ECE4;
    font-family: "Segoe UI", sans-serif;
    font-size: 13px;
}
QFrame#HeaderBanner {
    background-color: #23201D;
    border: 1px solid #35302B;
    border-radius: 8px;
}
QFrame#JournalFamiliarityCard, QFrame#JournalPane {
    background-color: #23201D;
    border: 1px solid #35302B;
    border-radius: 8px;
}
QFrame#DiaryEntryCard, QFrame#OpenLoopCard {
    background-color: #1E1B18;
    border: 1px solid #35302B;
    border-radius: 8px;
}
QFrame#PropChip {
    background-color: #1E1B18;
    border: 1px solid #35302B;
    border-radius: 6px;
}
QFrame#PropChip[unlocked="true"] {
    background-color: #27231E;
    border: 1px solid #7C6345;
}
QScrollArea#JournalScroll {
    background-color: transparent;
    border: none;
}
QWidget#JournalScrollContainer {
    background-color: transparent;
}
QProgressBar#FamiliarityProgress {
    background-color: #1A1816;
    border: 1px solid #35302B;
    border-radius: 4px;
    height: 8px;
    text-align: center;
    color: transparent;
}
QProgressBar#FamiliarityProgress::chunk {
    background-color: #DDA95E;
    border-radius: 3px;
}
QLabel#TitleLabel {
    color: #F2ECE4;
    font-size: 15px;
    font-weight: 600;
}
QLabel#SummaryLabel {
    color: #C2B7AA;
    font-size: 12px;
}
QLabel#CountLabel {
    color: #A89E92;
    font-size: 12px;
}
QTabBar::tab {
    background-color: #23201D;
    color: #A89E92;
    border: 1px solid #35302B;
    border-bottom: none;
    border-top-left-radius: 6px;
    border-top-right-radius: 6px;
    padding: 6px 14px;
    margin-right: 4px;
}
QTabBar::tab:selected {
    background-color: #2E2924;
    color: #F2ECE4;
    border-color: #DDA95E;
}
QTabBar::tab:hover:!selected {
    color: #F2ECE4;
    background-color: #282420;
}
QLineEdit, QPlainTextEdit, QComboBox, QSpinBox {
    background-color: #23201D;
    color: #F2ECE4;
    border: 1px solid #35302B;
    border-radius: 6px;
    padding: 6px 8px;
    selection-background-color: #4E453C;
}
QLineEdit:focus, QPlainTextEdit:focus, QComboBox:focus, QSpinBox:focus {
    border-color: #DDA95E;
}
QCheckBox {
    color: #DFD5C8;
    spacing: 6px;
}
QTableWidget {
    background-color: #1E1B18;
    alternate-background-color: #23201D;
    color: #F2ECE4;
    gridline-color: #302B26;
    border: 1px solid #35302B;
    border-radius: 6px;
    selection-background-color: #3E342A;
    selection-color: #F2ECE4;
}
QHeaderView::section {
    background-color: #282420;
    color: #C2B7AA;
    border: none;
    border-right: 1px solid #35302B;
    border-bottom: 1px solid #35302B;
    padding: 6px 8px;
    font-weight: 600;
}
QPushButton {
    background-color: #2B2723;
    color: #F2ECE4;
    border: 1px solid #3D3731;
    border-radius: 6px;
    padding: 6px 12px;
    font-weight: 500;
}
QPushButton:hover:enabled {
    background-color: #35302B;
    border-color: #DDA95E;
}
QPushButton:disabled {
    color: #6B635A;
    background-color: #1E1B18;
    border-color: #2A2622;
}
QPushButton#PrimaryButton {
    background-color: #2E4B40;
    border-color: #88B89E;
    color: #F2ECE4;
}
QPushButton#PrimaryButton:hover:enabled {
    background-color: #395D4F;
}
QPushButton#DangerButton {
    background-color: #462522;
    border-color: #A85349;
    color: #F6D5D1;
}
QPushButton#DangerButton:hover:enabled {
    background-color: #5C2E2B;
    border-color: #D97766;
}
QScrollBar:vertical {
    background: #1A1816;
    width: 9px;
    margin: 2px;
}
QScrollBar::handle:vertical {
    background: #35302B;
    border-radius: 4px;
    min-height: 24px;
}
QScrollBar::handle:vertical:hover {
    background: #4A433C;
}
QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {
    height: 0px;
}
"""
_DARK_SLATE_STYLESHEET = _WARM_JOURNAL_STYLESHEET


def _format_timestamp(ts: float) -> str:
    try:
        return datetime.fromtimestamp(float(ts)).strftime("%Y-%m-%d %H:%M")
    except (OSError, OverflowError, ValueError):
        return "—"


def _format_iso_timestamp(iso_str: str) -> str:
    raw = str(iso_str or "").strip()
    if not raw:
        return "—"
    try:
        norm = raw[:-1] + "+00:00" if raw.endswith("Z") else raw
        dt = datetime.fromisoformat(norm)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone().strftime("%Y-%m-%d %H:%M")
    except (OSError, OverflowError, ValueError):
        return "—"


def _format_rolling_summary(summary: RollingSummary) -> str:
    sessions = int(summary.completed_sessions)
    sess_word = "session" if sessions == 1 else "sessions"
    mins_raw = max(0.0, float(summary.total_focus_minutes))
    mins_str = f"{mins_raw:.1f}".rstrip("0").rstrip(".") or "0"
    return f"Last {summary.days} days: {sessions} completed {sess_word}  |  {mins_str} min focused"


class DiaryEntryCard(QFrame):
    """Card rendering a single Sleep-Time Episodic Diary or legacy episodic_digest entry."""

    def __init__(self, entry: Mapping[str, Any], parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("DiaryEntryCard")
        self.entry = dict(entry)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Maximum)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(12, 10, 12, 10)
        layout.setSpacing(6)

        header = QHBoxLayout()
        header.setContentsMargins(0, 0, 0, 0)
        header.setSpacing(8)

        date_str = str(entry.get("diary_date") or "").strip() or "Unknown date"
        self.date_label = QLabel(date_str, self)
        self.date_label.setStyleSheet("color: #DDA95E; font-size: 12px; font-weight: 700;")
        header.addWidget(self.date_label)

        mood_snap = entry.get("mood_snapshot") if isinstance(entry.get("mood_snapshot"), Mapping) else {}
        band = str(mood_snap.get("band") or mood_snap.get("pose") or "").strip()
        if band:
            mood_pill = QLabel(band, self)
            mood_pill.setStyleSheet(
                "background-color: #2B2622; color: #C2B7AA; border: 1px solid #3D3731; "
                "border-radius: 4px; padding: 1px 6px; font-size: 10px;"
            )
            header.addWidget(mood_pill)

        origin = str(entry.get("origin") or "episodic_diary").strip()
        trust = str(entry.get("source_trust") or "trusted_only").strip()
        badge_text = "Legacy Digest" if origin == "episodic_digest" else trust
        trust_pill = QLabel(badge_text, self)
        trust_pill.setStyleSheet(
            "background-color: #1D3428; color: #88B89E; border: 1px solid #395D4F; "
            "border-radius: 4px; padding: 1px 6px; font-size: 10px;"
        )
        header.addWidget(trust_pill)
        header.addStretch(1)
        layout.addLayout(header)

        body_text = str(entry.get("entry_text") or "").strip()
        self.body_label = QLabel(body_text, self)
        self.body_label.setWordWrap(True)
        self.body_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.body_label.setStyleSheet("color: #F2ECE4; font-size: 12.5px; line-height: 1.35;")
        layout.addWidget(self.body_label)

        highlights = entry.get("highlights")
        if isinstance(highlights, list) and highlights:
            hl_text = "Highlights: " + " · ".join(str(h) for h in highlights if str(h).strip())
            hl_label = QLabel(hl_text, self)
            hl_label.setWordWrap(True)
            hl_label.setStyleSheet("color: #A89E92; font-size: 11px;")
            layout.addWidget(hl_label)


class OpenLoopCard(QFrame):
    """Card rendering an active open_loop (open/surfaced) with Mark Resolved & Dismiss actions."""

    resolve_requested = Signal(int, str)

    def __init__(
        self,
        loop: Mapping[str, Any],
        *,
        now_ts: float,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.setObjectName("OpenLoopCard")
        self.loop = dict(loop)
        self.loop_id = int(loop["id"])
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Maximum)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(12, 10, 12, 10)
        layout.setSpacing(6)

        header = QHBoxLayout()
        header.setContentsMargins(0, 0, 0, 0)
        header.setSpacing(6)

        self.topic_label = QLabel(str(loop.get("topic") or "Open Thread"), self)
        self.topic_label.setWordWrap(True)
        self.topic_label.setStyleSheet("color: #F2ECE4; font-size: 12.5px; font-weight: 600;")
        header.addWidget(self.topic_label, 1)

        status_str = str(loop.get("status") or "open").strip().lower()
        st_fg, st_bg = (
            ("#DDA95E", "#362A1B") if status_str == "surfaced" else ("#88B89E", "#1D3428")
        )
        self.status_badge = QLabel(status_str, self)
        self.status_badge.setStyleSheet(
            f"background-color: {st_bg}; color: {st_fg}; border-radius: 4px; "
            f"padding: 1px 6px; font-size: 10px; font-weight: 600;"
        )
        header.addWidget(self.status_badge)
        layout.addLayout(header)

        ctx_summary = str(loop.get("context_summary") or "").strip()
        self.summary_label = QLabel(ctx_summary, self)
        self.summary_label.setWordWrap(True)
        self.summary_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.summary_label.setStyleSheet("color: #C2B7AA; font-size: 12px;")
        layout.addWidget(self.summary_label)

        meta_parts = [
            f"source: {loop.get('source_type', 'user_chat')}",
            f"priority: {loop.get('priority', 5)}",
        ]
        cd_raw = loop.get("cooldown_until")
        self.cooldown_label: QLabel | None = None
        if cd_raw is not None:
            try:
                cd_val = float(cd_raw)
                if cd_val > float(now_ts):
                    cd_str = _format_timestamp(cd_val)
                    self.cooldown_label = QLabel(f"Cooldown active until {cd_str}", self)
                    self.cooldown_label.setStyleSheet("color: #DDA95E; font-size: 11px;")
            except (TypeError, ValueError):
                pass

        meta_lbl = QLabel(" · ".join(meta_parts), self)
        meta_lbl.setStyleSheet("color: #8E8377; font-size: 10.5px;")
        layout.addWidget(meta_lbl)
        if self.cooldown_label is not None:
            layout.addWidget(self.cooldown_label)

        btn_row = QHBoxLayout()
        btn_row.setContentsMargins(0, 2, 0, 0)
        btn_row.setSpacing(6)
        btn_row.addStretch(1)

        self.resolve_btn = QPushButton("Mark Resolved", self)
        self.resolve_btn.setObjectName("PrimaryButton")
        self.resolve_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.resolve_btn.clicked.connect(
            lambda _checked=False: self.resolve_requested.emit(self.loop_id, "resolved")
        )
        btn_row.addWidget(self.resolve_btn)

        self.dismiss_btn = QPushButton("Dismiss", self)
        self.dismiss_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.dismiss_btn.clicked.connect(
            lambda _checked=False: self.resolve_requested.emit(self.loop_id, "dismissed")
        )
        btn_row.addWidget(self.dismiss_btn)
        layout.addLayout(btn_row)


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
        self._activity_rows: list[dict[str, Any]] = []
        self._job_rows: list[dict[str, Any]] = []
        self._rsi_rows: list[dict[str, Any]] = []
        self._diary_entries: list[dict[str, Any]] = []
        self._diary_cards: list[DiaryEntryCard] = []
        self._open_loop_rows: list[dict[str, Any]] = []
        self._open_loop_cards: list[OpenLoopCard] = []
        self._engagement_summary: dict[str, Any] = {}

        self.setWindowTitle(MEMORY_VIEWER_WINDOW_TITLE)
        ico_path = ASSETS_DIR / "desktop_friend.ico"
        if ico_path.is_file():
            self.setWindowIcon(QIcon(str(ico_path)))
        self.resize(960, 640)
        self.setStyleSheet(_WARM_JOURNAL_STYLESHEET)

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
        title_label = QLabel("Kiri's Journal & Local Memory", banner)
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

        # 2. Kiri's Journal + Category + Activity / Jobs / RSI Tabs
        self.category_tabs = QTabBar(self)
        self.category_tabs.setExpanding(False)
        journal_idx = self.category_tabs.addTab("Kiri's Journal")
        self.category_tabs.setTabData(journal_idx, KIRI_JOURNAL_TAB_KEY)
        for label, cat_key in CATEGORY_TABS:
            idx = self.category_tabs.addTab(label)
            self.category_tabs.setTabData(idx, cat_key)
        act_idx = self.category_tabs.addTab("Activity Log")
        self.category_tabs.setTabData(act_idx, ACTIVITY_LOG_TAB_KEY)
        jobs_idx = self.category_tabs.addTab("Background Jobs")
        self.category_tabs.setTabData(jobs_idx, BACKGROUND_JOBS_TAB_KEY)
        rsi_idx = self.category_tabs.addTab("RSI Upgrades")
        self.category_tabs.setTabData(rsi_idx, RSI_RUNS_TAB_KEY)
        self.category_tabs.currentChanged.connect(self._on_tab_changed)
        root.addWidget(self.category_tabs)

        self._view_stack = QStackedWidget(self)
        root.addWidget(self._view_stack, 1)

        # Page 0: Memories View
        self._memories_page = QWidget(self._view_stack)
        mem_layout = QVBoxLayout(self._memories_page)
        mem_layout.setContentsMargins(0, 0, 0, 0)
        mem_layout.setSpacing(10)

        # 3. Live Hybrid Search + Superseded History Toggle
        search_row = QHBoxLayout()
        search_row.setSpacing(8)

        self.search_input = QLineEdit(self._memories_page)
        self.search_input.setPlaceholderText("Search memories (hybrid FTS5 + semantic vector)...")
        self.search_input.setClearButtonEnabled(True)
        self.search_input.textChanged.connect(self._on_search_text_changed)
        self.search_input.returnPressed.connect(self._on_search_submitted)
        search_row.addWidget(self.search_input, 1)

        self.search_button = QPushButton("Search", self._memories_page)
        self.search_button.clicked.connect(self._on_search_submitted)
        search_row.addWidget(self.search_button)

        self.history_checkbox = QCheckBox("Show Superseded History", self._memories_page)
        self.history_checkbox.toggled.connect(self._on_history_toggled)
        search_row.addWidget(self.history_checkbox)
        mem_layout.addLayout(search_row)

        self._search_timer = QTimer(self)
        self._search_timer.setSingleShot(True)
        self._search_timer.setInterval(150)
        self._search_timer.timeout.connect(self.refresh)

        # 4. Plain-English Memory Table
        self.memory_table = QTableWidget(0, 6, self._memories_page)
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
        mem_layout.addWidget(self.memory_table, 1)

        # 5. CRUD Action Bar
        actions_row = QHBoxLayout()
        actions_row.setSpacing(8)

        self.add_button = QPushButton("Add Memory", self._memories_page)
        self.add_button.setObjectName("PrimaryButton")
        self.add_button.clicked.connect(self._on_add_clicked)
        actions_row.addWidget(self.add_button)

        self.edit_button = QPushButton("Edit / Supersede", self._memories_page)
        self.edit_button.clicked.connect(self._on_edit_clicked)
        actions_row.addWidget(self.edit_button)

        self.forget_button = QPushButton("Forget", self._memories_page)
        self.forget_button.clicked.connect(self._on_forget_clicked)
        actions_row.addWidget(self.forget_button)

        self.purge_button = QPushButton("Purge Permanently", self._memories_page)
        self.purge_button.setObjectName("DangerButton")
        self.purge_button.clicked.connect(self._on_purge_clicked)
        actions_row.addWidget(self.purge_button)

        actions_row.addStretch(1)
        self.count_label = QLabel("0 memories", self._memories_page)
        self.count_label.setObjectName("CountLabel")
        actions_row.addWidget(self.count_label)
        mem_layout.addLayout(actions_row)

        self._view_stack.addWidget(self._memories_page)

        # Page 1: Assistant Activity Log View
        self._activity_page = QWidget(self._view_stack)
        act_layout = QVBoxLayout(self._activity_page)
        act_layout.setContentsMargins(0, 0, 0, 0)
        act_layout.setSpacing(10)

        act_filter_row = QHBoxLayout()
        act_filter_row.setSpacing(8)
        act_filter_row.addWidget(QLabel("Action:", self._activity_page))
        self.activity_filter_combo = QComboBox(self._activity_page)
        self.activity_filter_combo.addItem("All Actions", None)
        for act_type in ACTIVITY_ACTION_TYPES:
            self.activity_filter_combo.addItem(act_type, act_type)
        self.activity_filter_combo.currentIndexChanged.connect(lambda _idx: self.refresh_activity_log())
        act_filter_row.addWidget(self.activity_filter_combo)

        act_filter_row.addWidget(QLabel("Window:", self._activity_page))
        self.activity_window_combo = QComboBox(self._activity_page)
        self.activity_window_combo.addItem("All Time", None)
        self.activity_window_combo.addItem("Last 24h", 24)
        self.activity_window_combo.addItem("Last 72h", 72)
        self.activity_window_combo.addItem("Last 7 days", 168)
        self.activity_window_combo.currentIndexChanged.connect(lambda _idx: self.refresh_activity_log())
        act_filter_row.addWidget(self.activity_window_combo)
        act_filter_row.addStretch(1)
        act_layout.addLayout(act_filter_row)

        self.activity_table = QTableWidget(0, 4, self._activity_page)
        self.activity_table.setHorizontalHeaderLabels(
            ["Timestamp", "Action", "Summary", "Source"]
        )
        self.activity_table.setAlternatingRowColors(True)
        self.activity_table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.activity_table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.activity_table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.activity_table.verticalHeader().setVisible(False)
        self.activity_table.setWordWrap(True)

        act_header = self.activity_table.horizontalHeader()
        act_header.setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
        act_header.setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
        act_header.setSectionResizeMode(2, QHeaderView.ResizeMode.Stretch)
        act_header.setSectionResizeMode(3, QHeaderView.ResizeMode.ResizeToContents)

        self.activity_table.itemSelectionChanged.connect(self._update_activity_buttons)
        act_layout.addWidget(self.activity_table, 1)

        act_actions_row = QHBoxLayout()
        act_actions_row.setSpacing(8)
        self.restore_button = QPushButton("Restore Deleted Memory", self._activity_page)
        self.restore_button.setObjectName("PrimaryButton")
        self.restore_button.setEnabled(False)
        self.restore_button.clicked.connect(self._on_restore_clicked)
        act_actions_row.addWidget(self.restore_button)
        act_actions_row.addStretch(1)
        self.activity_count_label = QLabel("0 entries", self._activity_page)
        self.activity_count_label.setObjectName("CountLabel")
        act_actions_row.addWidget(self.activity_count_label)
        act_layout.addLayout(act_actions_row)

        self._view_stack.addWidget(self._activity_page)

        # Page 2: Background Jobs View
        self._jobs_page = QWidget(self._view_stack)
        jobs_layout = QVBoxLayout(self._jobs_page)
        jobs_layout.setContentsMargins(0, 0, 0, 0)
        jobs_layout.setSpacing(10)

        jobs_filter_row = QHBoxLayout()
        jobs_filter_row.setSpacing(8)
        jobs_filter_row.addWidget(QLabel("Status:", self._jobs_page))
        self.job_status_combo = QComboBox(self._jobs_page)
        self.job_status_combo.addItem("All Statuses", None)
        for st in VALID_JOB_STATUSES:
            self.job_status_combo.addItem(st, st)
        self.job_status_combo.currentIndexChanged.connect(lambda _idx: self.refresh_jobs())
        jobs_filter_row.addWidget(self.job_status_combo)
        jobs_filter_row.addStretch(1)
        jobs_layout.addLayout(jobs_filter_row)

        self.jobs_table = QTableWidget(0, 5, self._jobs_page)
        self.jobs_table.setHorizontalHeaderLabels(
            ["ID", "Type", "Priority", "Status", "Summary"]
        )
        self.jobs_table.setAlternatingRowColors(True)
        self.jobs_table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.jobs_table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.jobs_table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.jobs_table.verticalHeader().setVisible(False)
        self.jobs_table.setWordWrap(True)

        jobs_header = self.jobs_table.horizontalHeader()
        jobs_header.setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
        jobs_header.setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
        jobs_header.setSectionResizeMode(2, QHeaderView.ResizeMode.ResizeToContents)
        jobs_header.setSectionResizeMode(3, QHeaderView.ResizeMode.ResizeToContents)
        jobs_header.setSectionResizeMode(4, QHeaderView.ResizeMode.Stretch)
        self.jobs_table.itemSelectionChanged.connect(self._on_job_selection_changed)
        jobs_layout.addWidget(self.jobs_table, 2)

        self.job_detail_view = QPlainTextEdit(self._jobs_page)
        self.job_detail_view.setReadOnly(True)
        self.job_detail_view.setPlaceholderText("Select a background job to inspect its output or payload...")
        self.job_detail_view.setMinimumHeight(110)
        jobs_layout.addWidget(self.job_detail_view, 1)

        jobs_actions_row = QHBoxLayout()
        jobs_actions_row.setSpacing(8)
        self.job_run_now_button = QPushButton("Run Now", self._jobs_page)
        self.job_run_now_button.setObjectName("PrimaryButton")
        self.job_run_now_button.setEnabled(False)
        self.job_run_now_button.clicked.connect(self.promote_selected_job_now)
        jobs_actions_row.addWidget(self.job_run_now_button)

        self.job_cancel_button = QPushButton("Cancel Job", self._jobs_page)
        self.job_cancel_button.setObjectName("DangerButton")
        self.job_cancel_button.setEnabled(False)
        self.job_cancel_button.clicked.connect(self.cancel_selected_job)
        jobs_actions_row.addWidget(self.job_cancel_button)

        jobs_actions_row.addStretch(1)
        self.jobs_count_label = QLabel("0 jobs", self._jobs_page)
        self.jobs_count_label.setObjectName("CountLabel")
        jobs_actions_row.addWidget(self.jobs_count_label)
        jobs_layout.addLayout(jobs_actions_row)

        self._view_stack.addWidget(self._jobs_page)

        # Page 3: RSI Upgrades View (detached transcripts, diff stats & verification scorecards)
        self._rsi_page = QWidget(self._view_stack)
        rsi_layout = QVBoxLayout(self._rsi_page)
        rsi_layout.setContentsMargins(0, 0, 0, 0)
        rsi_layout.setSpacing(10)

        rsi_filter_row = QHBoxLayout()
        rsi_filter_row.setSpacing(8)
        rsi_filter_row.addWidget(QLabel("Status:", self._rsi_page))
        self.rsi_status_combo = QComboBox(self._rsi_page)
        self.rsi_status_combo.addItem("All Statuses", None)
        for st in VALID_RSI_STATUSES:
            self.rsi_status_combo.addItem(st, st)
        self.rsi_status_combo.currentIndexChanged.connect(lambda _idx: self.refresh_rsi_runs())
        rsi_filter_row.addWidget(self.rsi_status_combo)
        rsi_filter_row.addStretch(1)
        self.rsi_count_label = QLabel("0 runs", self._rsi_page)
        self.rsi_count_label.setObjectName("CountLabel")
        rsi_filter_row.addWidget(self.rsi_count_label)
        rsi_layout.addLayout(rsi_filter_row)

        self.rsi_table = QTableWidget(0, 6, self._rsi_page)
        self.rsi_table.setHorizontalHeaderLabels(
            ["ID", "Slug", "Title", "Trigger", "Status", "Verification"]
        )
        self.rsi_table.setAlternatingRowColors(True)
        self.rsi_table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.rsi_table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.rsi_table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.rsi_table.verticalHeader().setVisible(False)
        self.rsi_table.setWordWrap(True)

        rsi_header = self.rsi_table.horizontalHeader()
        rsi_header.setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
        rsi_header.setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
        rsi_header.setSectionResizeMode(2, QHeaderView.ResizeMode.Stretch)
        rsi_header.setSectionResizeMode(3, QHeaderView.ResizeMode.ResizeToContents)
        rsi_header.setSectionResizeMode(4, QHeaderView.ResizeMode.ResizeToContents)
        rsi_header.setSectionResizeMode(5, QHeaderView.ResizeMode.ResizeToContents)
        self.rsi_table.itemSelectionChanged.connect(self._on_rsi_selection_changed)
        rsi_layout.addWidget(self.rsi_table, 2)

        self.rsi_detail_view = QPlainTextEdit(self._rsi_page)
        self.rsi_detail_view.setReadOnly(True)
        self.rsi_detail_view.setPlaceholderText(
            "Select an RSI upgrade run to inspect its proposal, DeepSeek <-> agy transcript, diff stat, and verification scorecard..."
        )
        self.rsi_detail_view.setMinimumHeight(140)
        rsi_layout.addWidget(self.rsi_detail_view, 2)

        self._view_stack.addWidget(self._rsi_page)

        # Page 4: Kiri's Journal View (index 4 preserved for backward-compatible stack indices 0..3)
        self._journal_page = QWidget(self._view_stack)
        journal_layout = QVBoxLayout(self._journal_page)
        journal_layout.setContentsMargins(0, 0, 0, 0)
        journal_layout.setSpacing(10)

        # Top Zone: Familiarity Tier & Desk Props Shelf
        self._journal_familiarity_card = QFrame(self._journal_page)
        self._journal_familiarity_card.setObjectName("JournalFamiliarityCard")
        fam_layout = QVBoxLayout(self._journal_familiarity_card)
        fam_layout.setContentsMargins(14, 10, 14, 10)
        fam_layout.setSpacing(8)

        fam_top = QHBoxLayout()
        fam_top.setSpacing(10)

        self.journal_tier_badge = QLabel("New Roommate", self._journal_familiarity_card)
        self.journal_tier_badge.setStyleSheet(
            "background-color: #362A1B; color: #DDA95E; border: 1px solid #6E5430; "
            "border-radius: 5px; padding: 2px 9px; font-size: 12px; font-weight: 700;"
        )
        fam_top.addWidget(self.journal_tier_badge)

        self.journal_stats_label = QLabel("", self._journal_familiarity_card)
        self.journal_stats_label.setStyleSheet("color: #C2B7AA; font-size: 12px;")
        fam_top.addWidget(self.journal_stats_label, 1)

        self.journal_progress_bar = QProgressBar(self._journal_familiarity_card)
        self.journal_progress_bar.setObjectName("FamiliarityProgress")
        self.journal_progress_bar.setFixedWidth(160)
        self.journal_progress_bar.setRange(0, 100)
        self.journal_progress_bar.setValue(0)
        fam_top.addWidget(self.journal_progress_bar)
        fam_layout.addLayout(fam_top)

        props_row = QHBoxLayout()
        props_row.setSpacing(8)
        props_lbl = QLabel("Desk Props:", self._journal_familiarity_card)
        props_lbl.setStyleSheet("color: #A89E92; font-size: 11px; font-weight: 600;")
        props_row.addWidget(props_lbl)

        self._prop_chip_widgets: dict[str, QFrame] = {}
        self._prop_chip_status: dict[str, QLabel] = {}
        for prop_key, prop_title, prop_desc in _JOURNAL_PROPS_ORDER:
            chip = QFrame(self._journal_familiarity_card)
            chip.setObjectName("PropChip")
            chip.setProperty("unlocked", False)
            chip.setToolTip(prop_desc)
            cl = QHBoxLayout(chip)
            cl.setContentsMargins(7, 3, 7, 3)
            cl.setSpacing(5)
            p_path = PROPS_DIR / f"{prop_key}.png"
            if p_path.is_file():
                pm = QPixmap(str(p_path))
                if not pm.isNull():
                    icon_lbl = QLabel(chip)
                    icon_lbl.setPixmap(
                        pm.scaled(
                            18,
                            18,
                            Qt.AspectRatioMode.KeepAspectRatio,
                            Qt.TransformationMode.SmoothTransformation,
                        )
                    )
                    cl.addWidget(icon_lbl)
            name_lbl = QLabel(prop_title, chip)
            name_lbl.setStyleSheet("color: #F2ECE4; font-size: 11px; font-weight: 600;")
            cl.addWidget(name_lbl)
            st_lbl = QLabel("Locked", chip)
            st_lbl.setStyleSheet("color: #8E8377; font-size: 10px;")
            cl.addWidget(st_lbl)
            self._prop_chip_widgets[prop_key] = chip
            self._prop_chip_status[prop_key] = st_lbl
            props_row.addWidget(chip)
        props_row.addStretch(1)
        fam_layout.addLayout(props_row)

        journal_layout.addWidget(self._journal_familiarity_card)

        # Bottom Split: Episodic Diary (left) + Open Loops (right)
        panes_row = QHBoxLayout()
        panes_row.setSpacing(10)

        # Left Pane: Sleep-Time Episodic Diary
        diary_pane = QFrame(self._journal_page)
        diary_pane.setObjectName("JournalPane")
        diary_pane_layout = QVBoxLayout(diary_pane)
        diary_pane_layout.setContentsMargins(12, 10, 12, 10)
        diary_pane_layout.setSpacing(8)

        diary_hdr = QHBoxLayout()
        diary_title = QLabel("Sleep-Time Episodic Diary", diary_pane)
        diary_title.setStyleSheet("color: #F2ECE4; font-size: 13px; font-weight: 600;")
        diary_hdr.addWidget(diary_title)
        diary_hdr.addStretch(1)
        self.diary_count_label = QLabel("0 entries", diary_pane)
        self.diary_count_label.setObjectName("CountLabel")
        diary_hdr.addWidget(self.diary_count_label)
        diary_pane_layout.addLayout(diary_hdr)

        self._diary_scroll = QScrollArea(diary_pane)
        self._diary_scroll.setObjectName("JournalScroll")
        self._diary_scroll.setWidgetResizable(True)
        self._diary_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self._diary_container = QWidget(self._diary_scroll)
        self._diary_container.setObjectName("JournalScrollContainer")
        self._diary_layout = QVBoxLayout(self._diary_container)
        self._diary_layout.setContentsMargins(0, 0, 4, 0)
        self._diary_layout.setSpacing(8)
        self._diary_empty_label = QLabel(
            "No episodic diary entries yet. Quiet off-peak reflections appear here once consolidated.",
            self._diary_container,
        )
        self._diary_empty_label.setWordWrap(True)
        self._diary_empty_label.setStyleSheet("color: #8E8377; font-size: 12px; padding: 12px;")
        self._diary_layout.addWidget(self._diary_empty_label)
        self._diary_layout.addStretch(1)
        self._diary_scroll.setWidget(self._diary_container)
        diary_pane_layout.addWidget(self._diary_scroll, 1)
        panes_row.addWidget(diary_pane, 3)

        # Right Pane: Open Loops Follow-Ups
        loops_pane = QFrame(self._journal_page)
        loops_pane.setObjectName("JournalPane")
        loops_pane_layout = QVBoxLayout(loops_pane)
        loops_pane_layout.setContentsMargins(12, 10, 12, 10)
        loops_pane_layout.setSpacing(8)

        loops_hdr = QHBoxLayout()
        loops_title = QLabel("Open Loops & Follow-Ups", loops_pane)
        loops_title.setStyleSheet("color: #F2ECE4; font-size: 13px; font-weight: 600;")
        loops_hdr.addWidget(loops_title)
        loops_hdr.addStretch(1)
        self.open_loops_count_label = QLabel("0 open", loops_pane)
        self.open_loops_count_label.setObjectName("CountLabel")
        loops_hdr.addWidget(self.open_loops_count_label)
        loops_pane_layout.addLayout(loops_hdr)

        self._loops_scroll = QScrollArea(loops_pane)
        self._loops_scroll.setObjectName("JournalScroll")
        self._loops_scroll.setWidgetResizable(True)
        self._loops_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self._loops_container = QWidget(self._loops_scroll)
        self._loops_container.setObjectName("JournalScrollContainer")
        self._loops_layout = QVBoxLayout(self._loops_container)
        self._loops_layout.setContentsMargins(0, 0, 4, 0)
        self._loops_layout.setSpacing(8)
        self._loops_empty_label = QLabel(
            "No active open loops. Unfinished threads from chats or focus sessions show up here.",
            self._loops_container,
        )
        self._loops_empty_label.setWordWrap(True)
        self._loops_empty_label.setStyleSheet("color: #8E8377; font-size: 12px; padding: 12px;")
        self._loops_layout.addWidget(self._loops_empty_label)
        self._loops_layout.addStretch(1)
        self._loops_scroll.setWidget(self._loops_container)
        loops_pane_layout.addWidget(self._loops_scroll, 1)
        panes_row.addWidget(loops_pane, 2)

        journal_layout.addLayout(panes_row, 1)
        self._view_stack.addWidget(self._journal_page)

        self.refresh()

    # ------------------------------------------------------------------
    # Filtering / Query State Helpers
    # ------------------------------------------------------------------
    def is_journal_view(self) -> bool:
        idx = self.category_tabs.currentIndex()
        if idx < 0:
            return False
        return self.category_tabs.tabData(idx) == KIRI_JOURNAL_TAB_KEY

    def is_activity_log_view(self) -> bool:
        idx = self.category_tabs.currentIndex()
        if idx < 0:
            return False
        return self.category_tabs.tabData(idx) == ACTIVITY_LOG_TAB_KEY

    def is_jobs_view(self) -> bool:
        idx = self.category_tabs.currentIndex()
        if idx < 0:
            return False
        return self.category_tabs.tabData(idx) == BACKGROUND_JOBS_TAB_KEY

    def is_rsi_view(self) -> bool:
        idx = self.category_tabs.currentIndex()
        if idx < 0:
            return False
        return self.category_tabs.tabData(idx) == RSI_RUNS_TAB_KEY

    def show_journal(self) -> None:
        for idx in range(self.category_tabs.count()):
            if self.category_tabs.tabData(idx) == KIRI_JOURNAL_TAB_KEY:
                if self.category_tabs.currentIndex() != idx:
                    self.category_tabs.setCurrentIndex(idx)
                else:
                    self.refresh()
                return

    def show_activity_log(self) -> None:
        for idx in range(self.category_tabs.count()):
            if self.category_tabs.tabData(idx) == ACTIVITY_LOG_TAB_KEY:
                if self.category_tabs.currentIndex() != idx:
                    self.category_tabs.setCurrentIndex(idx)
                else:
                    self.refresh()
                return

    def show_background_jobs(self) -> None:
        for idx in range(self.category_tabs.count()):
            if self.category_tabs.tabData(idx) == BACKGROUND_JOBS_TAB_KEY:
                if self.category_tabs.currentIndex() != idx:
                    self.category_tabs.setCurrentIndex(idx)
                else:
                    self.refresh()
                return

    def show_rsi_upgrades(self) -> None:
        for idx in range(self.category_tabs.count()):
            if self.category_tabs.tabData(idx) == RSI_RUNS_TAB_KEY:
                if self.category_tabs.currentIndex() != idx:
                    self.category_tabs.setCurrentIndex(idx)
                else:
                    self.refresh()
                return

    def selected_category(self) -> str | None:
        idx = self.category_tabs.currentIndex()
        if idx < 0:
            return None
        data = self.category_tabs.tabData(idx)
        if data is None or data in (
            KIRI_JOURNAL_TAB_KEY,
            ACTIVITY_LOG_TAB_KEY,
            BACKGROUND_JOBS_TAB_KEY,
            RSI_RUNS_TAB_KEY,
        ):
            return None
        return str(data)

    def set_category_filter(self, category: str | None) -> None:
        target = category.strip().lower() if isinstance(category, str) else None
        for idx in range(self.category_tabs.count()):
            tab_data = self.category_tabs.tabData(idx)
            if tab_data in (
                KIRI_JOURNAL_TAB_KEY,
                ACTIVITY_LOG_TAB_KEY,
                BACKGROUND_JOBS_TAB_KEY,
                RSI_RUNS_TAB_KEY,
            ):
                continue
            if tab_data == target:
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
        if self.is_journal_view():
            self._view_stack.setCurrentIndex(4)
        elif self.is_rsi_view():
            self._view_stack.setCurrentIndex(3)
        elif self.is_jobs_view():
            self._view_stack.setCurrentIndex(2)
        elif self.is_activity_log_view():
            self._view_stack.setCurrentIndex(1)
        else:
            self._view_stack.setCurrentIndex(0)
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
        self.refresh_journal()
        self.refresh_activity_log()
        self.refresh_jobs()
        self.refresh_rsi_runs()
        return list(records)

    def displayed_diary_entries(self) -> list[dict[str, Any]]:
        return list(self._diary_entries)

    def displayed_open_loops(self) -> list[dict[str, Any]]:
        return list(self._open_loop_rows)

    def resolve_open_loop_entry(self, loop_id: int, *, status: str = "resolved") -> bool:
        if not hasattr(self._store, "resolve_open_loop"):
            return False
        ok = self._store.resolve_open_loop(int(loop_id), status=status)
        if ok:
            self.refresh_journal()
            self.memories_changed.emit()
            verb = "Resolved" if status == "resolved" else "Dismissed"
            self.status_message.emit(f"{verb} open loop #{int(loop_id)}")
        return bool(ok)

    def _clear_layout_cards(self, layout: QVBoxLayout, cards: list[Any]) -> None:
        for card in cards:
            layout.removeWidget(card)
            card.deleteLater()
        cards.clear()

    def _collect_journal_diary_entries(self) -> list[dict[str, Any]]:
        entries: list[dict[str, Any]] = []
        seen_dates: set[str] = set()

        if hasattr(self._store, "list_episodic_diary"):
            for item in self._store.list_episodic_diary(limit=30):
                row = dict(item)
                row.setdefault("origin", "episodic_diary")
                entries.append(row)
                d_str = str(row.get("diary_date") or "").strip()
                if d_str:
                    seen_dates.add(d_str)

        # Legacy episodic_digest memories fallback
        if hasattr(self._store, "list_memories"):
            session_recs = self._store.list_memories(
                categories="session_logs",
                include_history=False,
                limit=50,
            )
            for rec in session_recs:
                raw_meta = getattr(rec, "metadata", "{}")
                meta: dict[str, Any] = {}
                if isinstance(raw_meta, Mapping):
                    meta = dict(raw_meta)
                elif isinstance(raw_meta, str) and raw_meta.strip():
                    try:
                        parsed = json.loads(raw_meta)
                        if isinstance(parsed, dict):
                            meta = parsed
                    except (json.JSONDecodeError, TypeError, ValueError):
                        meta = {}
                if str(meta.get("kind", "")).strip().lower() != "episodic_digest":
                    continue
                digest_date = str(meta.get("digest_date") or "").strip()
                if not digest_date:
                    digest_date = _format_timestamp(rec.created_at).split(" ")[0]
                if digest_date in seen_dates:
                    continue
                seen_dates.add(digest_date)
                entries.append(
                    {
                        "id": f"legacy-{rec.id}",
                        "diary_date": digest_date,
                        "entry_text": rec.content,
                        "mood_snapshot": meta.get("mood_snapshot") if isinstance(meta.get("mood_snapshot"), dict) else {},
                        "highlights": [],
                        "source_trust": rec.provenance,
                        "origin": "episodic_digest",
                    }
                )

        entries.sort(key=lambda item: str(item.get("diary_date") or ""), reverse=True)
        return entries

    def refresh_journal(self) -> dict[str, Any]:
        # 1. Familiarity & Props shelf
        v2_summary: dict[str, Any] = {}
        if hasattr(self._store, "get_v2_engagement_summary"):
            v2_summary = dict(self._store.get_v2_engagement_summary() or {})
        stats = self._store.get_companion_stats() if hasattr(self._store, "get_companion_stats") else None

        if v2_summary:
            tier = str(v2_summary.get("v2_tier") or compute_v2_familiarity_tier(v2_summary))
            qualified_days = int(v2_summary.get("qualified_days", 0) or 0)
            meaningful_chats = int(v2_summary.get("total_meaningful_chats", 0) or 0)
            sessions_done = int(v2_summary.get("sessions_completed", 0) or 0)
            focus_mins = float(v2_summary.get("total_focus_minutes", 0.0) or 0.0)
            diary_cnt = int(v2_summary.get("diary_entries", 0) or 0)
            unlocked = {str(p) for p in (v2_summary.get("unlocked_props") or [])}
        else:
            days_active = stats.days_active if stats is not None else 0
            tier = compute_familiarity_tier(days_active)
            qualified_days = days_active
            meaningful_chats = stats.total_chats if stats is not None else 0
            sessions_done = stats.sessions_completed if stats is not None else 0
            focus_mins = 0.0
            diary_cnt = 0
            unlocked = {"coffee", "notebook", "zzz"} if tier == "new" else {
                "coffee", "notebook", "zzz", "headphones", "rsi_wrench"
            }

        self._engagement_summary = {
            **v2_summary,
            "v2_tier": tier,
            "unlocked_props": sorted(unlocked),
        }
        tier_label = _TIER_DISPLAY_NAMES.get(tier, tier)
        self.journal_tier_badge.setText(tier_label)

        mins_fmt = f"{focus_mins:.0f}"
        late_nights = stats.late_nights_shared if stats is not None else 0
        self.journal_stats_label.setText(
            f"{qualified_days} qualified days · {meaningful_chats} meaningful chats · "
            f"{sessions_done} sessions ({mins_fmt} min) · {diary_cnt} diary entries · "
            f"{late_nights} late nights (zero streak guilt)"
        )
        if tier == "new":
            pct = min(100, round((qualified_days / 7.0) * 100.0))
            self.journal_progress_bar.setToolTip(f"{qualified_days}/7 qualified days toward Settled In")
        elif tier == "settled":
            pct = min(100, round((qualified_days / 28.0) * 100.0))
            self.journal_progress_bar.setToolTip(f"{qualified_days}/28 qualified days toward Old Roommate")
        else:
            pct = 100
            self.journal_progress_bar.setToolTip("Old Roommate tier reached")
        self.journal_progress_bar.setValue(pct)

        for prop_key, chip in self._prop_chip_widgets.items():
            is_unlocked = prop_key in unlocked
            chip.setProperty("unlocked", is_unlocked)
            st_lbl = self._prop_chip_status.get(prop_key)
            if st_lbl is not None:
                st_lbl.setText("Unlocked" if is_unlocked else "Locked")
                st_lbl.setStyleSheet(
                    "color: #88B89E; font-size: 10px; font-weight: 600;"
                    if is_unlocked
                    else "color: #8E8377; font-size: 10px;"
                )
            style = chip.style()
            if style is not None:
                style.unpolish(chip)
                style.polish(chip)
            chip.update()

        # 2. Episodic Diary + legacy episodic_digest
        diary_entries = self._collect_journal_diary_entries()
        self._diary_entries = list(diary_entries)
        self._clear_layout_cards(self._diary_layout, self._diary_cards)
        self._diary_empty_label.setVisible(not diary_entries)
        for entry in diary_entries:
            card = DiaryEntryCard(entry, parent=self._diary_container)
            self._diary_cards.append(card)
            insert_idx = max(0, self._diary_layout.count() - 1)
            self._diary_layout.insertWidget(insert_idx, card)
        d_cnt = len(diary_entries)
        self.diary_count_label.setText(f"{d_cnt} {'entry' if d_cnt == 1 else 'entries'}")

        # 3. Active open_loops (status IN ('open', 'surfaced'))
        loops: list[dict[str, Any]] = []
        if hasattr(self._store, "list_open_loops"):
            loops = self._store.list_open_loops(statuses=("open", "surfaced"), limit=20)
        self._open_loop_rows = list(loops)
        self._clear_layout_cards(self._loops_layout, self._open_loop_cards)
        self._loops_empty_label.setVisible(not loops)
        now_ts = (
            float(self._store._clock())
            if hasattr(self._store, "_clock") and callable(self._store._clock)
            else time.time()
        )
        for loop in loops:
            card = OpenLoopCard(loop, now_ts=now_ts, parent=self._loops_container)
            card.resolve_requested.connect(
                lambda lid, st: self.resolve_open_loop_entry(lid, status=st)
            )
            self._open_loop_cards.append(card)
            insert_idx = max(0, self._loops_layout.count() - 1)
            self._loops_layout.insertWidget(insert_idx, card)
        l_cnt = len(loops)
        self.open_loops_count_label.setText(f"{l_cnt} open")

        return {
            "engagement": self._engagement_summary,
            "diary_entries": diary_entries,
            "open_loops": loops,
        }

    def displayed_rsi_runs(self) -> list[dict[str, Any]]:
        return list(self._rsi_rows)

    def selected_rsi_run(self) -> dict[str, Any] | None:
        row = self.rsi_table.currentRow()
        if 0 <= row < len(self._rsi_rows):
            return self._rsi_rows[row]
        return None

    def select_rsi_run_by_id(self, run_id: int) -> bool:
        for row, run in enumerate(self._rsi_rows):
            if int(run["id"]) == int(run_id):
                self.rsi_table.selectRow(row)
                self._on_rsi_selection_changed()
                return True
        return False

    def refresh_rsi_runs(self) -> list[dict[str, Any]]:
        if not hasattr(self._store, "list_rsi_runs"):
            return []
        prev_id = int(self.selected_rsi_run()["id"]) if self.selected_rsi_run() is not None else None
        status_filter = self.rsi_status_combo.currentData()
        runs = self._store.list_rsi_runs(
            status=str(status_filter) if status_filter else None,
            limit=100,
        )
        self._populate_rsi_table(runs)
        if prev_id is not None:
            self.select_rsi_run_by_id(prev_id)
        self._on_rsi_selection_changed()
        return list(runs)

    def _populate_rsi_table(self, runs: list[dict[str, Any]]) -> None:
        self._rsi_rows = list(runs)
        self.rsi_table.setRowCount(len(runs))
        for row, run in enumerate(runs):
            id_item = QTableWidgetItem(f"#{int(run['id'])}")
            id_item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)

            slug_item = QTableWidgetItem(str(run.get("slug", "")))
            title_item = QTableWidgetItem(str(run.get("title", "")))
            title_item.setToolTip(str(run.get("title", "")))

            trig_item = QTableWidgetItem(str(run.get("trigger_source", "")))
            trig_item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)

            st = str(run.get("status", ""))
            st_item = QTableWidgetItem(st)
            st_item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
            fg_hex, bg_hex = _RSI_STATUS_COLORS.get(st, ("#CBD3E1", "#252932"))
            st_item.setForeground(QColor(fg_hex))
            st_item.setBackground(QColor(bg_hex))

            ver = run.get("verification") or {}
            ver_summary = str(ver.get("summary") or ("error" if run.get("error") else "—"))
            ver_item = QTableWidgetItem(ver_summary)
            ver_item.setToolTip(ver_summary)

            for col, item in enumerate((id_item, slug_item, title_item, trig_item, st_item, ver_item)):
                self.rsi_table.setItem(row, col, item)
        self.rsi_table.resizeRowsToContents()
        count = len(runs)
        self.rsi_count_label.setText(f"{count} {'run' if count == 1 else 'runs'}")

    def _on_rsi_selection_changed(self) -> None:
        run = self.selected_rsi_run()
        if run is None:
            self.rsi_detail_view.setPlainText("")
            return

        proposal = run.get("proposal") or {}
        verification = run.get("verification") or {}
        transcript = run.get("transcript") or []

        lines = [
            f"RSI #{run['id']} — {run.get('title', '')} ({run.get('slug', '')})",
            f"Status: {run.get('status', '')} | Trigger: {run.get('trigger_source', '')} | Branch: {run.get('branch_name') or '—'}",
            f"Created: {_format_iso_timestamp(run.get('created_at', ''))} | Updated: {_format_iso_timestamp(run.get('updated_at', ''))}",
            f"agy conversation_id: {run.get('agy_conversation_id') or '—'} | Base SHA: {(run.get('base_sha') or '—')[:12]}",
            "",
            "=== Proposal ===",
            f"Problem: {proposal.get('problem_statement', '—')}",
            f"User Value: {proposal.get('user_value', '—')}",
            f"Architecture: {proposal.get('proposed_architecture', '—')}",
            f"Files in Scope: {', '.join(proposal.get('files_in_scope') or []) or '—'}",
            f"Touches Overlay: {bool(proposal.get('touches_overlay', False))}",
            "",
            "=== Verification Scorecard ===",
            f"Summary: {verification.get('summary', 'not verified')}",
            (
                f"safety_diff_ok={verification.get('safety_diff_ok')} | "
                f"pytest_ok={verification.get('pytest_ok')} | "
                f"evals_ok={verification.get('evals_ok')} | "
                f"resources_ok={verification.get('resources_ok')}"
            ),
        ]
        if run.get("diff_stat"):
            lines.extend(["", "=== Diff Stat ===", str(run["diff_stat"])])
        if run.get("error"):
            lines.extend(["", "=== Error ===", str(run["error"])])
        if transcript:
            lines.extend(["", "=== DeepSeek <-> agy Transcript ==="])
            for idx, entry in enumerate(transcript, start=1):
                if not isinstance(entry, dict):
                    continue
                role = str(entry.get("role", "?"))
                phase = str(entry.get("phase", ""))
                content = str(entry.get("content", "")).strip()
                lines.append(f"[{idx}] {role} ({phase}):\n{content}\n")
        self.rsi_detail_view.setPlainText("\n".join(lines))

    def displayed_jobs(self) -> list[dict[str, Any]]:
        return list(self._job_rows)

    def selected_job(self) -> dict[str, Any] | None:
        row = self.jobs_table.currentRow()
        if 0 <= row < len(self._job_rows):
            return self._job_rows[row]
        return None

    def select_job_by_id(self, job_id: int) -> bool:
        for row, job in enumerate(self._job_rows):
            if int(job["id"]) == int(job_id):
                self.jobs_table.selectRow(row)
                self._on_job_selection_changed()
                return True
        return False

    def refresh_jobs(self) -> list[dict[str, Any]]:
        if not hasattr(self._store, "list_jobs"):
            return []
        prev_id = int(self.selected_job()["id"]) if self.selected_job() is not None else None
        status_filter = self.job_status_combo.currentData()
        jobs = self._store.list_jobs(
            status=str(status_filter) if status_filter else None,
            limit=100,
        )
        self._populate_jobs_table(jobs)
        if prev_id is not None:
            self.select_job_by_id(prev_id)
        self._on_job_selection_changed()
        return list(jobs)

    def _populate_jobs_table(self, jobs: list[dict[str, Any]]) -> None:
        self._job_rows = list(jobs)
        self.jobs_table.setRowCount(len(jobs))
        for row, job in enumerate(jobs):
            id_item = QTableWidgetItem(f"#{int(job['id'])}")
            id_item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)

            type_item = QTableWidgetItem(str(job.get("job_type", "")))
            type_item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)

            prio_item = QTableWidgetItem(str(job.get("priority", "")))
            prio_item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)

            st = str(job.get("status", ""))
            st_item = QTableWidgetItem(st)
            st_item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
            fg_hex, bg_hex = _JOB_STATUS_COLORS.get(st, ("#CBD3E1", "#252932"))
            st_item.setForeground(QColor(fg_hex))
            st_item.setBackground(QColor(bg_hex))

            summary = str(job.get("result_summary") or job.get("error") or f"run_after={job.get('run_after', '')}")
            sum_item = QTableWidgetItem(summary)
            sum_item.setToolTip(summary)

            for col, item in enumerate((id_item, type_item, prio_item, st_item, sum_item)):
                self.jobs_table.setItem(row, col, item)
        self.jobs_table.resizeRowsToContents()
        count = len(jobs)
        self.jobs_count_label.setText(f"{count} {'job' if count == 1 else 'jobs'}")

    def _on_job_selection_changed(self) -> None:
        job = self.selected_job()
        if job is None:
            self.job_run_now_button.setEnabled(False)
            self.job_cancel_button.setEnabled(False)
            self.job_detail_view.setPlainText("")
            return
        st = str(job.get("status", ""))
        self.job_run_now_button.setEnabled(st == "queued" and str(job.get("priority", "")) != "now")
        self.job_cancel_button.setEnabled(st in ("queued", "running"))
        detail = (
            str(job.get("result_markdown") or "").strip()
            or str(job.get("error") or "").strip()
            or str(job.get("result_summary") or "").strip()
            or f"Payload: {job.get('payload_json', '{}')}\nRun after: {job.get('run_after', '')}"
        )
        self.job_detail_view.setPlainText(detail)

    def promote_selected_job_now(self) -> bool:
        job = self.selected_job()
        if job is None:
            return False
        jid = int(job["id"])
        if self._store.promote_job_now(jid):
            self.refresh_jobs()
            self.select_job_by_id(jid)
            self.status_message.emit(f"Promoted job #{jid} to run now")
            return True
        return False

    def cancel_selected_job(self) -> bool:
        job = self.selected_job()
        if job is None:
            return False
        jid = int(job["id"])
        if self._store.cancel_job(jid):
            self.refresh_jobs()
            self.select_job_by_id(jid)
            self.status_message.emit(f"Cancelled job #{jid}")
            return True
        return False

    def displayed_activities(self) -> list[dict[str, Any]]:
        return list(self._activity_rows)

    def selected_activity(self) -> dict[str, Any] | None:
        row = self.activity_table.currentRow()
        if 0 <= row < len(self._activity_rows):
            return self._activity_rows[row]
        return None

    def select_activity_by_id(self, activity_id: int) -> bool:
        for row, entry in enumerate(self._activity_rows):
            if int(entry["id"]) == int(activity_id):
                self.activity_table.selectRow(row)
                self._update_activity_buttons()
                return True
        return False

    def _entry_restorable_ids(self, entry: Mapping[str, Any] | None) -> list[int]:
        if entry is None:
            return []
        if str(entry.get("action_type", "")) not in _RESTORABLE_ACTION_TYPES:
            return []
        raw_ids = entry.get("target_ids")
        if not isinstance(raw_ids, list):
            return []
        restorable: list[int] = []
        for raw_id in raw_ids:
            if isinstance(raw_id, bool):
                continue
            try:
                mid = int(raw_id)
            except (TypeError, ValueError):
                continue
            if mid <= 0:
                continue
            rec = self._store.get_memory(mid)
            if rec is not None and rec.is_deleted and rec.superseded_by is None:
                restorable.append(mid)
        return restorable

    def _update_activity_buttons(self) -> None:
        entry = self.selected_activity()
        self.restore_button.setEnabled(bool(self._entry_restorable_ids(entry)))

    def refresh_activity_log(self) -> list[dict[str, Any]]:
        prev_selected_id = (
            int(self.selected_activity()["id"])
            if self.selected_activity() is not None
            else None
        )
        act_filter = self.activity_filter_combo.currentData()
        win_hours = self.activity_window_combo.currentData()
        entries = self._store.get_activity_log(
            since_hours=float(win_hours) if win_hours is not None else None,
            action_types=[str(act_filter)] if act_filter else None,
            limit=200,
        )
        self._populate_activity_table(entries)
        if prev_selected_id is not None:
            self.select_activity_by_id(prev_selected_id)
        self._update_activity_buttons()
        return list(entries)

    def _populate_activity_table(self, entries: list[dict[str, Any]]) -> None:
        self._activity_rows = list(entries)
        self.activity_table.setRowCount(len(entries))

        for row, entry in enumerate(entries):
            raw_ts = str(entry.get("created_at", ""))
            ts_item = QTableWidgetItem(_format_iso_timestamp(raw_ts))
            ts_item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
            ts_item.setToolTip(raw_ts)
            ts_item.setData(Qt.ItemDataRole.UserRole, int(entry["id"]))

            action_type = str(entry.get("action_type", ""))
            act_item = QTableWidgetItem(action_type)
            act_item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
            fg_hex, bg_hex = _ACTION_TYPE_COLORS.get(action_type, ("#CBD3E1", "#252932"))
            act_item.setForeground(QColor(fg_hex))
            act_item.setBackground(QColor(bg_hex))

            summary = str(entry.get("summary", ""))
            target_ids = entry.get("target_ids") or []
            sum_item = QTableWidgetItem(summary)
            tooltip = f"{summary}\nAffected IDs: {target_ids}" if target_ids else summary
            sum_item.setToolTip(tooltip)

            source = str(entry.get("trigger_source", ""))
            src_item = QTableWidgetItem(source)
            src_item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)

            for col, item in enumerate((ts_item, act_item, sum_item, src_item)):
                self.activity_table.setItem(row, col, item)

        self.activity_table.resizeRowsToContents()
        count = len(entries)
        self.activity_count_label.setText(f"{count} {'entry' if count == 1 else 'entries'}")

    def restore_activity_entry(self, activity_id: int | None = None) -> list[int]:
        entry: dict[str, Any] | None
        if activity_id is None:
            entry = self.selected_activity()
        else:
            entry = next(
                (item for item in self._activity_rows if int(item["id"]) == int(activity_id)),
                None,
            )
        restorable_ids = self._entry_restorable_ids(entry)
        if not restorable_ids:
            return []

        restored_ids: list[int] = []
        for mid in restorable_ids:
            if self._store.restore_memory(mid):
                restored_ids.append(mid)

        if restored_ids:
            if len(restored_ids) == 1:
                rec = self._store.get_memory(restored_ids[0])
                snippet = rec.content if rec is not None else ""
                if len(snippet) > 120:
                    snippet = snippet[:117].rstrip() + "..."
                msg = f"Restored memory #{restored_ids[0]} from Activity Log: {snippet}".strip()
            else:
                msg = f"Restored {len(restored_ids)} memories from Activity Log"
            self._store.log_activity(
                "memory_restore",
                msg,
                target_ids=restored_ids,
                trigger_source="system",
            )
            self.refresh()
            self.memories_changed.emit()
            self.status_message.emit(
                f"Restored memory #{restored_ids[0]}"
                if len(restored_ids) == 1
                else f"Restored {len(restored_ids)} memories"
            )
        return restored_ids

    def _on_restore_clicked(self) -> None:
        self.restore_activity_entry()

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


def apply_tab_selection(window: MemoryViewerWindow, tab: str | None) -> None:
    """Select an initial tab on MemoryViewerWindow from a CLI `--tab` value."""
    norm = str(tab or "journal").strip().lower().replace("-", "_").replace(" ", "_")
    if norm in ("", "journal", "kiri_journal", "kiris_journal"):
        window.show_journal()
    elif norm in ("all", "memories"):
        window.set_category_filter(None)
    elif norm in ("goals", "habits", "preferences", "running_jokes", "session_logs"):
        window.set_category_filter(norm)
    elif norm in ("activity", "activity_log"):
        window.show_activity_log()
    elif norm in ("jobs", "background_jobs"):
        window.show_background_jobs()
    elif norm in ("rsi", "rsi_upgrades"):
        window.show_rsi_upgrades()
    else:
        window.show_journal()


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
    parser.add_argument(
        "--tab",
        default="journal",
        help="Initial tab (journal, all, goals, habits, preferences, running_jokes, session_logs, activity, jobs, rsi)",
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
    apply_tab_selection(window, args.tab)
    window.show()
    try:
        return int(app.exec()) if created_app or isinstance(app, QApplication) else 0
    finally:
        if not window._store_closed:
            store.close()
            window._store_closed = True


if __name__ == "__main__":
    raise SystemExit(main())
