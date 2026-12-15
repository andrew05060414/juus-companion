"""WeChat <-> companion bridge.

Copied from the reviewed wechat-alma-bridge fix (night-shift N12, commit
c229db5) and changed in one place: replies are no longer produced by the
Alma CLI but by a ``ReplyBackend`` running in this process (the native-chat
companion, see ``companion.py``). No message text is ever passed to a
subprocess or a command line.

Kept from N12, unchanged in behavior:
- a message is persisted in ``pending`` before the event cursor moves past it,
  and retried with backoff until answered or given up (``failed``);
- one contact's messages are handled strictly in order;
- before a WeChat send the item is saved as ``sending``; a send whose outcome
  is unknown (5xx, timeout, reset, process killed mid-send) is never resent
  automatically, only 4xx / connection refused are retried;
- state file with ``.bak`` fallback, cursor-expiry record, status file and
  ERROR log on long disconnects;
- logs and state files hold only ids, lengths and error types, never text.

Also ported from N12's later commit 6a37f00: a message that failed twice with no
reply yet no longer blocks its contact; a cut-off model reply is an error, never
sent (see ``companion.py``); a failed save of the ``sending`` stage is retried
instead of being recorded as "may have been sent".

New: proactive messages composed by the companion are queued in the same
``pending`` list (``kind: proactive``) and go out through the same send path.
"""

from __future__ import annotations

import argparse
import json
import logging
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Protocol

CREATE_NO_WINDOW = 0x08000000 if sys.platform == "win32" else 0


