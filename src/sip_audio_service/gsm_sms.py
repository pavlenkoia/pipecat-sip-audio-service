"""Synchronous Yeastar TG SMS API transport."""

import os
import re
import secrets
import socket
import threading
import time
from urllib.parse import quote


_TIMEOUT = 30.0
_INTERVAL = 10.0
_locks_guard = threading.Lock()
_span_locks: dict[tuple[str, int, int], threading.Lock] = {}
_last_send: dict[tuple[str, int, int], float] = {}


def _lines(sock: socket.socket, deadline: float):
    """Yield complete protocol lines, preserving fragmented TCP reads."""
    pending = b""
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError
        sock.settimeout(remaining)
        data = sock.recv(4096)
        if not data:
            return
        pending += data
        if len(pending) > 65536:
            raise ValueError("gateway response too large")
        while b"\n" in pending:
            line, pending = pending.split(b"\n", 1)
            yield line.rstrip(b"\r").decode("utf-8", errors="replace")


def send_sms(phone: str, text: str) -> str:
    """Send once; 'sent' confirms gateway submission, not delivery."""
    host = os.environ.get("GSM_API_HOST", "192.168.0.50")
    username = os.environ.get("GSM_API_USERNAME", "api")
    password = os.environ.get("GSM_API_PASSWORD", "")
    try:
        port = int(os.environ.get("GSM_API_PORT", "5038"))
        span = int(os.environ.get("GSM_SMS_SPAN", "2"))
        encoded = text.encode("utf-8")
        if (not password or not host or not 1 <= port <= 65535 or span < 1
                or not re.fullmatch(r"\+?[0-9]+", phone)
                or not encoded or len(encoded) > 1024
                or any(c in username or c in password for c in "\r\n")):
            return "failed"
    except (ValueError, TypeError, UnicodeError, AttributeError):
        return "failed"

    key = (host, port, span)
    with _locks_guard:
        lock = _span_locks.setdefault(key, threading.Lock())

    started = False
    try:
        with socket.create_connection((host, port), timeout=_TIMEOUT) as sock:
            sock.settimeout(_TIMEOUT)
            login = f"Action: Login\r\nUsername: {username}\r\nSecret: {password}\r\n\r\n"
            sock.sendall(login.encode("utf-8"))
            lines = _lines(sock, time.monotonic() + _TIMEOUT)
            for line in lines:
                name, sep, value = line.partition(":")
                if sep and name.strip().lower() == "response":
                    if value.strip().lower() != "success":
                        return "failed"
                    break
            else:
                return "failed"

            sms_id = str(secrets.randbelow(2**31 - 1) + 1)
            message = quote(text, safe="", encoding="utf-8")
            command = (f'Action: SMSCommand\r\nCommand: gsm send sms {span} '
                       f'{phone} "{message}" {sms_id}\r\n\r\n').encode("ascii")
            with lock:
                delay = _INTERVAL - (time.monotonic() - _last_send.get(key, float("-inf")))
                if delay > 0:
                    time.sleep(delay)
                try:
                    started = True
                    sock.sendall(command)
                finally:
                    _last_send[key] = time.monotonic()

            event = False
            event_id = None
            status = None
            for line in _lines(sock, time.monotonic() + _TIMEOUT):
                name, sep, value = line.partition(":")
                name, value = name.strip().lower(), value.strip()
                if sep and name == "event":
                    event = value.lower() == "updatesmssend"
                    event_id = status = None
                elif event and sep and name == "id":
                    event_id = value
                elif event and sep and name == "status":
                    status = value
                elif not line or line.startswith("--END"):
                    event = False
                if event and event_id == sms_id:
                    if status == "1":
                        return "sent"
                    if status == "0":
                        return "failed"
            return "unknown"
    except (OSError, ValueError, UnicodeError):
        return "unknown" if started else "failed"
