"""Loopback-only SIP/RTP smoke test against the real service process."""

from itertools import count
from queue import Queue
import json
import os
from pathlib import Path
import select
import socket
import struct
import subprocess
import sys
import threading
import time
import uuid
import wave
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest
from websockets.sync.server import serve


def _request(method, uri, via, call_id, to, cseq, body=""):
    headers = [
        f"{method} {uri} SIP/2.0", f"Via: SIP/2.0/UDP {via};branch=z9hG4bK{uuid.uuid4().hex}",
        "Max-Forwards: 70", f"From: <sip:caller@{via}>;tag=caller", f"To: {to}",
        f"Call-ID: {call_id}", f"CSeq: {cseq} {method}", f"Contact: <sip:caller@{via}>",
    ]
    if body:
        headers.append("Content-Type: application/sdp")
    headers.append(f"Content-Length: {len(body.encode())}")
    return ("\r\n".join(headers) + "\r\n\r\n" + body).encode()

def _listener_port(pid):
    inodes = set()
    for fd in Path(f"/proc/{pid}/fd").iterdir():
        try:
            target = os.readlink(fd)
        except FileNotFoundError:
            continue
        if target.startswith("socket:["):
            inodes.add(target[8:-1])
    ports = []
    for line in Path(f"/proc/{pid}/net/udp").read_text().splitlines()[1:]:
        fields = line.split()
        address, port = fields[1].split(":")
        if address == "0100007F" and fields[9] in inodes:
            ports.append(int(port, 16))
    return ports[0] if len(ports) == 1 else None



@pytest.fixture
def stt_endpoint():
    received = Queue()
    calls = count()

    def recognize(socket):
        if next(calls) == 1:
            socket.close(code=1011)
            return
        frames = bytearray()
        for message in socket:
            if message == 'flush':
                received.put(bytes(frames))
                socket.send(json.dumps({'text': 'готово', 'is_final': True}))
                frames.clear()
                continue
            if not frames:
                socket.send(json.dumps({"text": "го", "is_final": False}))
            frames.extend(message)

    with serve(recognize, "127.0.0.1", 0) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield server.socket.getsockname()[1], received
        finally:
            server.shutdown()
            thread.join(timeout=2)


@pytest.fixture
def tts_endpoint():
    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            if self.path != "/synthesize" or self.rfile.read(
                int(self.headers["Content-Length"])
            ) != "Проверка".encode():
                self.send_error(400)
                return
            pcm = struct.pack("<h", -32124) * 800
            self.send_response(200)
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Content-Length", str(len(pcm)))
            self.end_headers()
            self.wfile.write(pcm)

    with HTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield server.server_port
        finally:
            server.shutdown()
            thread.join(timeout=2)


def _transcript(results, session_id):
    return json.loads((results / session_id / 'final_transcript.json').read_text())


