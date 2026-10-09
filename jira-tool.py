#!/usr/bin/env python3
# ----------------------------------------------------------------------
# Copyright (c) 2026 LanDen Labs - Dennis Lang
# https://landenlabs.com
# ----------------------------------------------------------------------
"""jira-tool - List Jira tickets in review and bulk-transition selected ones to QA.

Lists tickets for a Jira project/status/assignee filter in a table with a
per-row checkbox (plus a header checkbox to toggle all), then transitions
every checked ticket to a target status via the "To QA" button.
"""

import os
import re
import subprocess
import sys
from datetime import datetime

import requests
from PyQt6.QtCore import Qt, QSettings, QThread, QTimer, QUrl, pyqtSignal
from PyQt6.QtGui import QBrush, QColor, QDesktopServices
from PyQt6.QtWidgets import (
    QAbstractItemView, QApplication, QCheckBox, QDialog, QDialogButtonBox,
    QFormLayout, QHBoxLayout, QHeaderView, QLabel, QLineEdit, QMainWindow,
    QMenu, QMessageBox, QPushButton, QSizePolicy, QStatusBar, QTableWidget,
    QTableWidgetItem, QVBoxLayout, QWidget,
)

VERSION = "v1.00.00"

try:
    import keyring
    _HAS_KEYRING = True
except ImportError:
    keyring = None
    _HAS_KEYRING = False

ORG = "LanDenLabs"
APP = "jira-tool"
SERVICE_NAME = "py-jira-tool"

DEFAULT_BASE_URL = "https://weather.atlassian.net"
DEFAULT_PROJECT_KEY = "DB"
DEFAULT_ASSIGNEES = ["Dennis Lang", "Tomas Sousa"]
DEFAULT_FROM_STATUS = "In Review"
DEFAULT_TO_STATUS = "Ready for QA"
DEFAULT_QA_ASSIGNEE = "Joao Burcio"

ROW_CHECKED_COLOR = QColor("lightgreen")

LOG_FILE_NAME = "jira-tool.log"

REQUEST_TIMEOUT = 20

# "Sprint" on weather.atlassian.net - re-derive via GET /rest/api/2/field
# (search the response for name == "Sprint") if this tool ever points at a
# different Jira site.
SPRINT_FIELD_ID = "customfield_10020"

ISSUE_FIELDS = ["summary", "status", "assignee", "fixVersions", "priority", "updated", SPRINT_FIELD_ID]

GIT_LOG_COUNT = 50
COMMIT_REF_RE = re.compile(r"db-(\d{3,4})", re.IGNORECASE)
_GIT_FIELD_SEP = "\x1f"
_GIT_RECORD_SEP = "\x1e"

COL_CHECK = 0
COL_KEY = 1
COL_SUMMARY = 2
COL_ASSIGNEE = 3
COL_STATUS = 4
COL_FIX_VERSION = 5
COL_UPDATED = 6
COL_PRIORITY = 7
COL_SPRINT = 8
COL_COMMIT = 9
HEADERS = ["", "Key", "Summary", "Assignee", "Status", "Fix Version", "Last Change", "Priority", "Sprint", "Commit"]


def _format_fix_versions(fix_versions):
    return ", ".join(v.get("name", "") for v in (fix_versions or []) if isinstance(v, dict))


def _format_sprints(sprints):
    return ", ".join(s.get("name", "") for s in (sprints or []) if isinstance(s, dict))


def _format_datetime(value):
    if not value:
        return ""
    try:
        return datetime.fromisoformat(value).strftime("%Y-%m-%d %H:%M")
    except ValueError:
        return value


