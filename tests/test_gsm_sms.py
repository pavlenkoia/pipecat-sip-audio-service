import re
import socket
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from urllib.parse import unquote

import pytest

from sip_audio_service import gsm_sms


@contextmanager
def gateway(handler, count=1):
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen()
    listener.settimeout(3)
    errors = []

    def serve():
        try:
            for _ in range(count):
                conn, _ = listener.accept()
                with conn:
                    conn.settimeout(3)
                    handler(conn)
        except Exception as exc:
            errors.append(exc)
        finally:
            listener.close()

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    try:
        yield listener.getsockname()[1]
    finally:
        thread.join(4)
        assert not thread.is_alive()
        if errors:
            raise errors[0]


def read_frame(conn):
    data = b""
    while not data.endswith(b"\r\n\r\n"):
        chunk = conn.recv(1)
        if not chunk:
            raise EOFError
        data += chunk
    return data.decode("ascii")


def login(conn):
    assert read_frame(conn) == "Action: Login\r\nUsername: api\r\nSecret: test-secret\r\n\r\n"
    conn.sendall(b"Response: Success\r\n\r\n")


def command(conn):
    frame = read_frame(conn)
    match = re.fullmatch(
        r'Action: SMSCommand\r\nCommand: gsm send sms 2 (\+?[0-9]+) "([^"\r\n]*)" ([0-9]+)\r\n\r\n',
        frame,
    )
    assert match
    return match.groups()


def event(sms_id, status):
    return (f"Event: UpdateSMSSend\r\nPrivilege: all,smscommand\r\nID: {sms_id}\r\n"
            f"Status: {status}\r\n--END SMS EVENT--\r\n\r\n").encode()


@pytest.fixture(autouse=True)
def config(monkeypatch):
    monkeypatch.setenv("GSM_API_HOST", "127.0.0.1")
    monkeypatch.setenv("GSM_API_USERNAME", "api")
    monkeypatch.setenv("GSM_API_PASSWORD", "test-secret")
    monkeypatch.setenv("GSM_SMS_SPAN", "2")
    monkeypatch.setattr(gsm_sms, "_INTERVAL", 0)
    monkeypatch.setattr(gsm_sms, "_TIMEOUT", 0.3)
    gsm_sms._last_send.clear()


@pytest.mark.parametrize(("status", "result"), [("1", "sent"), ("0", "failed")])
def test_matching_event_and_utf8(monkeypatch, status, result):
    def handle(conn):
        login(conn)
        phone, text, sms_id = command(conn)
        assert phone == "+12345678"
        assert text == "%D0%9F%D1%80%D0%B8%D0%B2%D0%B5%D1%82%20%26%20%22%D0%BC%D0%B8%D1%80%22"
        assert unquote(text) == 'Привет & "мир"'
        reply = event(sms_id, status)
        conn.sendall(reply[:17])
        conn.sendall(reply[17:])

    with gateway(handle) as port:
        monkeypatch.setenv("GSM_API_PORT", str(port))
        assert gsm_sms.send_sms("+12345678", 'Привет & "мир"') == result


def test_foreign_events_are_ignored(monkeypatch):
    def handle(conn):
        login(conn)
        _, _, sms_id = command(conn)
        conn.sendall(event("another-id", "0") + event(sms_id, "1"))

    with gateway(handle) as port:
        monkeypatch.setenv("GSM_API_PORT", str(port))
        assert gsm_sms.send_sms("123", "hello") == "sent"


def test_foreign_event_then_disconnect_is_unknown(monkeypatch):
    def handle(conn):
        login(conn)
        command(conn)
        conn.sendall(event("another-id", "1"))

    with gateway(handle) as port:
        monkeypatch.setenv("GSM_API_PORT", str(port))
        assert gsm_sms.send_sms("123", "hello") == "unknown"


def test_login_rejection_is_failed(monkeypatch):
    def handle(conn):
        read_frame(conn)
        conn.sendall(b"Response: Error\r\nMessage: denied\r\n\r\n")

    with gateway(handle) as port:
        monkeypatch.setenv("GSM_API_PORT", str(port))
        assert gsm_sms.send_sms("123", "hello") == "failed"


def test_missing_password_and_invalid_input_fail_before_connect(monkeypatch):
    monkeypatch.delenv("GSM_API_PASSWORD")
    assert gsm_sms.send_sms("123", "hello") == "failed"
    monkeypatch.setenv("GSM_API_PASSWORD", "test-secret")
    assert gsm_sms.send_sms("123\r\nAction: Logoff", "hello") == "failed"
    assert gsm_sms.send_sms("123", "x" * 1025) == "failed"


def test_same_span_is_rate_limited_under_concurrency(monkeypatch):
    # Both calls overlap while the gateway accepts their connections.
    monkeypatch.setattr(gsm_sms, "_INTERVAL", 0.1)
    times = []
    ids = []

    def handle(conn):
        login(conn)
        _, _, sms_id = command(conn)
        times.append(time.monotonic())
        ids.append(sms_id)
        conn.sendall(event(sms_id, "1"))

    with gateway(handle, count=2) as port:
        monkeypatch.setenv("GSM_API_PORT", str(port))
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda _: gsm_sms.send_sms("123", "hello"), range(2)))
        assert results == ["sent", "sent"]
        assert len(set(ids)) == 2
        assert abs(times[1] - times[0]) >= 0.08


def test_timeout_after_command_is_unknown(monkeypatch):
    def handle(conn):
        login(conn)
        command(conn)
        threading.Event().wait(0.5)

    with gateway(handle) as port:
        monkeypatch.setenv("GSM_API_PORT", str(port))
        assert gsm_sms.send_sms("123", "hello") == "unknown"


def test_partial_command_write_is_unknown_without_retry(monkeypatch):
    create_connection = socket.create_connection

    class PartialWrite:
        def __init__(self, sock):
            self.sock = sock
            self.writes = 0

        def __enter__(self):
            return self

        def __exit__(self, *args):
            self.sock.close()

        def settimeout(self, timeout):
            self.sock.settimeout(timeout)

        def recv(self, size):
            return self.sock.recv(size)

        def sendall(self, data):
            self.writes += 1
            if self.writes == 2:
                self.sock.sendall(data[:20])
                raise OSError("interrupted")
            self.sock.sendall(data)

    def handle(conn):
        login(conn)
        received = b""
        while chunk := conn.recv(1024):
            received += chunk
        assert received == b"Action: SMSCommand\r\n"

    with gateway(handle) as port:
        monkeypatch.setenv("GSM_API_PORT", str(port))
        monkeypatch.setattr(gsm_sms.socket, "create_connection",
                            lambda *args, **kwargs: PartialWrite(create_connection(*args, **kwargs)))
        assert gsm_sms.send_sms("123", "hello") == "unknown"
