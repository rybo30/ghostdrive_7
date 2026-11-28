"""Owner authorization for the Telegram gateway.

No network: send_message is replaced with a recorder, and the gateway's state
DB lives in a temp directory instead of ~/.ghostdrive.
"""

import sys
import time
import types

import pytest
from cryptography.fernet import Fernet

# ram_manager imports llama_cpp at module level; tests don't need the real thing.
if "llama_cpp" not in sys.modules:
    try:
        import llama_cpp  # noqa: F401
    except ImportError:
        sys.modules["llama_cpp"] = types.SimpleNamespace(Llama=object)

from core.Everything_else.agents import telegram_bot as tb

OWNER = 1001
STRANGER = 2002


def make_gateway(tmp_path, monkeypatch, owner_ids=None, key_path=None):
    monkeypatch.setattr(tb, "AGENTS_DIR", str(tmp_path))
    if key_path is None:
        key_path = tmp_path / "agent.key"
        if not key_path.exists():
            key_path.write_bytes(Fernet.generate_key())
    gw = tb.TelegramBotGateway(
        bot_token="TEST",
        ram_manager=None,
        db_name="agent_state.db",
        key_path=str(key_path),
        owner_chat_ids=owner_ids,
    )
    gw.sent = []
    gw.send_message = lambda chat_id, text: gw.sent.append((chat_id, text)) or True
    gw.shutdown_calls = []
    gw.shutdown_callback = lambda **kw: gw.shutdown_calls.append(kw)
    return gw


def update(chat_id, text, chat_type="private", **extra):
    msg = {
        "message_id": 1,
        "date": int(time.time()),
        "chat": {"id": chat_id, "type": chat_type},
        "from": {"first_name": "X"},
        "text": text,
    }
    msg.update(extra)
    return {"update_id": 1, "message": msg}


def pending_count(gw):
    return gw.db.conn.execute(
        "SELECT COUNT(*) FROM message_queue WHERE status = 'PENDING'"
    ).fetchone()[0]


# --- Unauthorized chats -------------------------------------------------------

def test_stranger_message_is_ignored_and_not_queued(tmp_path, monkeypatch):
    gw = make_gateway(tmp_path, monkeypatch, owner_ids=[OWNER])
    gw._handle_update(update(STRANGER, "read C:/secrets.txt"))
    assert pending_count(gw) == 0
    assert gw.sent == []
    assert gw.default_chat_id == OWNER


@pytest.mark.parametrize("command", ["/kill", "/kill CONFIRM", "/shutdown", "/ping"])
def test_stranger_cannot_run_control_commands(tmp_path, monkeypatch, command):
    gw = make_gateway(tmp_path, monkeypatch, owner_ids=[OWNER])
    gw._handle_update(update(STRANGER, command))
    assert gw.shutdown_calls == []
    assert gw.sent == []


def test_stranger_document_is_not_downloaded(tmp_path, monkeypatch):
    gw = make_gateway(tmp_path, monkeypatch, owner_ids=[OWNER])
    downloads = []
    gw._download_telegram_file = lambda *a: downloads.append(a)
    gw._handle_update(update(STRANGER, "", document={"file_name": "a.txt", "file_id": "f"}))
    assert downloads == []


def test_owner_message_is_queued(tmp_path, monkeypatch):
    gw = make_gateway(tmp_path, monkeypatch, owner_ids=[OWNER])
    gw._handle_update(update(OWNER, "hello"))
    assert pending_count(gw) == 1


def test_owner_ids_from_config_accept_strings(tmp_path, monkeypatch):
    gw = make_gateway(tmp_path, monkeypatch, owner_ids=[str(OWNER), "not-a-number"])
    assert gw.is_authorized(OWNER)
    assert gw.pairing_code is None