def _scan_commits(repo_path, count=GIT_LOG_COUNT):
    """Scan the last `count` commits touching `repo_path` for DB-nnn(n) refs.

    Returns {"DB-123": {"hash", "date", "message"}} keyed by the first
    (most recent, since git log is newest-first) commit that mentions it.
    """
    fmt = f"%H{_GIT_FIELD_SEP}%ad{_GIT_FIELD_SEP}%B{_GIT_RECORD_SEP}"
    result = subprocess.run(
        ["git", "log", f"-n{count}", f"--pretty=format:{fmt}", "--date=iso-strict", "."],
        cwd=repo_path, capture_output=True, text=True, timeout=30,
    )
    if result.returncode != 0:
        raise RuntimeError(result.stderr.strip() or "git log failed")

    index = {}
    for chunk in result.stdout.split(_GIT_RECORD_SEP):
        chunk = chunk.strip("\n")
        if not chunk:
            continue
        parts = chunk.split(_GIT_FIELD_SEP, 2)
        if len(parts) != 3:
            continue
        commit_hash, date, message = parts
        message = message.strip()
        for match in COMMIT_REF_RE.finditer(message):
            key = f"DB-{match.group(1)}"
            index.setdefault(key, {"hash": commit_hash, "date": date, "message": message})
    return index


# ---------------------------------------------------------------------------
# Jira REST client
# ---------------------------------------------------------------------------

class JiraError(Exception):
    pass


class JiraClient:
    """Thin wrapper around the Jira Cloud REST API used by this tool."""

    def __init__(self, base_url, email, token):
        self.base_url = base_url.rstrip("/")
        self.auth = (email, token)

    def _get(self, path, params=None):
        resp = requests.get(f"{self.base_url}{path}", params=params, auth=self.auth,
                             timeout=REQUEST_TIMEOUT)
        if not resp.ok:
            raise JiraError(f"GET {path} -> {resp.status_code}: {resp.text[:300]}")
        return resp.json()

    def _post(self, path, json_body):
        resp = requests.post(f"{self.base_url}{path}", json=json_body, auth=self.auth,
                              timeout=REQUEST_TIMEOUT)
        if not resp.ok:
            raise JiraError(f"POST {path} -> {resp.status_code}: {resp.text[:300]}")
        return resp.json() if resp.content else None

    def _put(self, path, json_body):
        resp = requests.put(f"{self.base_url}{path}", json=json_body, auth=self.auth,
                             timeout=REQUEST_TIMEOUT)
        if not resp.ok:
            raise JiraError(f"PUT {path} -> {resp.status_code}: {resp.text[:300]}")

    def search_issues(self, jql, fields):
        issues = []
        next_token = None
        while True:
            params = {"jql": jql, "fields": ",".join(fields), "maxResults": 100}
            if next_token:
                params["nextPageToken"] = next_token
            data = self._get("/rest/api/2/search/jql", params=params)
            issues.extend(data.get("issues", []))
            next_token = data.get("nextPageToken")
            if not next_token or data.get("isLast", True):
                break
        return issues

    def get_transitions(self, issue_key):
        data = self._get(f"/rest/api/2/issue/{issue_key}/transitions")
        return data.get("transitions", [])

    def transition_issue(self, issue_key, transition_id):
        self._post(f"/rest/api/2/issue/{issue_key}/transitions",
                    {"transition": {"id": transition_id}})

    def find_assignable_user(self, project_key, query):
        return self._get("/rest/api/2/user/assignable/search",
                          params={"project": project_key, "query": query})

    def assign_issue(self, issue_key, account_id):
        self._put(f"/rest/api/2/issue/{issue_key}/assignee", {"accountId": account_id})

    def get_project_versions(self, project_key):
        return self._get(f"/rest/api/2/project/{project_key}/versions")

    def create_version(self, project_key, name):
        return self._post("/rest/api/2/version", {"name": name, "project": project_key})

    def set_fix_version(self, issue_key, version_id):
        self._put(f"/rest/api/2/issue/{issue_key}", {"fields": {"fixVersions": [{"id": version_id}]}})


def _resolve_assignee_account_id(client, project_key, display_name):
    users = client.find_assignable_user(project_key, display_name)
    match = next((u for u in users if u.get("displayName", "").lower() == display_name.lower()), None)
    if not match and users:
        match = users[0]
    if not match:
        raise JiraError(f"No assignable user found matching '{display_name}' in project {project_key}")
    return match["accountId"]


def _resolve_or_create_fix_version(client, project_key, name):
    versions = client.get_project_versions(project_key)
    match = next((v for v in versions if v.get("name", "").lower() == name.lower()), None)
    if match:
        return match["id"]
    return client.create_version(project_key, name)["id"]


