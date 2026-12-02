"""AI organization: URLs, rules, inventory, credentials, and a fake gateway."""

from __future__ import annotations

import json
import os
import sqlite3
import threading
from collections.abc import Iterator
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from file_analyzer.core.actions.executor import execute
from file_analyzer.core.actions.models import OpType
from file_analyzer.core.actions.undo import undo_plan
from file_analyzer.core.organize.errors import redact
from file_analyzer.core.organize.gateway import (
    GatewayConfig,
    GatewayError,
    chat_completions_url,
    post_chat,
)
from file_analyzer.core.organize.inventory import FOLDER_LIMIT, build_inventory, format_inventory
from file_analyzer.core.organize.plan import build_organize_plan
from file_analyzer.core.organize.propose import propose
from file_analyzer.core.organize.rules import (
    OrganizeRule,
    apply_rules,
    destination_allowed,
    parse_proposal,
)
from file_analyzer.core.platform.credentials import (
    AI_GATEWAY_TARGET,
    MemoryCredentialStore,
    store_secret,
)


def _stamp(year: int, month: int, day: int) -> float:
    return datetime(year, month, day, 12, 0, 0).timestamp()


def _touch(path: Path, year: int, month: int, day: int, payload: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(payload)
    when = _stamp(year, month, day)
    os.utime(path, (when, when))


@pytest.mark.parametrize(
    ("base", "expected"),
    [
        ("https://api.openai.com", "https://api.openai.com/v1/chat/completions"),
        ("https://api.openai.com/", "https://api.openai.com/v1/chat/completions"),
        ("https://api.openai.com/v1", "https://api.openai.com/v1/chat/completions"),
        ("https://api.openai.com/v1/", "https://api.openai.com/v1/chat/completions"),
        (
            "https://example.com/v1/chat/completions",
            "https://example.com/v1/chat/completions",
        ),
        (
            "https://example.com/v1/chat/completions/",
            "https://example.com/v1/chat/completions",
        ),
        (
            "http://127.0.0.1:9/gateway/v1/",
            "http://127.0.0.1:9/gateway/v1/chat/completions",
        ),
    ],
)
def test_chat_completions_url(base: str, expected: str) -> None:
    assert chat_completions_url(base) == expected


def test_config_repr_omits_key() -> None:
    config = GatewayConfig("https://example.test/v1", "sk-hidden", "gpt-4.1-mini")
    assert "sk-hidden" not in repr(config)


def test_rules_substitute_tokens_and_extension_case(tmp_path: Path) -> None:
    root = tmp_path / "box"
    _touch(root / "Photo.JPG", 2020, 3, 15, b"pic")
    rules = (OrganizeRule(("JpG",), "{year}/{month}/{ext}/{stem}", "photos"),)
    applied = apply_rules(str(root), rules)
    assert applied.collisions == ()
    assert len(applied.moves) == 1
    move = applied.moves[0]
    assert move.folder == "2020/03/jpg/Photo"
    assert os.path.basename(move.dst) == "Photo.JPG"


def test_rules_skip_file_already_in_place(tmp_path: Path) -> None:
    root = tmp_path / "box"
    _touch(root / "2020" / "jpg" / "Photo.JPG", 2020, 3, 15, b"pic")
    applied = apply_rules(str(root), (OrganizeRule(("jpg",), "{year}/{ext}", "photos"),))
    assert applied.moves == ()
    assert applied.skipped_in_place == 1


def test_rules_reject_parent_and_drive_destinations(tmp_path: Path) -> None:
    assert destination_allowed("{year}/{ext}")
    assert not destination_allowed("../out")
    assert not destination_allowed("{year}/../../{ext}")
    assert not destination_allowed("C:/Temp")
    assert not destination_allowed("D:files")
    assert not destination_allowed(r"D:\Temp")
    root = tmp_path / "box"
    _touch(root / "note.txt", 2020, 1, 2, b"n")
    applied = apply_rules(
        str(root),
        (
            OrganizeRule(("txt",), "../out", "no"),
            OrganizeRule(("txt",), "C:/Temp", "no"),
            OrganizeRule(("txt",), "D:files", "no"),
        ),
    )
    assert applied.moves == ()
    proposal = parse_proposal(
        json.dumps(
            {
                "summary": "ignored",
                "rules": [
                    {"extensions": ["txt"], "destination": "../out", "reason": "bad"},
                    {"extensions": [".TXT"], "destination": "{year}/{ext}", "reason": "ok"},
                ],
            }
        )
    )
    assert [rule.destination for rule in proposal.rules] == ["{year}/{ext}"]
    assert proposal.rules[0].extensions == ("txt",)
    assert len(proposal.rejected) == 1


def test_rules_report_collisions(tmp_path: Path) -> None:
    root = tmp_path / "box"
    _touch(root / "a" / "note.txt", 2022, 1, 1, b"a")
    _touch(root / "b" / "note.txt", 2022, 1, 1, b"b")
    applied = apply_rules(str(root), (OrganizeRule(("txt",), "Box", "together"),))
    assert applied.moves == ()
    assert len(applied.collisions) == 1
    assert {os.path.basename(path) for path in applied.collisions[0].sources} == {"note.txt"}


def test_rules_skip_protected_paths(tmp_path: Path) -> None:
    root = tmp_path / "box"
    _touch(root / "note.txt", 2022, 5, 1, b"a")
    _touch(root / "secret" / "note.txt", 2022, 5, 1, b"b")
    _touch(root / "open" / "show.txt", 2022, 5, 1, b"c")
    _touch(root / "open" / "secret" / "hidden.txt", 2022, 5, 1, b"d")
    protected = (str(root / "secret"), str(root / "open" / "secret"))
    applied = apply_rules(
        str(root),
        (OrganizeRule(("txt",), "sorted", "box"),),
        protected_paths=protected,
    )
    names = {os.path.basename(move.src) for move in applied.moves}
    assert names == {"note.txt", "show.txt"}
    assert all("secret" not in Path(move.src).parts for move in applied.moves)
    parked = apply_rules(
        str(root),
        (OrganizeRule(("txt",), "secret", "no"),),
        protected_paths=(str(root / "secret"),),
    )
    assert parked.moves == ()
    assert parked.skipped_protected >= 1


def test_symlink_is_not_followed(tmp_path: Path) -> None:
    root = tmp_path / "box"
    outside = tmp_path / "outside.txt"
    outside.write_text("OUTSIDE-SECRET", encoding="utf-8")
    _touch(root / "keep.txt", 2021, 1, 1, b"in")
    link = root / "link.txt"
    try:
        link.symlink_to(outside)
    except OSError:
        pytest.skip("symlinks are not available")
    applied = apply_rules(str(root), (OrganizeRule(("txt",), "sorted", "box"),))
    assert [os.path.basename(move.src) for move in applied.moves] == ["keep.txt"]
    text = format_inventory(build_inventory(str(root)))
    assert "OUTSIDE-SECRET" not in text


def test_inventory_caps_folders_and_skips_contents(tmp_path: Path) -> None:
    root = tmp_path / "root"
    root.mkdir()
    (root / "notes.txt").write_text("SECRET-CONTENT-xyz", encoding="utf-8")
    for index in range(FOLDER_LIMIT + 10):
        folder = root / f"dir{index:03d}"
        folder.mkdir()
        (folder / "a.txt").write_text("plain", encoding="utf-8")
    nested = root / "dir000" / "sub"
    nested.mkdir()
    (nested / "b.txt").write_text("SECRET-NESTED", encoding="utf-8")
    inventory = build_inventory(str(root))
    children = [folder for folder in inventory.folders if folder.name != "."]
    assert len(children) == FOLDER_LIMIT
    assert inventory.omitted_folders == 10
    dir000 = next(folder for folder in children if folder.name == "dir000")
    assert dir000.file_count == 2
    text = format_inventory(inventory)
    assert "10 immediate folders were omitted from this inventory." in text
    assert "notes.txt" in text
    assert "SECRET-CONTENT-xyz" not in text
    assert "SECRET-NESTED" not in text
    assert "dir149" in text
    assert "dir150" not in text


def test_memory_credential_store_save_load_delete() -> None:
    store = MemoryCredentialStore()
    assert store.load(AI_GATEWAY_TARGET) is None
    store.save(AI_GATEWAY_TARGET, "abc")
    assert store.load(AI_GATEWAY_TARGET) == "abc"
    store.delete(AI_GATEWAY_TARGET)
    assert store.load(AI_GATEWAY_TARGET) is None
    store.save(AI_GATEWAY_TARGET, "abc")
    store_secret(store, AI_GATEWAY_TARGET, "")
    assert store.load(AI_GATEWAY_TARGET) is None


def test_move_plan_undo_restores_files(tmp_path: Path) -> None:
    root = tmp_path / "photos"
    older = root / "Photo.jpg"
    newer = root / "2020" / "jpg" / "Photo.jpg"
    _touch(older, 2020, 3, 15, b"aaa")
    _touch(newer, 2021, 8, 15, b"bbb")
    applied = apply_rules(str(root), (OrganizeRule(("jpg",), "{year}/{ext}", "by year"),))
    assert [move.folder for move in applied.moves] == ["2021/jpg", "2020/jpg"]
    plan = build_organize_plan(applied.moves, plan_id="organize-undo")
    assert [op.op for op in plan.ops] == [OpType.MOVE, OpType.MOVE]
    assert plan.ops[0].dst is not None and plan.ops[0].expected_hash
    conn = sqlite3.connect(tmp_path / "plan.db")
    logs = str(tmp_path / "logs")
    result = execute(conn, plan, logs_dir=logs)
    assert result.status == "completed"
    assert result.completed == 2
    assert Path(applied.moves[0].dst).read_bytes() == b"bbb"
    assert Path(applied.moves[1].dst).read_bytes() == b"aaa"
    assert not older.exists()
    undone = undo_plan(conn, plan.plan_id, logs_dir=logs)
    assert undone.status == "undone"
    assert older.read_bytes() == b"aaa"
    assert newer.read_bytes() == b"bbb"
    assert not Path(applied.moves[0].dst).exists()


class _Gateway(BaseHTTPRequestHandler):
    status = 200
    body = b""
    redirect: str | None = None
    seen: list[dict[str, object]] = []

    def do_POST(self) -> None:  # noqa: N802
        length = int(self.headers.get("Content-Length", "0"))
        raw = self.rfile.read(length)
        self.seen.append(
            {"path": self.path, "auth": self.headers.get("Authorization"), "body": raw}
        )
        if self.redirect and self.path.endswith("/chat/completions"):
            self.send_response(302)
            self.send_header("Location", self.redirect)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        self.send_response(self.status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(self.body)))
        self.end_headers()
        self.wfile.write(self.body)

    def log_message(self, format: str, *args: object) -> None:  # noqa: A003
        return