def load_config(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def setup_logging(log_dir: Path) -> logging.Logger:
    log_dir.mkdir(parents=True, exist_ok=True)
    logger = logging.getLogger("wechat_companion_bridge")
    logger.setLevel(logging.INFO)
    if not logger.handlers:
        fmt = logging.Formatter("%(asctime)s [%(levelname)s] %(message)s")
        fh = RotatingFileHandler(
            log_dir / "bridge.log",
            maxBytes=2 * 1024 * 1024,
            backupCount=3,
            encoding="utf-8",
        )
        fh.setFormatter(fmt)
        logger.addHandler(fh)
        if sys.stdout and hasattr(sys.stdout, "write"):
            sh = logging.StreamHandler(sys.stdout)
            sh.setFormatter(fmt)
            logger.addHandler(sh)
    return logger


def _atomic_write_json(path: Path, data: dict) -> None:
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
    tmp.replace(path)


def _short(text: str, limit: int = 200) -> str:
    text = (text or "").strip().replace("\n", " ")
    return text if len(text) <= limit else text[:limit] + "..."


class StateCorruptError(RuntimeError):
    pass


class StateStore:
    """Persistent bridge state (same format as N12, plus ``proactive_cursor``).

    ``pending`` holds messages seen but not yet answered and proactive
    messages not yet sent; ``failed`` holds the ones given up (needs a human).
    A copy of every save is kept in ``<name>.bak``; an unreadable main file
    falls back to it, and if both are unreadable we refuse to start instead of
    silently starting from "newest" (which would skip messages).
    """

    def __init__(self, path: Path) -> None:
        self.path = path
        self.backup = path.with_name(path.name + ".bak")
        self.lock = threading.Lock()
        self.recovered_from_backup = False
        self.data: dict = {"cursor": None, "threads": {}, "handled_ids": [], "pending": [], "failed": []}
        loaded = self._load()
        if loaded:
            self.data.update(loaded)
        for key, typ in (("threads", dict), ("handled_ids", list), ("pending", list), ("failed", list)):
            if not isinstance(self.data.get(key), typ):
                self.data[key] = typ()
        handled = set(self.data["handled_ids"])
        self.data["pending"] = [p for p in self.data["pending"]
                                if isinstance(p, dict) and p.get("id") and p.get("id") not in handled]

    @staticmethod
    def _read(path: Path) -> dict:
        loaded = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(loaded, dict):
            raise ValueError("state root is not an object")
        return loaded

    def _load(self) -> dict | None:
        if not self.path.exists() and not self.backup.exists():
            return None
        main_err = None
        if self.path.exists():
            try:
                return self._read(self.path)
            except Exception as exc:  # noqa: BLE001
                main_err = exc
        if self.backup.exists():
            if self.path.exists() and self.backup.stat().st_mtime + 2 < self.path.stat().st_mtime:
                raise StateCorruptError(
                    f"state file {self.path} is unreadable ({main_err.__class__.__name__}) and "
                    f"{self.backup.name} is older than it, so it is out of date; refusing to start. "
                    f"Repair the file by hand (cursor / handled_ids).")
            try:
                loaded = self._read(self.backup)
                self.recovered_from_backup = True
                return loaded
            except Exception as exc:  # noqa: BLE001
                main_err = main_err or exc
        raise StateCorruptError(
            f"state file {self.path} is unreadable ({main_err.__class__.__name__}) "
            f"and no usable backup {self.backup.name}; refusing to start so messages are not skipped. "
            f"Fix or move the file away to start fresh (that will skip anything sent meanwhile)."
        )

    def save(self) -> None:
        _atomic_write_json(self.path, self.data)
        _atomic_write_json(self.backup, self.data)

    def get_cursor(self) -> str | None:
        with self.lock:
            return self.data.get("cursor")

    def set_cursor(self, cursor: str) -> None:
        with self.lock:
            self.data["cursor"] = cursor
            self.save()

    def get_value(self, key: str):
        with self.lock:
            return self.data.get(key)

    def set_value(self, key: str, value) -> None:
        with self.lock:
            self.data[key] = value
            self.save()

    def is_handled(self, msg_id: str) -> bool:
        with self.lock:
            return msg_id in self.data.get("handled_ids", [])

    def _mark_handled_locked(self, msg_id: str) -> None:
        handled = self.data.setdefault("handled_ids", [])
        if msg_id not in handled:
            handled.append(msg_id)
            if len(handled) > 500:
                self.data["handled_ids"] = handled[-500:]

    # --- pending queue -------------------------------------------------------
    def enqueue(self, msg_id: str, wx_thread_id: str, **extra) -> bool:
        """Persist an item before the cursor moves past it. Returns False if known."""
        with self.lock:
            if msg_id in self.data["handled_ids"]:
                return False
            if any(p.get("id") == msg_id for p in self.data["pending"] + self.data["failed"]):
                return False
            self.data["pending"].append({
                **extra,
                "id": msg_id,
                "thread": wx_thread_id,
                "attempts": 0,
                "next_try": 0,
                "stage": "new",
                "enqueued_at": time.time(),
            })
            self.save()
            return True

    def next_due(self, now: float) -> dict | None:
        """Oldest due item; a contact's later items wait until its earlier one is finished.

        Exception (N12 6a37f00): an earlier item that has failed twice and still has no
        reply (stage "new") no longer blocks the ones after it, so one bad message cannot
        hold a contact up for an hour. Once a reply exists ("ready", "sending") order holds.
        """
        with self.lock:
            blocked: set = set()
            for item in self.data["pending"]:
                thread = item.get("thread")
                if thread in blocked:
                    continue
                stuck = item.get("stage", "new") == "new" and int(item.get("attempts", 0)) >= 2
                if not stuck:
                    blocked.add(thread)
                if item.get("next_try", 0) <= now:
                    return dict(item)
            return None

    def expire_old(self, now: float, max_age: float) -> list[str]:
        """Move pending items older than max_age to failed (answering them now would be odd)."""
        with self.lock:
            old = [p for p in self.data["pending"]
                   if p.get("stage") != "sending" and now - float(p.get("enqueued_at") or 0) > max_age]
            if not old:
                return []
            ids = {p["id"] for p in old}
            self.data["pending"] = [p for p in self.data["pending"] if p["id"] not in ids]
            self.data["failed"] = (self.data["failed"] + [
                dict(p, reason="too_old: not answered, queued too long ago", failed_at=now) for p in old])[-100:]
            self.save()
            return [p["id"] for p in old]

    def update_pending(self, msg_id: str, **fields) -> None:
        with self.lock:
            for item in self.data["pending"]:
                if item.get("id") == msg_id:
                    item.update(fields)
            self.save()

    def complete(self, msg_id: str) -> None:
        with self.lock:
            self.data["pending"] = [p for p in self.data["pending"] if p.get("id") != msg_id]
            self._mark_handled_locked(msg_id)
            self.save()

    def give_up(self, msg_id: str, reason: str) -> None:
        with self.lock:
            item = next((p for p in self.data["pending"] if p.get("id") == msg_id), {"id": msg_id})
            self.data["pending"] = [p for p in self.data["pending"] if p.get("id") != msg_id]
            item = dict(item, reason=reason, failed_at=time.time())
            self.data["failed"] = (self.data["failed"] + [item])[-100:]
            self.save()

    def counts(self) -> tuple[int, list[dict]]:
        with self.lock:
            failed = [{"id": f.get("id"), "reason": f.get("reason"), "failed_at": f.get("failed_at")}
                      for f in self.data["failed"]]
            return len(self.data["pending"]), failed


class StatusReporter:
    """Writes bridge_status.json and raises an ERROR log line on long outages.

    Never sends anything to anyone; a watcher (or a human) reads the file.
    """

    def __init__(self, path: Path, logger: logging.Logger, alert_after: float, realert_every: float = 3600) -> None:
        self.path = path
        self.logger = logger
        self.alert_after = alert_after
        self.realert_every = realert_every
        self.lock = threading.Lock()
        self.last_alert = 0.0
        self.data: dict = {
            "connected": False,
            "disconnected_since": None,
            "last_connected_at": None,
            "last_error": None,
            "consecutive_failures": 0,
            "pending": 0,
            "failed": [],
            "cursor_gaps": [],
            "stopped_reason": None,
        }
        if path.exists():
            try:
                old = json.loads(path.read_text(encoding="utf-8"))
                self.data["cursor_gaps"] = list(old.get("cursor_gaps", []))[-20:]
            except Exception:  # noqa: BLE001 - status is advisory only
                pass

    def _write(self) -> None:
        self.data["updated_at"] = _iso(time.time())
        try:
            _atomic_write_json(self.path, self.data)
        except OSError as exc:
            self.logger.error("Could not write status file %s: %s", self.path, exc)

    def connected(self) -> None:
        with self.lock:
            if self.data["disconnected_since"] and self.last_alert:
                self.logger.warning("Reconnected to agent-wechat after outage since %s", self.data["disconnected_since"])
            self.data.update(connected=True, disconnected_since=None, last_error=None,
                             consecutive_failures=0, last_connected_at=_iso(time.time()))
            self.last_alert = 0.0
            self._write()

    def is_connected(self) -> bool:
        with self.lock:
            return bool(self.data["connected"])

    def disconnected(self, error: str) -> None:
        now = time.time()
        with self.lock:
            if not self.data["disconnected_since"]:
                self.data["disconnected_since"] = _iso(now)
                self._since_ts = now
            since_ts = getattr(self, "_since_ts", now)
            self.data.update(connected=False, last_error=_short(error),
                             consecutive_failures=self.data["consecutive_failures"] + 1)
            down_for = now - since_ts
            if down_for >= self.alert_after and (not self.last_alert or now - self.last_alert >= self.realert_every):
                self.last_alert = now
                self.logger.error(
                    "BRIDGE DISCONNECTED for %d min (since %s): cannot reach agent-wechat; WeChat messages "
                    "are NOT being received. Last error: %s",
                    int(down_for // 60), self.data["disconnected_since"], _short(error),
                )
            self._write()

    def queue(self, pending: int, failed: list[dict]) -> None:
        with self.lock:
            if pending != self.data["pending"] or failed != self.data["failed"]:
                self.data.update(pending=pending, failed=failed)
                self._write()

    def cursor_gap(self, old_cursor: str | None) -> None:
        with self.lock:
            self.data["cursor_gaps"] = (self.data["cursor_gaps"] + [
                {"at": _iso(time.time()), "expired_cursor": old_cursor}])[-20:]
            self._write()

    def stopped(self, reason: str) -> None:
        with self.lock:
            self.data.update(connected=False, stopped_reason=_short(reason))
            self._write()


def _iso(ts: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(ts))


class TunnelManager:
    """Optional SSH port-forward to the NAS. Arguments are fixed config values only."""

    def __init__(self, cfg: dict, logger: logging.Logger) -> None:
        self.cfg = cfg.get("ssh_tunnel", {})
        self.logger = logger
        self.proc: subprocess.Popen | None = None

    def _port_open(self, port: int) -> bool:
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=1.5):
                return True
        except OSError:
            return False

    def ensure(self) -> bool:
        if not self.cfg.get("enabled", False):
            return True
        local_port = int(self.cfg.get("local_port", 16174))
        if self._port_open(local_port):
            return True
        if self.proc and self.proc.poll() is None:
            try:
                self.proc.terminate()
            except Exception:  # noqa: BLE001
                pass
        host = self.cfg.get("host", "nas-lan")
        remote_port = int(self.cfg.get("remote_port", 6174))
        cmd = [
            "ssh",
            "-N",
            "-o", "ExitOnForwardFailure=yes",
            "-o", "ServerAliveInterval=15",
            "-o", "ServerAliveCountMax=3",
            "-o", "BatchMode=yes",
            "-L", f"127.0.0.1:{local_port}:127.0.0.1:{remote_port}",
            host,
        ]
        self.logger.info("Starting SSH tunnel to %s (127.0.0.1:%d -> :%d)", host, local_port, remote_port)
        self.proc = subprocess.Popen(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=CREATE_NO_WINDOW,
        )
        for _ in range(20):
            if self._port_open(local_port):
                self.logger.info("SSH tunnel ready on 127.0.0.1:%d", local_port)
                return True
            if self.proc.poll() is not None:
                self.logger.error("SSH tunnel exited early with code %s", self.proc.returncode)
                return False
            time.sleep(0.5)
        self.logger.error("Timed out waiting for SSH tunnel on port %d", local_port)
        return False

    def stop(self) -> None:
        if self.proc and self.proc.poll() is None:
            try:
                self.proc.terminate()
            except Exception:  # noqa: BLE001
                pass


class WeChatClient:
    def __init__(self, api_url: str, token: str, account_id: str, send_timeout: float = 30) -> None:
        self.api_url = api_url.rstrip("/")
        self.send_timeout = send_timeout
        self.token = token
        self.account_id = account_id

    def _headers(self, extra: dict | None = None) -> dict:
        h = {"Authorization": f"Bearer {self.token}"}
        if extra:
            h.update(extra)
        return h

    def health(self) -> bool:
        req = urllib.request.Request(f"{self.api_url}/health")
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status == 200

    def get_message(self, message_id: str) -> dict:
        encoded = urllib.parse.quote(message_id, safe="")
        url = f"{self.api_url}/v1/accounts/{self.account_id}/messages/{encoded}"
        req = urllib.request.Request(url, headers=self._headers())
        with urllib.request.urlopen(req, timeout=15) as resp:
            return json.loads(resp.read().decode("utf-8"))

    def send_text(self, thread_id: str, text: str, idempotency_key: str) -> dict:
        url = f"{self.api_url}/v1/accounts/{self.account_id}/sends"
        payload = json.dumps({"threadId": thread_id, "text": text}).encode("utf-8")
        req = urllib.request.Request(
            url,
            data=payload,
            method="POST",
            headers=self._headers({
                "Content-Type": "application/json",
                "Idempotency-Key": idempotency_key,
            }),
        )
        with urllib.request.urlopen(req, timeout=self.send_timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))

    def open_event_stream(self, cursor: str | None):
        if cursor:
            qs = urllib.parse.urlencode({"after": cursor})
        else:
            qs = urllib.parse.urlencode({"newest": "true"})
        url = f"{self.api_url}/v1/accounts/{self.account_id}/events/stream?{qs}"
        req = urllib.request.Request(
            url,
            headers=self._headers({"Accept": "text/event-stream"}),
        )
        return urllib.request.urlopen(req, timeout=90)


