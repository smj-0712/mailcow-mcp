"""confirm=true is checked before anything runs, and refusals are audited.

Fake Mailcow API and mocked IMAP only.
"""

from __future__ import annotations

import contextlib
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from mcp_mailcow import user_tools
from mcp_mailcow.audit import AuditLogger
from mcp_mailcow.config import HttpConfig, UserConfig
from mcp_mailcow.exceptions import ConfirmationRequired
from mcp_mailcow.http_app import create_app
from mcp_mailcow.server import build_server

from .test_all_mode import (  # noqa: F401  (fixtures)
    MB_A,
    TOKEN,
    FakeMailcow,
    TestClient,
    _audit,
    _call,
    _client,
    all_env,
    audit_log,
    fake,
)


class FakeIMAP:
    def __init__(self) -> None:
        self.ops: list[str] = []
        self.logins = 0

    def select_folder(self, folder: str, readonly: bool = False) -> None:
        pass

    def move(self, uids: list[int], dest: str) -> None:
        self.ops.append(f"move:{dest}")

    def delete_messages(self, uids: list[int]) -> None:
        self.ops.append("delete")

    def expunge(self) -> None:
        self.ops.append("expunge")


@pytest.fixture
def imap(monkeypatch: pytest.MonkeyPatch) -> FakeIMAP:
    client = FakeIMAP()

    @contextlib.contextmanager
    def session(config: Any) -> Iterator[FakeIMAP]:
        client.logins += 1
        yield client

    monkeypatch.setattr(user_tools, "imap_session", session)
    return client


def _adds(fake: FakeMailcow) -> int:
    return sum(1 for op, _ in fake.ops if op == "add")


REFUSED = [
    ("delete_folder", {"name": "X", "confirm": False}),
    ("empty_folder", {"folder": "X", "confirm": False}),
    ("delete_message", {"uid": 1, "purge": True, "confirm": False}),
    ("delete_message", {"uid": 1, "purge": True}),
]


@pytest.mark.parametrize(("name", "args"), REFUSED)
def test_all_mode_refuses_before_lease(
    all_env: pytest.MonkeyPatch, fake: FakeMailcow, imap: FakeIMAP, audit_log: Path,
    name: str, args: dict[str, Any],
) -> None:
    with _client(write=True) as c:
        text = _call(c, name, {"mailbox": MB_A, **args})
        assert _adds(fake) == 0
    assert "requires confirm=true" in text
    assert imap.logins == 0
    [entry] = _audit(audit_log)
    assert (entry["action"], entry["result"]) == (name, "denied")
    assert (entry["mode"], entry["kind"], entry["mailbox"]) == ("all", "user", MB_A)


@pytest.mark.parametrize(
    ("args", "ops"),
    [
        ({"uid": 1, "purge": True, "confirm": True}, ["delete", "expunge"]),
        ({"uid": 1}, ["move:Trash"]),
    ],
)
def test_all_mode_delete_message_allowed(
    all_env: pytest.MonkeyPatch, fake: FakeMailcow, imap: FakeIMAP,
    args: dict[str, Any], ops: list[str],
) -> None:
    with _client(write=True) as c:
        _call(c, "delete_message", {"mailbox": MB_A, **args})
    assert imap.ops == ops


def test_admin_tool_refusal_is_audited_and_masked(
    all_env: pytest.MonkeyPatch, fake: FakeMailcow, audit_log: Path
) -> None:
    all_env.setenv("MCP_MAILCOW_ALLOW_SENSITIVE_TOOLS", "true")
    with _client(write=True) as c:
        _call(c, "mailbox_delete", {"email": MB_A, "confirm": False})
        _call(c, "mailbox_set_password",
              {"email": MB_A, "password": "Very-Secret-Pw1", "confirm": False})
    # The fake has no delete/edit mailbox routes: an API call would not be a refusal.
    entries = _audit(audit_log)
    assert [(e["action"], e["result"]) for e in entries] == [
        ("mailbox_delete", "denied"),
        ("mailbox_set_password", "denied"),
    ]
    assert entries[1]["params"]["password"] == "***"
    assert "Very-Secret-Pw1" not in audit_log.read_text(encoding="utf-8")


def test_user_mode_purge_needs_confirm(
    all_env: pytest.MonkeyPatch, imap: FakeIMAP, audit_log: Path
) -> None:
    all_env.setenv("MAILCOW_HOST", "mail.example.test")
    all_env.setenv("MAILCOW_MAIL_USER", MB_A)
    all_env.setenv("MAILCOW_MAIL_PASS", "dummy-password")
    built = build_server("user", enable_write_tools=True)
    cfg = HttpConfig(host="127.0.0.1", port=0, auth_token=TOKEN)
    with TestClient(create_app(built, cfg)) as c:
        assert "requires confirm=true" in _call(c, "delete_message", {"uid": 1, "purge": True})
        assert imap.logins == 0
        _call(c, "delete_message", {"uid": 1, "purge": True, "confirm": True})
    assert imap.ops == ["delete", "expunge"]
    assert [e["result"] for e in _audit(audit_log)] == ["denied", "ok"]


async def test_delete_message_handler_checks_confirm(imap: FakeIMAP, tmp_path: Path) -> None:
    ctx = user_tools.UserContext(
        config=UserConfig(host="h", mail_user=MB_A, mail_pass="x"),
        audit=AuditLogger(tmp_path / "audit.log"),
    )
    with pytest.raises(ConfirmationRequired):
        await user_tools.delete_message(ctx)({"uid": 1, "purge": True})
    assert imap.logins == 0