# ---------------------------------------------------------------------------
# Credential storage - token in the OS keychain via `keyring` when available,
# otherwise a plaintext QSettings fallback (same tradeoff the existing
# jira-list.csh script already makes).
# ---------------------------------------------------------------------------

def _env_credentials():
    email = os.environ.get("JIRA_EMAIL")
    token = os.environ.get("JIRA_API_TOKEN")
    if email and token:
        return email, token
    juser = os.environ.get("JUSER")
    if juser and ":" in juser:
        email, token = juser.split(":", 1)
        return email, token
    return None


def _keyring_token(email):
    if not _HAS_KEYRING or not email:
        return None
    try:
        return keyring.get_password(SERVICE_NAME, email)
    except Exception:
        return None


def _store_token(email, token):
    if _HAS_KEYRING and email and token:
        try:
            keyring.set_password(SERVICE_NAME, email, token)
        except Exception:
            pass


class SettingsDialog(QDialog):
    def __init__(self, settings, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Jira Settings")
        self.settings = settings

        self.base_url_edit = QLineEdit(settings.value("base_url", DEFAULT_BASE_URL))
        self.email_edit = QLineEdit(settings.value("email", ""))
        self.token_edit = QLineEdit()
        self.token_edit.setEchoMode(QLineEdit.EchoMode.Password)
        self.token_edit.setPlaceholderText("leave blank to keep existing token")
        self.project_edit = QLineEdit(settings.value("project_key", DEFAULT_PROJECT_KEY))
        self.assignees_edit = QLineEdit(settings.value("assignees", ", ".join(DEFAULT_ASSIGNEES)))
        self.from_status_edit = QLineEdit(settings.value("from_status", DEFAULT_FROM_STATUS))
        self.to_status_edit = QLineEdit(settings.value("to_status", DEFAULT_TO_STATUS))
        self.repo_path_edit = QLineEdit(settings.value("repo_path", os.getcwd()))
        self.qa_assignee_edit = QLineEdit(settings.value("qa_assignee", DEFAULT_QA_ASSIGNEE))

        fields = [
            self.base_url_edit, self.email_edit, self.token_edit, self.project_edit,
            self.assignees_edit, self.from_status_edit, self.to_status_edit, self.repo_path_edit,
            self.qa_assignee_edit,
        ]
        for field in fields:
            field.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)

        form = QFormLayout()
        form.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.AllNonFixedFieldsGrow)
        form.addRow("Jira base URL", self.base_url_edit)
        form.addRow("Email", self.email_edit)
        form.addRow("API token", self.token_edit)
        form.addRow("Project key", self.project_edit)
        form.addRow("Assignees (comma-separated)", self.assignees_edit)
        form.addRow("From status", self.from_status_edit)
        form.addRow("To status", self.to_status_edit)
        form.addRow("QA assignee", self.qa_assignee_edit)
        form.addRow("Repo path (for commit scan)", self.repo_path_edit)

        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel
        )
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 16, 16, 16)
        layout.addLayout(form)
        if not _HAS_KEYRING:
            note = QLabel(
                "Note: the 'keyring' package isn't installed, so the API token\n"
                "will be stored in plain text in local app settings."
            )
            note.setStyleSheet("color: #a05a00;")
            layout.addWidget(note)
        layout.addWidget(buttons)

        # Default width 50% wider than the natural size-hint, so the fields
        # above have real room to stretch into.
        hint = self.sizeHint()
        self.resize(int(hint.width() * 1.5), hint.height())

    def save(self):
        email = self.email_edit.text().strip()
        self.settings.setValue("base_url", self.base_url_edit.text().strip() or DEFAULT_BASE_URL)
        self.settings.setValue("email", email)
        self.settings.setValue("project_key", self.project_edit.text().strip() or DEFAULT_PROJECT_KEY)
        self.settings.setValue("assignees", self.assignees_edit.text().strip())
        self.settings.setValue("from_status", self.from_status_edit.text().strip() or DEFAULT_FROM_STATUS)
        self.settings.setValue("to_status", self.to_status_edit.text().strip() or DEFAULT_TO_STATUS)
        self.settings.setValue("qa_assignee", self.qa_assignee_edit.text().strip() or DEFAULT_QA_ASSIGNEE)
        self.settings.setValue("repo_path", self.repo_path_edit.text().strip() or os.getcwd())

        token = self.token_edit.text().strip()
        if token:
            if _HAS_KEYRING:
                _store_token(email, token)
            else:
                self.settings.setValue("token", token)
        return email