class SafeError(Exception):
    """Error whose text is built only from fixed words, codes and ids (never message text)."""


class RetryLater(SafeError):
    """Processing failed in a way that is safe to retry."""


class SendUncertain(SafeError):
    """The WeChat send may or may not have been delivered; do not resend automatically."""


class Skip(SafeError):
    """Do not send this item; it is listed under ``failed`` with this reason."""


def _safe_err(exc: BaseException) -> str:
    """Describe an error without its free text, which may embed the prompt or reply."""
    if isinstance(exc, SafeError):
        return f"{exc.__class__.__name__}: {exc}"
    if isinstance(exc, urllib.error.HTTPError):
        return f"HTTPError {exc.code}"
    if isinstance(exc, urllib.error.URLError):
        return f"URLError ({exc.reason.__class__.__name__})"
    return f"{exc.__class__.__name__} ({len(str(exc))} chars)"


def _not_delivered(exc: BaseException) -> bool:
    """True only when the send certainly did not go out.

    A 4xx means the daemon refused the request. A 5xx may come from a proxy after the
    backend already sent it, and timeouts/resets are ambiguous, so those are not retried.
    """
    if isinstance(exc, urllib.error.HTTPError):
        return 400 <= exc.code < 500
    if isinstance(exc, urllib.error.URLError):
        return isinstance(exc.reason, (ConnectionRefusedError, socket.gaierror))
    return isinstance(exc, (ConnectionRefusedError, socket.gaierror))