def test_legacy_stranger_task_in_queue_is_skipped(tmp_path, monkeypatch):
    gw = make_gateway(tmp_path, monkeypatch, owner_ids=[OWNER])
    processed = []
    gw.task_processor = lambda **kw: processed.append(kw) or "ok"
    task_id = gw.db.enqueue_message(STRANGER, 1, "X", "do something")

    # Run one iteration of the worker loop
    def fetch_once():
        gw.is_running = False
        return tb.TelegramQueueDB.fetch_next_pending(gw.db)
    gw.db.fetch_next_pending = fetch_once
    gw.is_running = True
    gw._process_queue_loop()

    assert processed == []
    status = gw.db.conn.execute(
        "SELECT status FROM message_queue WHERE id = ?", (task_id,)
    ).fetchone()[0]
    assert status == "SKIPPED"


def test_notifications_never_go_to_strangers(tmp_path, monkeypatch):
    gw = make_gateway(tmp_path, monkeypatch, owner_ids=[OWNER])
    gw.db.enqueue_message(STRANGER, 1, "X", "old message from before the fix")
    gw.default_chat_id = None
    assert gw.get_fallback_chat_id() == OWNER
    assert gw.send_proactive_message("ping", chat_id=STRANGER) is False
    assert gw.sent == []


# --- Pairing ------------------------------------------------------------------

def test_unpaired_gateway_has_code_and_ignores_messages(tmp_path, monkeypatch):
    gw = make_gateway(tmp_path, monkeypatch)
    assert gw.pairing_code and len(gw.pairing_code) == 8
    gw._handle_update(update(OWNER, "hello"))
    assert pending_count(gw) == 0


def test_correct_code_pairs_and_persists(tmp_path, monkeypatch):
    gw = make_gateway(tmp_path, monkeypatch)
    gw._handle_update(update(OWNER, f"/pair {gw.pairing_code.lower()}"))
    assert gw.is_authorized(OWNER)
    assert gw.pairing_code is None
    gw.db.close()

    # A restarted gateway with the same key remembers the owner
    gw2 = make_gateway(tmp_path, monkeypatch)
    assert gw2.is_authorized(OWNER)
    assert gw2.pairing_code is None
    gw2._handle_update(update(STRANGER, f"/pair ANYTHING"))
    assert not gw2.is_authorized(STRANGER)


def test_group_chat_cannot_pair(tmp_path, monkeypatch):
    gw = make_gateway(tmp_path, monkeypatch)
    gw._handle_update(update(-500, f"/pair {gw.pairing_code}", chat_type="group"))
    assert not gw.is_authorized(-500)
    assert gw.pairing_code is not None


def test_pairing_locks_after_too_many_wrong_codes(tmp_path, monkeypatch):
    gw = make_gateway(tmp_path, monkeypatch)
    code = gw.pairing_code
    for _ in range(tb.MAX_PAIR_ATTEMPTS):
        gw._handle_update(update(STRANGER, "/pair 00000000"))
    assert gw.pairing_code is None
    gw._handle_update(update(OWNER, f"/pair {code}"))
    assert not gw.is_authorized(OWNER)


# --- Kill switch confirmation ---------------------------------------------------

def test_kill_requires_confirmation(tmp_path, monkeypatch):
    gw = make_gateway(tmp_path, monkeypatch, owner_ids=[OWNER])
    monkeypatch.setattr(tb.time, "sleep", lambda s: None)

    gw._handle_update(update(OWNER, "/kill"))
    assert gw.shutdown_calls == []

    gw._handle_update(update(OWNER, "/kill CONFIRM"))
    assert gw.shutdown_calls == [{"kill_switch": True}]


def test_kill_confirm_without_request_does_nothing(tmp_path, monkeypatch):
    gw = make_gateway(tmp_path, monkeypatch, owner_ids=[OWNER])
    gw._handle_update(update(OWNER, "/kill CONFIRM"))
    assert gw.shutdown_calls == []


def test_kill_confirm_expires(tmp_path, monkeypatch):
    gw = make_gateway(tmp_path, monkeypatch, owner_ids=[OWNER])
    gw._handle_update(update(OWNER, "/kill"))
    gw._pending_kill[OWNER] -= tb.KILL_CONFIRM_WINDOW_SEC + 1
    gw._handle_update(update(OWNER, "/kill CONFIRM"))
    assert gw.shutdown_calls == []