@pytest.mark.parametrize("silero", [False, True], ids=["wav", "silero"])
def test_direct_call_record_replay(tmp_path, stt_endpoint, silero, request):
    stt_port, received = stt_endpoint
    prompt = tmp_path / "prompt.wav"
    prompt_config = ""
    if silero:
        tts_port = request.getfixturevalue("tts_endpoint")
        prompt_config = f"  silero_url: http://127.0.0.1:{tts_port}/synthesize\n  prompt_text: Проверка\n"
    else:
        with wave.open(str(prompt), "wb") as wav:
            wav.setparams((1, 2, 8000, 0, "NONE", "not compressed"))
            wav.writeframes(b"\0\0" * 800)
    config = tmp_path / "config.yaml"
    results = tmp_path / "calls"
    config.write_text(f"sip:\n  user: audio\n  host: 127.0.0.1\n  net_interface: 127.0.0.1\n"
                      f"scenario:\n  prompt_file: {prompt}\n  record_seconds: 0.4\n"
                      f"{prompt_config}"
                      f"  call_timeout_seconds: 15\n  gigaam_url: ws://127.0.0.1:{stt_port}\n"
                      f"output:\n  directory: {results}\n")
    sip = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    media = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sip.bind(("127.0.0.1", 0))
    media.bind(("127.0.0.1", 0))
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as available:
        available.bind(("127.0.0.1", 0))
        fixed_port = available.getsockname()[1]
    sip.settimeout(0.25)
    media.settimeout(0.1)
    process = subprocess.Popen([sys.executable, "-m", "sip_audio_service.fixed_port",
                                "--config", str(config), "--port", str(fixed_port)],
                               stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
    try:
        end = time.monotonic() + 10
        port = None
        output = b""
        os.set_blocking(process.stderr.fileno(), False)
        while time.monotonic() < end:
            try:
                output += os.read(process.stderr.fileno(), 65536)
            except BlockingIOError:
                pass
            if process.poll() is not None:
                raise AssertionError(f"service exited: {output.decode(errors='replace')}")
            if b"SIP fixed UDP port" in output:
                port = fixed_port
                break
            time.sleep(0.05)
        os.set_blocking(process.stderr.fileno(), True)
        assert port is not None, "fixed SIP listener not ready"

        via = f"127.0.0.1:{sip.getsockname()[1]}"
        uri = f"sip:audio@127.0.0.1:{port}"
        to = "<sip:audio@127.0.0.1>"
        call_id = f"{uuid.uuid4().hex}@127.0.0.1"
        sdp = ("v=0\r\no=caller 1 1 IN IP4 127.0.0.1\r\ns=local\r\n"
               f"c=IN IP4 127.0.0.1\r\nt=0 0\r\nm=audio {media.getsockname()[1]} RTP/AVP 0\r\n"
               "a=rtpmap:0 PCMU/8000\r\na=sendrecv\r\n")
        invite = _request("INVITE", uri, via, call_id, to, 1, sdp)
        sip.sendto(invite, ("127.0.0.1", port))
        response = ""
        end = time.monotonic() + 10
        while time.monotonic() < end:
            try:
                packet, _ = sip.recvfrom(65535)
            except socket.timeout:
                continue
            text = packet.decode(errors="replace")
            if text.startswith("SIP/2.0 200"):
                response = text
                break
            assert not text.startswith(("SIP/2.0 4", "SIP/2.0 5", "SIP/2.0 6")), text
        assert response, "no 200 response to INVITE"
        lines = response.split("\r\n")
        to = next(line.split(":", 1)[1].strip() for line in lines if line.lower().startswith("to:"))
        rtp_port = int(next(line.split()[1] for line in lines if line.startswith("m=audio ")))
        sip.sendto(_request("ACK", uri, via, call_id, to, 1), ("127.0.0.1", port))

        stop = threading.Event()
        def send_audio():
            seq = 0
            while not stop.is_set():
                header = struct.pack("!BBHII", 0x80, 0, seq & 0xffff, seq * 160, 0x11223344)
                media.sendto(header + bytes([0x80]) * 160, ("127.0.0.1", rtp_port))
                seq += 1
                stop.wait(0.02)
        sender = threading.Thread(target=send_audio, daemon=True)
        sender.start()
        try:
            end = time.monotonic() + 15
            got_audio = False
            got_silero = False
            got_replay = False
            got_bye = False
            while time.monotonic() < end:
                ready, _, _ = select.select([media, sip], [], [], 0.2)
                if media in ready:
                    data, _ = media.recvfrom(65535)
                    got_audio |= len(data) > 12
                    if not got_replay:
                        got_silero |= data[12:].count(0x00) > 40
                    got_replay |= data[12:].count(0x80) > 40
                if sip not in ready:
                    continue
                data, peer = sip.recvfrom(65535)
                text = data.decode(errors="replace")
                if text.startswith("BYE "):
                    got_bye = True
                    reply_headers = []
                    for name in ("via", "from", "to", "call-id", "cseq"):
                        reply_headers.extend(line for line in text.split("\r\n")
                                             if line.lower().startswith(name + ":"))
                    sip.sendto(("SIP/2.0 200 OK\r\n" + "\r\n".join(reply_headers)
                                + "\r\nContent-Length: 0\r\n\r\n").encode(), peer)
                    break
            assert got_audio, "no outgoing RTP"
            if silero:
                assert got_silero, "Silero PCM marker was not sent before the recorded voice"
            assert got_replay, "recorded RTP marker was not replayed before BYE"
            assert got_bye, "service did not end call"
        finally:
            stop.set()
            sender.join(timeout=1)
        end = time.monotonic() + 5
        while time.monotonic() < end and not list(results.glob("*/result.json")):
            time.sleep(0.05)
        result_path = next(results.glob("*/result.json"))
        result = json.loads(result_path.read_text())
        assert result["status"] == "completed", result
        with wave.open(str(result_path.parent / "input.wav"), "rb") as wav:
            assert wav.getframerate() == 8000 and wav.getnframes() > 0
            pcm = wav.readframes(wav.getnframes())
        transcript = _transcript(results, result['session_id'])
        assert transcript['status'] == 'completed'
        # Constant RTP test tone is not human speech; VAD need not open a turn.
        assert transcript['source'] == 'gigaam-v4-rnnt'

        # A second dialog reaches the same listener without a process restart.
        time.sleep(0.2)
        call_id = f"{uuid.uuid4().hex}@127.0.0.1"
        to = "<sip:audio@127.0.0.1>"
        sip.sendto(_request("INVITE", uri, via, call_id, to, 1, sdp),
                   ("127.0.0.1", port))
        response = ""
        end = time.monotonic() + 5
        while time.monotonic() < end:
            try:
                packet, _ = sip.recvfrom(65535)
            except socket.timeout:
                continue
            text = packet.decode(errors="replace")
            if call_id not in text:
                continue
            assert not text.startswith(("SIP/2.0 4", "SIP/2.0 5", "SIP/2.0 6")), text
            if text.startswith("SIP/2.0 200"):
                response = text
                break
        assert response, "second INVITE was not answered"
        lines = response.split("\r\n")
        to = next(line.split(":", 1)[1].strip() for line in lines if line.lower().startswith("to:"))
        rtp_port = int(next(line.split()[1] for line in lines if line.startswith("m=audio ")))
        sip.sendto(_request("ACK", uri, via, call_id, to, 1), ("127.0.0.1", port))
        stop = threading.Event()
        sender = threading.Thread(target=send_audio, daemon=True)
        sender.start()
        try:
            end = time.monotonic() + 10
            got_bye = False
            while time.monotonic() < end:
                ready, _, _ = select.select([media, sip], [], [], 0.2)
                if media in ready:
                    media.recvfrom(65535)
                if sip not in ready:
                    continue
                packet, peer = sip.recvfrom(65535)
                text = packet.decode(errors="replace")
                if text.startswith("BYE ") and call_id in text:
                    got_bye = True
                    headers = [line for name in ("via", "from", "to", "call-id", "cseq")
                               for line in text.split("\r\n") if line.lower().startswith(name + ":")]
                    sip.sendto(("SIP/2.0 200 OK\r\n" + "\r\n".join(headers)
                                + "\r\nContent-Length: 0\r\n\r\n").encode(), peer)
                    break
            assert got_bye, "second call did not finish"
        finally:
            stop.set()
            sender.join(timeout=1)
        end = time.monotonic() + 5
        while time.monotonic() < end and len(list(results.glob("*/result.json"))) < 2:
            time.sleep(0.05)
        final_results = [json.loads(path.read_text()) for path in results.glob("*/result.json")]
        assert len(final_results) == 2
        assert {item["status"] for item in final_results} == {"completed"}
        second = next(item for item in final_results if item["sip_call_id"] == call_id)
        assert _transcript(results, second["session_id"])["status"] == "failed"
        time.sleep(0.2)
        call_id = f"{uuid.uuid4().hex}@127.0.0.1"
        to = "<sip:audio@127.0.0.1>"
        sip.sendto(_request("INVITE", uri, via, call_id, to, 1, sdp),
                   ("127.0.0.1", port))
        response = ""
        end = time.monotonic() + 5
        while time.monotonic() < end:
            try:
                packet, _ = sip.recvfrom(65535)
            except socket.timeout:
                continue
            text = packet.decode(errors="replace")
            if call_id not in text:
                continue
            assert not text.startswith(("SIP/2.0 4", "SIP/2.0 5", "SIP/2.0 6")), text
            if text.startswith("SIP/2.0 200"):
                response = text
                break
        assert response, "third INVITE was not answered"
        lines = response.split("\r\n")
        to = next(line.split(":", 1)[1].strip() for line in lines if line.lower().startswith("to:"))
        rtp_port = int(next(line.split()[1] for line in lines if line.startswith("m=audio ")))
        sip.sendto(_request("ACK", uri, via, call_id, to, 1), ("127.0.0.1", port))
        stop = threading.Event()
        sender = threading.Thread(target=send_audio, daemon=True)
        sender.start()
        try:
            time.sleep(0.4)
            sip.sendto(_request("BYE", uri, via, call_id, to, 2), ("127.0.0.1", port))
            end = time.monotonic() + 5
            while time.monotonic() < end and len(list(results.glob("*/result.json"))) < 3:
                time.sleep(0.05)
        finally:
            stop.set()
            sender.join(timeout=1)
        final_results = [json.loads(path.read_text()) for path in results.glob("*/result.json")]
        interrupted = next(item for item in final_results if item["sip_call_id"] == call_id)
        assert interrupted["status"] == "interrupted"
        assert interrupted["end_reason"] == "remote_hangup"
        assert interrupted["recording_path"] == "input.wav"
        assert 0 < interrupted["recording_duration_seconds"] < 0.4
        assert _transcript(results, interrupted["session_id"])["status"] == "interrupted"

        # The listener and pipeline must recover after the interrupted call.
        time.sleep(0.2)
        call_id = f"{uuid.uuid4().hex}@127.0.0.1"
        to = "<sip:audio@127.0.0.1>"
        sip.sendto(_request("INVITE", uri, via, call_id, to, 1, sdp),
                   ("127.0.0.1", port))
        response = ""
        end = time.monotonic() + 5
        while time.monotonic() < end:
            try:
                packet, _ = sip.recvfrom(65535)
            except socket.timeout:
                continue
            text = packet.decode(errors="replace")
            if call_id not in text:
                continue
            assert not text.startswith(("SIP/2.0 4", "SIP/2.0 5", "SIP/2.0 6")), text
            if text.startswith("SIP/2.0 200"):
                response = text
                break
        assert response, "call after remote hangup was not answered"
        lines = response.split("\r\n")
        to = next(line.split(":", 1)[1].strip() for line in lines if line.lower().startswith("to:"))
        rtp_port = int(next(line.split()[1] for line in lines if line.startswith("m=audio ")))
        sip.sendto(_request("ACK", uri, via, call_id, to, 1), ("127.0.0.1", port))
        stop = threading.Event()
        sender = threading.Thread(target=send_audio, daemon=True)
        sender.start()
        try:
            end = time.monotonic() + 10
            got_bye = False
            while time.monotonic() < end:
                ready, _, _ = select.select([media, sip], [], [], 0.2)
                if media in ready:
                    media.recvfrom(65535)
                if sip not in ready:
                    continue
                packet, peer = sip.recvfrom(65535)
                text = packet.decode(errors="replace")
                if text.startswith("BYE ") and call_id in text:
                    got_bye = True
                    headers = [line for name in ("via", "from", "to", "call-id", "cseq")
                               for line in text.split("\r\n") if line.lower().startswith(name + ":")]
                    sip.sendto(("SIP/2.0 200 OK\r\n" + "\r\n".join(headers)
                                + "\r\nContent-Length: 0\r\n\r\n").encode(), peer)
                    break
            assert got_bye, "call after remote hangup did not finish"
        finally:
            stop.set()
            sender.join(timeout=1)
        end = time.monotonic() + 5
        while time.monotonic() < end and len(list(results.glob("*/result.json"))) < 4:
            time.sleep(0.05)
        final_results = [json.loads(path.read_text()) for path in results.glob("*/result.json")]
        after = next(item for item in final_results if item["sip_call_id"] == call_id)
        assert after["status"] == "completed"
        assert _transcript(results, after["session_id"])["status"] == "completed"
        process.terminate()
        assert process.wait(timeout=5) == 0, process.stderr.read()
        assert len({item["session_id"] for item in final_results}) == 4
    finally:
        process.terminate()
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()
        sip.close()
        media.close()


@pytest.mark.parametrize("reject", [False, True], ids=["audio", "reject"])
def test_fixed_port_survives_restart(tmp_path, reject):
    prompt = tmp_path / "prompt.wav"
    with wave.open(str(prompt), "wb") as wav:
        wav.setparams((1, 2, 8000, 0, "NONE", "not compressed"))
        wav.writeframes(b"\0\0" * 800)
    config = tmp_path / "service.yaml"
    config.write_text(
        f"sip:\n  user: audio\n  host: 127.0.0.1\n  net_interface: 127.0.0.1\n"
        f"  reject_incoming: {str(reject).lower()}\n"
        f"scenario:\n  prompt_file: {tmp_path / 'absent.wav' if reject else prompt}\n"
        f"output:\n  directory: {tmp_path / 'calls'}\n"
    )
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as client:
        client.bind(("127.0.0.1", 0))
        client.settimeout(0.1)
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as available:
            available.bind(("127.0.0.1", 0))
            port = available.getsockname()[1]
        via = f"127.0.0.1:{client.getsockname()[1]}"
        for _ in range(2):
            process = subprocess.Popen(
                [sys.executable, "-m", "sip_audio_service.fixed_port", "--config", str(config),
                 "--port", str(port)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
            )
            try:
                deadline = time.monotonic() + 15
                response = b""
                while time.monotonic() < deadline:
                    assert process.poll() is None, "service exited before SIP became ready"
                    request = _request("OPTIONS", f"sip:audio@127.0.0.1:{port}", via,
                                       f"{uuid.uuid4().hex}@127.0.0.1",
                                       "<sip:audio@127.0.0.1>", 1)
                    client.sendto(request, ("127.0.0.1", port))
                    try:
                        response, _ = client.recvfrom(65535)
                    except socket.timeout:
                        continue
                    if response.startswith(b"SIP/2.0 200"):
                        break
                assert response.startswith(b"SIP/2.0 200"), "fixed port did not answer OPTIONS"
                if reject:
                    _assert_invites_rejected(client, via, port)
                    assert not any((tmp_path / 'calls').iterdir())
            finally:
                process.terminate()
                assert process.wait(timeout=10) == 0


def _assert_invites_rejected(client, via, port):
    uri = f"sip:audio@127.0.0.1:{port}"
    sdp = (
        "v=0\r\no=- 1 1 IN IP4 127.0.0.1\r\ns=-\r\n"
        f"c=IN IP4 127.0.0.1\r\nt=0 0\r\nm=audio {client.getsockname()[1]} RTP/AVP 8\r\n"
        "a=rtpmap:8 PCMA/8000\r\n"
    )
    client.settimeout(2)
    try:
        for _ in range(2):
            call_id = f"{uuid.uuid4().hex}@127.0.0.1"
            invite = _request("INVITE", uri, via, call_id, "<sip:audio@127.0.0.1>", 1, sdp)
            client.sendto(invite, ("127.0.0.1", port))
            while True:
                response, _ = client.recvfrom(65535)
                if call_id.encode() not in response:
                    continue
                status = int(response.split(b" ", 2)[1])
                if status >= 200:
                    assert status == 486
                    break
            ack = invite.split(b"\r\n\r\n", 1)[0].split(b"\r\n")
            to = next(line for line in response.split(b"\r\n") if line.lower().startswith(b"to:"))
            ack = [to if line.startswith(b"To:") else line for line in ack
                   if not line.startswith((b"Content-Length:", b"Content-Type:"))]
            ack[0] = ack[0].replace(b"INVITE ", b"ACK ", 1)
            ack = [b"CSeq: 1 ACK" if line.startswith(b"CSeq:") else line for line in ack]
            client.sendto(b"\r\n".join([*ack, b"Content-Length: 0", b"", b""]), ("127.0.0.1", port))
    finally:
        client.settimeout(0.1)