class ReplyBackend(Protocol):
    def reply(self, wx_thread_id: str, message_id: str, body: str) -> str:
        """Reply text for one incoming message; the same message ID must give the same reply."""

    def outgoing(self, cursor: dict | None) -> tuple[list[dict], dict]:
        """New proactive items (``id``, ``thread``, ``ref``) and the next cursor (opaque JSON)."""

    def proactive_text(self, ref: str) -> str:
        """Text of a queued proactive message; raises ``Skip`` if it must not go out."""


class BridgeWorker:
    def __init__(self, cfg: dict, state: StateStore, wx: WeChatClient, logger: logging.Logger,
                 backend: ReplyBackend, status: StatusReporter | None = None,
                 allowed: set[str] | None = None) -> None:
        self.cfg = cfg
        # Last line of defense: nothing is ever sent to a thread outside this set.
        self.allowed = allowed
        self._outgoing_failing = False
        self.state = state
        self.wx = wx
        self.logger = logger
        self.backend = backend
        self.status = status
        self.wake = threading.Event()
        self.max_attempts = int(cfg.get("max_attempts", 8))
        self.retry_base = float(cfg.get("retry_base_seconds", 30))
        self.retry_cap = float(cfg.get("retry_cap_seconds", 1800))
        self.max_age = float(cfg.get("max_age_seconds", 6 * 3600))
        self.outgoing_every = float(cfg.get("proactive_poll_seconds", 2))
        self._last_outgoing = 0.0

    def run_forever(self, stop: threading.Event) -> None:
        while not stop.is_set():
            worked = False
            if self.status is None or self.status.is_connected():
                # Kept apart so a broken proactive side never holds up replies.
                try:
                    self.collect_outgoing()
                    if self._outgoing_failing:
                        self._outgoing_failing = False
                        self.logger.warning("Proactive queue readable again")
                except Exception as exc:  # noqa: BLE001
                    if not self._outgoing_failing:
                        self._outgoing_failing = True
                        self.logger.error("Proactive queue unreadable (%s); replies continue, "
                                          "proactive messages wait", _safe_err(exc))
            try:
                if self.status is None or self.status.is_connected():
                    worked = self.process_due()
                if self.status is not None:
                    self.status.queue(*self.state.counts())
            except Exception as exc:  # noqa: BLE001 - never let the worker thread die
                self.logger.error("Worker loop error: %s", _safe_err(exc))
            if not worked:
                self.wake.wait(1.0)
                self.wake.clear()

    def collect_outgoing(self, force: bool = False) -> None:
        now = time.monotonic()
        if not force and now - self._last_outgoing < self.outgoing_every:
            return
        self._last_outgoing = now
        items, cursor = self.backend.outgoing(self.state.get_value("proactive_cursor"))
        for item in items:
            if self.state.enqueue(item["id"], item["thread"], kind="proactive", ref=item["ref"]):
                self.logger.info("Queued proactive message %s for %s", item["ref"], item["thread"])
        # Only after every item is in pending; a crash before this just re-offers them (deduped).
        if cursor != self.state.get_value("proactive_cursor"):
            self.state.set_value("proactive_cursor", cursor)

    def process_due(self) -> bool:
        for old_id in self.state.expire_old(time.time(), self.max_age):
            self.logger.error("Item %s was queued more than %d h ago; not sending it now. "
                              "Listed under 'failed' in the status file.", old_id, int(self.max_age // 3600))
        item = self.state.next_due(time.time())
        if not item:
            return False
        msg_id = item["id"]
        try:
            if item.get("kind") == "proactive":
                self.handle_proactive(item)
            else:
                self.handle_incoming(item["thread"], msg_id, item)
        except SendUncertain as exc:
            self.state.give_up(msg_id, f"send_uncertain: {exc}")
            self.logger.error(
                "Send for %s may or may not have reached WeChat (%s); NOT resending automatically. "
                "Listed under 'failed' in the status file.", msg_id, exc)
        except Skip as exc:
            self.state.give_up(msg_id, f"skipped: {exc}")
            self.logger.warning("Not sending %s (%s); listed under 'failed'.", msg_id, exc)
        except Exception as exc:  # noqa: BLE001
            attempts = int(item.get("attempts", 0)) + 1
            err = _safe_err(exc)
            if attempts >= self.max_attempts:
                self.state.give_up(msg_id, err)
                self.logger.error("Giving up on %s after %d attempts (%s); listed under 'failed' "
                                  "in the status file.", msg_id, attempts, err)
            else:
                delay = min(self.retry_base * (2 ** (attempts - 1)), self.retry_cap)
                self.state.update_pending(msg_id, attempts=attempts, next_try=time.time() + delay, last_error=err)
                self.logger.warning("%s attempt %d failed (%s); retrying in %ds",
                                    msg_id, attempts, err, int(delay))
        return True

    def _send(self, item_id: str, wx_thread_id: str, text: str, idem: str) -> None:
        if self.allowed is not None and wx_thread_id not in self.allowed:
            raise Skip("contact is not allow-listed and bound")
        # Persist "sending" first: if the process dies mid-send, the next run must not resend.
        try:
            self.state.update_pending(item_id, stage="sending")
        except Exception as exc:  # noqa: BLE001
            # Nothing was sent yet; undo the in-memory stage so the next attempt sends normally.
            # "ready": the text exists (reply saved in the chat / proactive message composed).
            with self.state.lock:
                for p in self.state.data["pending"]:
                    if p.get("id") == item_id:
                        p["stage"] = "ready"
            raise RetryLater(f"could not record send stage ({_safe_err(exc)})") from None
        try:
            self.wx.send_text(wx_thread_id, text, idem)
        except Exception as exc:  # noqa: BLE001
            if _not_delivered(exc):
                self.state.update_pending(item_id, stage="ready")
                raise RetryLater(f"WeChat send refused ({_safe_err(exc)})") from None
            raise SendUncertain(_safe_err(exc)) from None
        self.state.complete(item_id)

    def handle_incoming(self, wx_thread_id: str, message_id: str, item: dict | None = None) -> None:
        item = item or {}
        if self.state.is_handled(message_id):
            self.state.complete(message_id)
            return
        if item.get("stage") == "sending":
            raise SendUncertain("process stopped while sending; reply may already be in WeChat")
        msg = self.wx.get_message(message_id)  # raises -> retried

        if msg.get("direction") != "incoming" or msg.get("senderId") == self.cfg.get("own_username"):
            self.state.complete(message_id)
            return

        body = (msg.get("body") or "").strip()
        msg_type = msg.get("type")
        if not body:
            if msg_type and msg_type != 1:
                body = f"[收到一条非纯文本微信消息，type={msg_type}]"
            else:
                self.state.complete(message_id)
                return

        self.logger.info("Incoming WeChat message %s from %s (%d chars, attempt %d)",
                         message_id, wx_thread_id, len(body), int(item.get("attempts", 0)) + 1)
        # Same message ID -> same saved reply; the model is called again only if no reply was saved.
        reply = self.backend.reply(wx_thread_id, message_id, body)
        if not reply.strip():
            raise RetryLater("companion produced no reply text")
        self._send(message_id, wx_thread_id, reply, f"juus-reply-{message_id}")
        self.logger.info("Replied to %s for message %s (%d chars)", wx_thread_id, message_id, len(reply))

    def handle_proactive(self, item: dict) -> None:
        if item.get("stage") == "sending":
            raise SendUncertain("process stopped while sending; message may already be in WeChat")
        ref = str(item.get("ref") or "")
        text = self.backend.proactive_text(ref)
        if not text.strip():
            raise Skip("proactive message has no text")
        self._send(item["id"], item["thread"], text, f"juus-proactive-{ref}")
        self.logger.info("Sent proactive message %s to %s (%d chars)", ref, item["thread"], len(text))


def _iter_sse(resp):
    event_id = None
    data_lines: list[str] = []
    for raw_line in resp:
        line = raw_line.decode("utf-8", errors="replace").rstrip("\r\n")
        if not line:
            if data_lines:
                raw_json = "\n".join(data_lines)
                data_lines = []
                try:
                    yield event_id, json.loads(raw_json)
                except json.JSONDecodeError:
                    pass
            event_id = None
        elif line.startswith("id:"):
            event_id = line[3:].strip()
        elif line.startswith("data:"):
            data_lines.append(line[5:].strip())


def _single_instance(state_path: Path):
    """Hold an OS lock next to the state file for the life of the process; None if taken.

    The OS drops the lock when the process dies, however it dies, so a crash never
    leaves a stale lock behind.
    """
    state_path.parent.mkdir(parents=True, exist_ok=True)
    handle = open(state_path.with_name(state_path.name + ".lock"), "a+b")  # noqa: SIM115
    try:
        if sys.platform == "win32":
            import msvcrt

            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        handle.close()
        return None
    return handle


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="WeChat bridge for the native-chat companion")
    parser.add_argument("--config", required=True, type=Path)
    args = parser.parse_args(argv)
    config_path = args.config.resolve()
    cfg = load_config(config_path)
    logger = setup_logging(Path(cfg.get("log_dir", "D:/Logs/wechat-companion-bridge")))
    status_path = Path(cfg.get("status_file") or config_path.with_name("bridge_status.json"))
    status = StatusReporter(status_path, logger, float(cfg.get("alert_after_seconds", 600)))

    companion_cfg = cfg.get("companion") or {}
    if companion_cfg.get("enabled") is not True:  # only a JSON true; "false" or 1 stay off
        logger.warning("companion.enabled is not true in %s; not starting (default off).", config_path)
        status.stopped("companion disabled in config")
        return 0

    state_path = Path(cfg.get("state_file") or config_path.with_name("state.json"))
    instance_lock = _single_instance(state_path)
    if instance_lock is None:
        # Leave the status file alone: it belongs to the copy that is running.
        logger.error("Another bridge is already running on %s; not starting a second copy "
                     "(it would answer every message twice).", state_path)
        return 3

    token_path = Path(cfg["token_file"])
    if not token_path.exists():
        logger.error("Token file not found: %s", token_path)
        status.stopped("token file not found")
        return 1
    token = token_path.read_text(encoding="utf-8").strip()

    try:
        state = StateStore(state_path)
    except StateCorruptError as exc:
        logger.error("%s", exc)
        status.stopped("state file unreadable")
        return 2
    if state.recovered_from_backup:
        logger.error("%s was unreadable; resumed from %s", state_path.name, state.backup.name)
    with state.lock:
        state.save()

    from .companion import CompanionConfigError, build_backend

    try:
        backend = build_backend(companion_cfg, logger, allowlist=set(cfg.get("allowlist", [])))
    except CompanionConfigError as exc:
        logger.error("Companion config error: %s", exc)
        status.stopped("companion config error")
        return 2

    tunnel = TunnelManager(cfg, logger)
    wx = WeChatClient(cfg["api_url"], token, cfg["account_id"],
                      send_timeout=float(cfg.get("send_timeout_seconds", 30)))
    # Only contacts that are both allow-listed and bound to a companion are answered
    # or sent proactive messages; build_backend already dropped the others.
    allowlist = set(cfg.get("allowlist", [])) & set(backend.contacts)
    worker = BridgeWorker(cfg, state, wx, logger, backend, status, allowed=allowlist)
    stop = threading.Event()
    threading.Thread(target=worker.run_forever, args=(stop,), daemon=True, name="bridge-worker").start()
    backend.start()

    pending, _ = state.counts()
    logger.info("wechat-companion-bridge starting (account=%s, contacts=%d, pending=%d)",
                cfg["account_id"], len(allowlist), pending)

    try:
        while True:
            if not tunnel.ensure():
                status.disconnected("ssh tunnel could not be established")
                time.sleep(5)
                continue
            try:
                if not wx.health():
                    status.disconnected("health check returned non-200")
                    logger.warning("agent-wechat health check failed, retrying...")
                    time.sleep(5)
                    continue
            except Exception as exc:  # noqa: BLE001
                status.disconnected(f"health check error: {_safe_err(exc)}")
                logger.warning("Health check error: %s", _safe_err(exc))
                time.sleep(5)
                continue

            cursor = state.get_cursor()
            logger.info("Connecting to SSE event stream (cursor=%s)...", cursor or "newest")
            try:
                with wx.open_event_stream(cursor) as resp:
                    status.connected()
                    worker.wake.set()
                    for event_id, evt in _iter_sse(resp):
                        kind = evt.get("kind")
                        data = evt.get("data") or {}
                        if kind == "message.committed":
                            if (
                                data.get("direction") == "incoming"
                                and data.get("origin") == "live"
                                and data.get("threadId") in allowlist
                            ):
                                msg_id = data.get("messageId")
                                wx_tid = data.get("threadId")
                                if msg_id and wx_tid and state.enqueue(str(msg_id), str(wx_tid)):
                                    worker.wake.set()
                        # Only move the cursor after the message is safely in the pending queue.
                        cur = evt.get("cursor") or event_id
                        if cur:
                            state.set_cursor(str(cur))
            except urllib.error.HTTPError as exc:
                if exc.code == 410:
                    logger.error(
                        "Event cursor %s expired (410): events after it are gone and any WeChat messages in "
                        "that gap were NOT answered. Recorded in status file; resuming from newest.", cursor)
                    status.cursor_gap(cursor)
                    state.set_cursor("")
                else:
                    status.disconnected(f"SSE HTTP error {exc.code}")
                    logger.error("SSE HTTP error %s", exc.code)
                time.sleep(5)
            except (TimeoutError, socket.timeout):
                continue
            except Exception as exc:  # noqa: BLE001
                status.disconnected(f"SSE disconnected: {_safe_err(exc)}")
                logger.warning("SSE disconnected (%s), reconnecting in 3s...", _safe_err(exc))
                time.sleep(3)
    except KeyboardInterrupt:
        logger.info("Bridge stopped by user.")
    finally:
        stop.set()
        backend.stop()
        tunnel.stop()
    return 0
