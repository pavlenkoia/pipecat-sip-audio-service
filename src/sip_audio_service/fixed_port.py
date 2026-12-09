"""Run the SIP service behind a stable, locally forwarded UDP port."""

from __future__ import annotations

import argparse
import ctypes
import ipaddress
import os
from pathlib import Path
import signal
import socket
import subprocess
import sys
import time

from .config import load_settings


def _terminate_with_parent(expected_parent: int, *, reset_signal: bool = False) -> None:
    if reset_signal:
        signal.signal(signal.SIGTERM, signal.SIG_DFL)
    if ctypes.CDLL(None, use_errno=True).prctl(1, signal.SIGTERM) != 0:
        raise OSError(ctypes.get_errno(), 'cannot configure parent-death signal')
    if os.getppid() != expected_parent:
        os.kill(os.getpid(), signal.SIGTERM)


def _udp_ports(pid: int, address: str) -> set[int]:
    inodes = set()
    for fd in Path(f"/proc/{pid}/fd").iterdir():
        try:
            target = os.readlink(fd)
        except FileNotFoundError:
            continue
        if target.startswith("socket:["):
            inodes.add(target[8:-1])
    address_hex = socket.inet_aton(address)[::-1].hex().upper()
    ports = set()
    for line in Path(f"/proc/{pid}/net/udp").read_text().splitlines()[1:]:
        fields = line.split()
        local_address, port = fields[1].split(":")
        if local_address == address_hex and fields[9] in inodes:
            ports.add(int(port, 16))
    return ports


def _wait_for_port(process: subprocess.Popen, address: str, expected: int | None = None) -> int:
    deadline = time.monotonic() + 20
    while time.monotonic() < deadline:
        if process.poll() is not None:
            raise RuntimeError(f"process exited before opening UDP port (status {process.returncode})")
        ports = _udp_ports(process.pid, address)
        if expected is not None and expected in ports:
            return expected
        if expected is None and len(ports) == 1:
            return next(iter(ports))
        if expected is None and len(ports) > 1:
            raise RuntimeError(f"cannot identify SIP UDP socket on {address}")
        time.sleep(0.05)
    raise RuntimeError(f"timed out waiting for UDP socket on {address}")


def main() -> int:
    parser = argparse.ArgumentParser(description="Run SIP service on a stable forwarded UDP port")
    parser.add_argument("--config", required=True)
    parser.add_argument("--port", type=int, default=53305)
    parser.add_argument("--ready-fd", type=int, help=argparse.SUPPRESS)
    args = parser.parse_args()
    service = proxy = None
    stopping = False

    def stop(_signum, _frame):
        nonlocal stopping
        stopping = True

    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, stop)
    if 'SIP_CALL_LOCK_FD' in os.environ:
        _terminate_with_parent(int(os.environ['SIP_CALL_PARENT_PID']))
    try:
        settings = load_settings(args.config)
        address = settings.sip_net_interface
        if address is None or ipaddress.ip_address(address).version != 4:
            raise ValueError("fixed port requires an IPv4 sip.net_interface")
        if not 1 <= args.port <= 65535:
            raise ValueError("port must be between 1 and 65535")
        if not Path('/proc/self/net/udp').exists():
            raise RuntimeError("fixed port requires Linux /proc")
        # Fail before starting the SIP service if the stable port is unavailable.
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
            probe.bind((address, args.port))
        lock_fds = (int(os.environ['SIP_CALL_LOCK_FD']),) if 'SIP_CALL_LOCK_FD' in os.environ else ()
        parent_pid = os.getpid()
        child_setup = (lambda: _terminate_with_parent(parent_pid, reset_signal=True)) if lock_fds else None
        service = subprocess.Popen([sys.executable, '-m', 'sip_audio_service', '--config', args.config],
                                   pass_fds=lock_fds, preexec_fn=child_setup)
        internal_port = _wait_for_port(service, address)
        if internal_port == args.port:
            raise RuntimeError("SIP stack selected the reserved forwarding port")
        timeout = max(120, int(settings.call_timeout_seconds) + 30)
        proxy = subprocess.Popen(
            ['socat', '-T', str(timeout),
             f'UDP4-RECVFROM:{args.port},bind={address},fork',
             f'UDP4:{address}:{internal_port}'],
            start_new_session=True,
            pass_fds=lock_fds,
            preexec_fn=child_setup,
        )
        _wait_for_port(proxy, address, args.port)
        if args.ready_fd is not None:
            os.write(args.ready_fd, b'1')
            os.close(args.ready_fd)
            args.ready_fd = None
        print(f"SIP fixed UDP port {address}:{args.port} -> {internal_port}", file=sys.stderr, flush=True)
        while not stopping:
            if service.poll() is not None:
                raise RuntimeError(f"SIP service exited with status {service.returncode}")
            if proxy.poll() is not None:
                raise RuntimeError(f"UDP forwarder exited with status {proxy.returncode}")
            time.sleep(0.1)
        return 0
    except (OSError, ValueError, RuntimeError) as exc:
        print(f"Fixed-port startup/runtime error: {exc}", file=sys.stderr, flush=True)
        return 1
    finally:
        if args.ready_fd is not None:
            os.close(args.ready_fd)
        if proxy is not None:
            try:
                os.killpg(proxy.pid, signal.SIGTERM)
            except ProcessLookupError:
                pass
            proxy.wait()
        if service is not None and service.poll() is None:
            service.terminate()
            try:
                service.wait(timeout=10)
            except subprocess.TimeoutExpired:
                service.kill()
                service.wait()


if __name__ == '__main__':
    raise SystemExit(main())