def resolve_credentials(settings, parent=None, force_prompt=False):
    """Return (base_url, email, token) or None if the user cancels."""
    env = _env_credentials()
    if env and not force_prompt:
        return settings.value("base_url", DEFAULT_BASE_URL), env[0], env[1]

    email = settings.value("email", "")
    token = _keyring_token(email) if _HAS_KEYRING else settings.value("token", "")

    if force_prompt or not email or not token:
        dlg = SettingsDialog(settings, parent)
        if dlg.exec() != QDialog.DialogCode.Accepted:
            return None
        email = dlg.save()
        token = _keyring_token(email) if _HAS_KEYRING else settings.value("token", "")
        if not token:
            QMessageBox.warning(parent, "Missing token", "No API token was provided.")
            return None

    return settings.value("base_url", DEFAULT_BASE_URL), email, token


class TransitionConfirmDialog(QDialog):
    """Confirms the To QA bulk action and collects the fix version to stamp."""

    def __init__(self, keys, to_status, qa_assignee, default_fix_version, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Confirm Transition to QA")

        self.fix_version_edit = QLineEdit(default_fix_version)
        self.fix_version_edit.setPlaceholderText("e.g. Red - 0.15.7")
        self.fix_version_edit.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)

        form = QFormLayout()
        form.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.AllNonFixedFieldsGrow)
        form.addRow("Fix version", self.fix_version_edit)

        details = QLabel(
            f"Transition {len(keys)} ticket(s) to '{to_status}' and assign to {qa_assignee}:\n\n"
            + "\n".join(keys)
        )
        details.setWordWrap(True)

        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel
        )
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 16, 16, 16)
        layout.addLayout(form)
        layout.addWidget(details)
        layout.addWidget(buttons)

        hint = self.sizeHint()
        self.resize(int(hint.width() * 1.3), hint.height())

    def fix_version(self):
        return self.fix_version_edit.text().strip()


# ---------------------------------------------------------------------------
# Background worker - keeps Jira network calls off the UI thread.
# ---------------------------------------------------------------------------

class Worker(QThread):
    result_ready = pyqtSignal(object)
    error = pyqtSignal(str)

    def __init__(self, fn, *args, **kwargs):
        super().__init__()
        self._fn = fn
        self._args = args
        self._kwargs = kwargs

    def run(self):
        try:
            result = self._fn(*self._args, **self._kwargs)
        except Exception as exc:
            self.error.emit(str(exc))
            return
        self.result_ready.emit(result)


# ---------------------------------------------------------------------------
# Header with an embedded "select all" checkbox.
# ---------------------------------------------------------------------------