@pytest.fixture
def gateway() -> Iterator[type[_Gateway]]:
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Gateway)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    host, port = server.server_address
    _Gateway.host = f"http://{host}:{port}/v1"  # type: ignore[attr-defined]
    try:
        yield _Gateway
    finally:
        server.shutdown()
        server.server_close()


def test_gateway_sends_model_and_hides_key_on_401(gateway: type[_Gateway]) -> None:
    secret = "sk-test-secret-value"
    gateway.seen = []
    gateway.status = 401
    gateway.redirect = None
    gateway.body = json.dumps({"error": secret}).encode()
    config = GatewayConfig(gateway.host, secret, "gpt-test")  # type: ignore[attr-defined]
    with pytest.raises(GatewayError) as caught:
        post_chat(
            url=config.url,
            api_key=config.api_key,
            payload={
                "model": config.model,
                "temperature": 0,
                "response_format": {"type": "json_object"},
                "messages": [{"role": "user", "content": "inventory"}],
            },
            timeout=5,
        )
    message = str(caught.value)
    assert secret not in message
    assert secret not in repr(caught.value)
    assert "401" in message
    assert "[redacted]" in message
    assert redact(secret, secret) == "[redacted]"
    assert len(gateway.seen) == 1
    seen = gateway.seen[0]
    assert seen["path"] == "/v1/chat/completions"
    assert seen["auth"] == f"Bearer {secret}"
    body = seen["body"]
    assert isinstance(body, bytes)
    parsed = json.loads(body)
    assert parsed["model"] == "gpt-test"
    assert parsed["temperature"] == 0
    assert parsed["response_format"] == {"type": "json_object"}
    assert secret.encode() not in body