class CheckBoxHeader(QHeaderView):
    """Horizontal header overlaying a real QCheckBox on one section."""

    toggled = pyqtSignal(bool)

    def __init__(self, column, parent=None):
        super().__init__(Qt.Orientation.Horizontal, parent)
        self._column = column
        self.setSectionsClickable(True)
        self._checkbox = QCheckBox(self)
        self._checkbox.stateChanged.connect(lambda state: self.toggled.emit(state != 0))
        self.sectionResized.connect(self._reposition)
        self._checkbox.show()

    def setChecked(self, checked):
        self._checkbox.blockSignals(True)
        self._checkbox.setChecked(checked)
        self._checkbox.blockSignals(False)

    def _reposition(self, *_args):
        x = self.sectionViewportPosition(self._column)
        width = self.sectionSize(self._column)
        size = self._checkbox.sizeHint()
        self._checkbox.move(x + (width - size.width()) // 2, (self.height() - size.height()) // 2)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._reposition()

    def showEvent(self, event):
        super().showEvent(event)
        self._reposition()


# ---------------------------------------------------------------------------
# Main window
# ---------------------------------------------------------------------------

class MainWindow(QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle(f"Jira Review -> QA Tool {VERSION}")
        self.resize(900, 500)

        self.settings = QSettings(ORG, APP)
        geometry = self.settings.value("window_geometry")
        if geometry:
            self.restoreGeometry(geometry)

        self.client = None
        self._worker = None
        self._git_worker = None
        self._commit_index = {}

        central = QWidget()
        layout = QVBoxLayout(central)

        top_bar = QHBoxLayout()
        self.refresh_btn = QPushButton("Refresh")
        self.refresh_btn.clicked.connect(self.refresh)
        self.settings_btn = QPushButton("Settings…")
        self.settings_btn.clicked.connect(self.open_settings)
        self.info_label = QLabel("")
        top_bar.addWidget(self.refresh_btn)
        top_bar.addWidget(self.settings_btn)
        top_bar.addStretch()
        top_bar.addWidget(self.info_label)
        layout.addLayout(top_bar)

        self.table = QTableWidget(0, len(HEADERS))
        self.table.setHorizontalHeaderLabels(HEADERS)
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.NoSelection)
        self.table.verticalHeader().setVisible(False)
        self.table.cellDoubleClicked.connect(self._on_cell_double_clicked)
        self.table.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.table.customContextMenuRequested.connect(self._on_table_context_menu)

        self.header_checkbox = CheckBoxHeader(COL_CHECK, self.table)
        self.table.setHorizontalHeader(self.header_checkbox)
        self.header_checkbox.toggled.connect(self._on_toggle_all)

        hh = self.table.horizontalHeader()
        hh.setSectionResizeMode(COL_CHECK, QHeaderView.ResizeMode.Fixed)
        self.table.setColumnWidth(COL_CHECK, 32)
        hh.setSectionResizeMode(COL_KEY, QHeaderView.ResizeMode.ResizeToContents)
        hh.setSectionResizeMode(COL_SUMMARY, QHeaderView.ResizeMode.Stretch)
        hh.setSectionResizeMode(COL_ASSIGNEE, QHeaderView.ResizeMode.ResizeToContents)
        hh.setSectionResizeMode(COL_STATUS, QHeaderView.ResizeMode.ResizeToContents)
        hh.setSectionResizeMode(COL_FIX_VERSION, QHeaderView.ResizeMode.ResizeToContents)
        hh.setSectionResizeMode(COL_UPDATED, QHeaderView.ResizeMode.ResizeToContents)
        hh.setSectionResizeMode(COL_PRIORITY, QHeaderView.ResizeMode.ResizeToContents)
        hh.setSectionResizeMode(COL_SPRINT, QHeaderView.ResizeMode.ResizeToContents)
        hh.setSectionResizeMode(COL_COMMIT, QHeaderView.ResizeMode.ResizeToContents)
        self.table.setSortingEnabled(True)

        layout.addWidget(self.table)

        bottom_bar = QHBoxLayout()
        self.selected_label = QLabel("Selected: 0")
        self.to_qa_btn = QPushButton("To QA →")
        self.to_qa_btn.setEnabled(False)
        self.to_qa_btn.clicked.connect(self.transition_selected)
        bottom_bar.addWidget(self.selected_label)
        bottom_bar.addStretch()
        bottom_bar.addWidget(self.to_qa_btn)
        layout.addLayout(bottom_bar)

        self.setCentralWidget(central)
        self.setStatusBar(QStatusBar())

        QTimer.singleShot(0, self.refresh)

    def closeEvent(self, event):
        self.settings.setValue("window_geometry", self.saveGeometry())
        super().closeEvent(event)

    # -- credentials / settings -------------------------------------------

    def _ensure_client(self, force_prompt=False):
        creds = resolve_credentials(self.settings, self, force_prompt=force_prompt)
        if not creds:
            return None
        base_url, email, token = creds
        self.client = JiraClient(base_url, email, token)
        return self.client

    def open_settings(self):
        self._ensure_client(force_prompt=True)

    # -- loading tickets ----------------------------------------------------

    def refresh(self):
        if self.client is None and self._ensure_client() is None:
            return

        project_key = self.settings.value("project_key", DEFAULT_PROJECT_KEY)
        from_status = self.settings.value("from_status", DEFAULT_FROM_STATUS)
        assignees_raw = self.settings.value("assignees", ", ".join(DEFAULT_ASSIGNEES))
        assignees = [a.strip() for a in assignees_raw.split(",") if a.strip()]

        jql = f'project = "{project_key}" AND status = "{from_status}"'

        self.refresh_btn.setEnabled(False)
        self.to_qa_btn.setEnabled(False)
        self.statusBar().showMessage(f"Loading {project_key} tickets in '{from_status}'…")

        self._worker = Worker(self.client.search_issues, jql, ISSUE_FIELDS)
        self._worker.result_ready.connect(lambda issues: self._on_issues_loaded(issues, assignees))
        self._worker.error.connect(self._on_worker_failed)
        self._worker.start()

        self._start_git_scan()

    def _start_git_scan(self):
        repo_path = self.settings.value("repo_path", os.getcwd())
        self._git_worker = Worker(_scan_commits, repo_path)
        self._git_worker.result_ready.connect(self._on_commits_scanned)
        self._git_worker.error.connect(self._on_git_scan_failed)
        self._git_worker.start()

    def _on_commits_scanned(self, commit_index):
        self._commit_index = commit_index
        self._apply_commit_column()

    def _on_git_scan_failed(self, message):
        self.statusBar().showMessage(f"git log scan failed: {message}", 8000)

    def _apply_commit_column(self):
        was_sorting = self.table.isSortingEnabled()
        self.table.setSortingEnabled(False)
        for row in range(self.table.rowCount()):
            key_item = self.table.item(row, COL_KEY)
            commit = self._commit_index.get(key_item.text().upper()) if key_item else None
            item = QTableWidgetItem(_format_datetime(commit["date"]) if commit else "")
            if commit:
                item.setData(Qt.ItemDataRole.UserRole, commit)
            self.table.setItem(row, COL_COMMIT, item)
        self.table.setSortingEnabled(was_sorting)

    def _find_row_by_key(self, key):
        for row in range(self.table.rowCount()):
            item = self.table.item(row, COL_KEY)
            if item and item.text() == key:
                return row
        return -1

    def _on_issues_loaded(self, issues, assignees):
        self.refresh_btn.setEnabled(True)
        wanted = {a.lower() for a in assignees}
        filtered = []
        for issue in issues:
            assignee = issue["fields"].get("assignee") or {}
            name = assignee.get("displayName", "")
            if not wanted or name.lower() in wanted:
                filtered.append(issue)
        self._populate_table(filtered)
        self.statusBar().showMessage(f"Loaded {len(filtered)} ticket(s).", 5000)

    def _on_worker_failed(self, message):
        self.refresh_btn.setEnabled(True)
        self.statusBar().clearMessage()
        QMessageBox.critical(self, "Jira request failed", message)

    def _populate_table(self, issues):
        self.table.setSortingEnabled(False)
        self.table.setRowCount(0)
        self.table.setRowCount(len(issues))

        for row, issue in enumerate(issues):
            fields = issue["fields"]

            checkbox = QCheckBox()
            checkbox.stateChanged.connect(self._on_row_checkbox_changed)
            holder = QWidget()
            hl = QHBoxLayout(holder)
            hl.setContentsMargins(0, 0, 0, 0)
            hl.setAlignment(Qt.AlignmentFlag.AlignCenter)
            hl.addWidget(checkbox)
            self.table.setCellWidget(row, COL_CHECK, holder)

            key_item = QTableWidgetItem(issue["key"])
            key_item.setData(Qt.ItemDataRole.UserRole, f"{self.client.base_url}/browse/{issue['key']}")
            self.table.setItem(row, COL_KEY, key_item)
            self.table.setItem(row, COL_SUMMARY, QTableWidgetItem(fields.get("summary", "")))
            assignee = fields.get("assignee") or {}
            self.table.setItem(row, COL_ASSIGNEE, QTableWidgetItem(assignee.get("displayName", "")))
            status = fields.get("status") or {}
            self.table.setItem(row, COL_STATUS, QTableWidgetItem(status.get("name", "")))
            self.table.setItem(row, COL_FIX_VERSION, QTableWidgetItem(_format_fix_versions(fields.get("fixVersions"))))
            self.table.setItem(row, COL_UPDATED, QTableWidgetItem(_format_datetime(fields.get("updated"))))
            priority = fields.get("priority") or {}
            self.table.setItem(row, COL_PRIORITY, QTableWidgetItem(priority.get("name", "")))
            self.table.setItem(row, COL_SPRINT, QTableWidgetItem(_format_sprints(fields.get(SPRINT_FIELD_ID))))

        self.table.setSortingEnabled(True)
        self._apply_commit_column()
        self.header_checkbox.setChecked(False)
        self._update_selection_count()

    def _on_cell_double_clicked(self, row, column):
        if column == COL_KEY:
            self._open_row_in_browser(row)

    def _on_table_context_menu(self, pos):
        row = self.table.rowAt(pos.y())
        if row < 0 or self.table.item(row, COL_KEY) is None:
            return
        menu = QMenu(self.table)
        menu.addAction("Open in Browser", lambda: self._open_row_in_browser(row))

        commit_item = self.table.item(row, COL_COMMIT)
        commit = commit_item.data(Qt.ItemDataRole.UserRole) if commit_item else None
        if commit:
            menu.addAction("Show Commit Message", lambda: self._show_commit_message(row, commit))

        menu.exec(self.table.viewport().mapToGlobal(pos))

    def _open_row_in_browser(self, row):
        item = self.table.item(row, COL_KEY)
        if item:
            QDesktopServices.openUrl(QUrl(item.data(Qt.ItemDataRole.UserRole)))

    def _show_commit_message(self, row, commit):
        key_item = self.table.item(row, COL_KEY)
        key = key_item.text() if key_item else ""
        QMessageBox.information(
            self, f"Commit for {key}",
            f"{commit['hash'][:10]}  {_format_datetime(commit['date'])}\n\n{commit['message']}",
        )

    # -- checkbox selection ---------------------------------------------

    def _row_checkbox(self, row):
        holder = self.table.cellWidget(row, COL_CHECK)
        return holder.findChild(QCheckBox) if holder else None

    def _row_for_checkbox(self, checkbox):
        for row in range(self.table.rowCount()):
            if self._row_checkbox(row) is checkbox:
                return row
        return -1

    def _set_row_highlight(self, row, checked):
        brush = QBrush(ROW_CHECKED_COLOR) if checked else QBrush()
        for col in range(COL_KEY, self.table.columnCount()):
            item = self.table.item(row, col)
            if item:
                item.setBackground(brush)
        holder = self.table.cellWidget(row, COL_CHECK)
        if holder:
            holder.setStyleSheet(f"background-color: {ROW_CHECKED_COLOR.name()};" if checked else "")

    def _on_row_checkbox_changed(self, state):
        row = self._row_for_checkbox(self.sender())
        if row >= 0:
            self._set_row_highlight(row, state != 0)

        self._update_selection_count()
        row_count = self.table.rowCount()
        all_checked = row_count > 0 and all(
            self._row_checkbox(r) and self._row_checkbox(r).isChecked() for r in range(row_count)
        )
        self.header_checkbox.setChecked(all_checked)

    def _on_toggle_all(self, checked):
        for r in range(self.table.rowCount()):
            cb = self._row_checkbox(r)
            if cb and cb.isEnabled():
                cb.blockSignals(True)
                cb.setChecked(checked)
                cb.blockSignals(False)
                self._set_row_highlight(r, checked)
        self._update_selection_count()

    def _checked_rows(self):
        return [r for r in range(self.table.rowCount())
                if self._row_checkbox(r) and self._row_checkbox(r).isChecked()]

    def _update_selection_count(self):
        checked_rows = self._checked_rows()
        self.selected_label.setText(f"Selected: {len(checked_rows)} of {self.table.rowCount()}")
        self.to_qa_btn.setEnabled(bool(checked_rows))

    # -- transition to QA ------------------------------------------------

    def transition_selected(self):
        rows = self._checked_rows()
        if not rows:
            return

        to_status = self.settings.value("to_status", DEFAULT_TO_STATUS)
        qa_assignee = self.settings.value("qa_assignee", DEFAULT_QA_ASSIGNEE)
        keys = [self.table.item(r, COL_KEY).text() for r in rows]

        dlg = TransitionConfirmDialog(
            keys, to_status, qa_assignee, self.settings.value("last_fix_version", ""), self
        )
        if dlg.exec() != QDialog.DialogCode.Accepted:
            return
        fix_version = dlg.fix_version()
        if not fix_version:
            QMessageBox.warning(self, "Fix version required", "Enter a fix version before continuing.")
            return
        self.settings.setValue("last_fix_version", fix_version)

        project_key = self.settings.value("project_key", DEFAULT_PROJECT_KEY)

        self.to_qa_btn.setEnabled(False)
        self.refresh_btn.setEnabled(False)
        self.statusBar().showMessage(f"Transitioning {len(keys)} ticket(s)…")

        self._worker = Worker(self._transition_many, keys, to_status, project_key, qa_assignee, fix_version)
        self._worker.result_ready.connect(
            lambda results: self._on_transition_done(keys, to_status, qa_assignee, fix_version, results)
        )
        self._worker.error.connect(self._on_worker_failed)
        self._worker.start()

    def _transition_many(self, keys, to_status, project_key, qa_assignee, fix_version):
        account_id = _resolve_assignee_account_id(self.client, project_key, qa_assignee)
        version_id = _resolve_or_create_fix_version(self.client, project_key, fix_version)

        results = {}
        for key in keys:
            try:
                self.client.assign_issue(key, account_id)
                self.client.set_fix_version(key, version_id)

                transitions = self.client.get_transitions(key)
                match = next(
                    (t for t in transitions if t.get("to", {}).get("name", "").lower() == to_status.lower()),
                    None,
                )
                if not match:
                    results[key] = f"no transition to '{to_status}' found"
                    continue
                self.client.transition_issue(key, match["id"])
                results[key] = None
            except JiraError as exc:
                results[key] = str(exc)
        return results

    def _log_transition_results(self, to_status, qa_assignee, fix_version, keys, results):
        log_path = os.path.join(self.settings.value("repo_path", os.getcwd()), LOG_FILE_NAME)
        lines = [f"==== {datetime.now().strftime('%Y-%m-%d %H:%M:%S')} ===="]
        lines.append(f"Transition to '{to_status}', assignee '{qa_assignee}', fix version '{fix_version}'")
        now = datetime.now()
        changed = f"{now.strftime('%b')} {now.day}, {now.year}"
        for key in keys:
            error = results.get(key)
            lines.append(f"  {key}: FAILED - {error}" if error else f"  {key}, {fix_version}, {changed}")
        lines.append("")
        try:
            with open(log_path, "a", encoding="utf-8") as f:
                f.write("\n".join(lines) + "\n")
        except OSError as exc:
            self.statusBar().showMessage(f"Could not write {log_path}: {exc}", 8000)

    def _on_transition_done(self, keys, to_status, qa_assignee, fix_version, results):
        self.refresh_btn.setEnabled(True)
        self._log_transition_results(to_status, qa_assignee, fix_version, keys, results)
        succeeded, failed = [], []

        for key in keys:
            error = results.get(key)
            if error:
                failed.append(f"{key}: {error}")
                continue
            succeeded.append(key)
            row = self._find_row_by_key(key)
            if row < 0:
                continue
            self.table.setItem(row, COL_STATUS, QTableWidgetItem(to_status))
            self.table.setItem(row, COL_ASSIGNEE, QTableWidgetItem(qa_assignee))
            self.table.setItem(row, COL_FIX_VERSION, QTableWidgetItem(fix_version))
            cb = self._row_checkbox(row)
            if cb:
                cb.blockSignals(True)
                cb.setChecked(False)
                cb.setEnabled(False)
                cb.blockSignals(False)
            self._set_row_highlight(row, False)

        self._update_selection_count()
        self.statusBar().showMessage(f"{len(succeeded)} transitioned, {len(failed)} failed.", 8000)

        summary = (
            f"Transitioned to '{to_status}', assigned to {qa_assignee}, "
            f"fix version '{fix_version}': {len(succeeded)}\n" + "\n".join(succeeded)
        )
        if failed:
            summary += "\n\nFailed:\n" + "\n".join(failed)
        QMessageBox.information(self, "Transition results", summary)


def main():
    app = QApplication(sys.argv)
    QApplication.setOrganizationName(ORG)
    QApplication.setApplicationName(APP)
    win = MainWindow()
    win.show()
    sys.exit(app.exec())


if __name__ == "__main__":
    main()