def test_redirect_does_not_forward_the_key(gateway: type[_Gateway]) -> None:
    secret = "sk-redirect-secret"
    gateway.seen = []
    gateway.redirect = "/collect"
    gateway.status = 200
    gateway.body = b"{}"
    with pytest.raises(GatewayError) as caught:
        post_chat(
            url=gateway.host,  # type: ignore[attr-defined]
            api_key=secret,
            payload={"model": "m", "messages": []},
            timeout=5,
        )
    assert secret not in str(caught.value)
    assert [item["path"] for item in gateway.seen] == ["/v1/chat/completions"]


def test_propose_uses_fake_gateway(gateway: type[_Gateway], tmp_path: Path) -> None:
    secret = "sk-propose"
    content = json.dumps(
        {
            "summary": "Group photos by year",
            "rules": [
                {
                    "extensions": ["jpg"],
                    "destination": "{year}/{ext}",
                    "reason": "photos",
                }
            ],
        }
    )
    gateway.seen = []
    gateway.redirect = None
    gateway.status = 200
    gateway.body = json.dumps({"choices": [{"message": {"content": content}}]}).encode()
    root = tmp_path / "pics"
    _touch(root / "Photo.JPG", 2019, 4, 1, b"p")
    preview = propose(
        str(root),
        GatewayConfig(gateway.host, secret, "gpt-4.1-mini"),  # type: ignore[attr-defined]
        timeout=5,
    )
    assert preview.summary == "Group photos by year"
    assert len(preview.moves) == 1
    assert preview.moves[0].folder == "2019/jpg"
    assert preview.counts == (("2019/jpg", 1),)
    assert gateway.seen[0]["auth"] == f"Bearer {secret}"
    body = gateway.seen[0]["body"]
    assert isinstance(body, bytes)
    assert b"gpt-4.1-mini" in body
    assert b"SECRET" not in body
    assert secret.encode() not in body
