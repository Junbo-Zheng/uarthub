# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Junbo Zheng

"""End-to-end tests for the uarthub client binary against a live hub."""

import os
import re
import select
import subprocess
import sys
import time

import pytest

from uarthub import __version__
from uarthub.client import main as client_main

_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


@pytest.mark.parametrize("flag", ["--version", "-V"])
def test_version_flag_prints_and_exits(flag, capsys):
    with pytest.raises(SystemExit) as exc:
        client_main([flag])
    assert exc.value.code == 0
    assert __version__ in capsys.readouterr().out


def test_dev_path_positional_treated_as_device(monkeypatch, capsys):
    """`uarthub /dev/ttyACM3` rewrites to host=127.0.0.1 device=/dev/ttyACM3."""
    import uarthub.client as client_mod

    seen = {}

    def fake_run(host, port, device, baud, **_):
        seen.update(host=host, port=port, device=device, baud=baud)

    monkeypatch.setattr(client_mod, "_run", fake_run)
    assert client_mod.main(["/dev/ttyACM3"]) == 0
    assert seen["host"] == "127.0.0.1"
    assert seen["device"] == "/dev/ttyACM3"

    # An explicit -u still wins over the positional /dev/ path.
    seen.clear()
    client_mod.main(["/dev/ttyACM3", "-u", "/dev/ttyACM0"])
    assert seen["host"] == "127.0.0.1"  # a device path can never be a host
    assert seen["device"] == "/dev/ttyACM0"


def test_other_openers_detects_external_holder(hub_env):
    """A subprocess holding the device open must be reported by PID."""
    from uarthub.client import _other_openers

    holder = subprocess.Popen(
        [
            sys.executable,
            "-c",
            f"f = open({hub_env.device.name!r}); import time; time.sleep(30)",
        ],
    )
    try:
        deadline = time.time() + 3
        pids = []
        while holder.pid not in pids:
            assert time.time() < deadline, "holder never showed up in /proc scan"
            pids = _other_openers(hub_env.device.name)
        assert _other_openers("/dev/nonexistent-tty") == []
    finally:
        holder.kill()
        holder.wait()


def test_client_end_to_end(hub_env):
    """client connects, sees device output, sends commands; SIGINT exits."""
    env = dict(os.environ, PYTHONPATH=os.path.join(_REPO_ROOT, "src"))
    proc = subprocess.Popen(
        [
            sys.executable,
            "-u",
            "-m",
            "uarthub.client",
            "127.0.0.1",
            "-p",
            str(hub_env.port),
        ],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        env=env,
    )
    try:
        # Probe: a line from the client's stdin reaching the device proves the
        # hub has registered the connection.
        proc.stdin.write(b"probe_line\n")
        proc.stdin.flush()
        deadline = time.time() + 3
        buf = b""
        while b"probe_line" not in buf:
            assert time.time() < deadline, "client did not connect in time"
            r, _, _ = select.select([hub_env.device.master], [], [], 0.1)
            if r:
                buf += os.read(hub_env.device.master, 4096)

        # device -> client: ambient output (no client input precedes it) must
        # arrive — the default receive mode is all-output, not quiet.
        hub_env.device.output(b"ambient_from_device\n")
        out = b""
        deadline = time.time() + 3
        while b"ambient_from_device" not in out:
            assert time.time() < deadline, "client never saw ambient device output"
            r, _, _ = select.select([proc.stdout], [], [], 0.1)
            if r:
                out += os.read(proc.stdout.fileno(), 4096)

        hub_env.device.output(b"reply_from_device\n")
        out = b""
        deadline = time.time() + 3
        while b"reply_from_device" not in out:
            assert time.time() < deadline, "client never saw device output"
            r, _, _ = select.select([proc.stdout], [], [], 0.1)
            if r:
                out += os.read(proc.stdout.fileno(), 4096)

        # Ctrl-C exits cleanly
        proc.send_signal(2)  # SIGINT == terminal Ctrl-C
        proc.wait(timeout=3)
        assert proc.returncode == 0
    finally:
        if proc.poll() is None:
            proc.kill()


def test_client_saves_log_file(hub_env, tmp_path):
    """device output lands in <log dir>/uarthub_<timestamp>.log, uncolored."""
    env = dict(os.environ, PYTHONPATH=os.path.join(_REPO_ROOT, "src"))
    proc = subprocess.Popen(
        [
            sys.executable,
            "-u",
            "-c",
            "import sys, uarthub.client as c; "
            f"c._LOG_DIR = {str(tmp_path)!r}; "
            f"sys.exit(c.main(['127.0.0.1', '-p', {str(hub_env.port)!r}, '--color']))",
        ],
        stdin=subprocess.PIPE,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        env=env,
    )
    try:
        # A line reaching the device proves the client is registered; output
        # sent before that is not broadcast to it.
        proc.stdin.write(b"probe_line\n")
        proc.stdin.flush()
        deadline = time.time() + 3
        buf = b""
        while b"probe_line" not in buf:
            assert time.time() < deadline, "client did not connect in time"
            r, _, _ = select.select([hub_env.device.master], [], [], 0.1)
            if r:
                buf += os.read(hub_env.device.master, 4096)

        # An E line: colored on the terminal, but the log must stay raw.
        hub_env.device.output(b"12/31 00:07:16.590454 47 E ap logged_from_device\r\r\n")
        deadline = time.time() + 3
        logs = []
        while not any(b"logged_from_device" in p.read_bytes() for p in logs):
            assert time.time() < deadline, "log file never received the device output"
            logs = list(tmp_path.glob("uarthub_*.log"))
            time.sleep(0.05)
    finally:
        proc.stdin.close()
        proc.wait(timeout=3)
    assert re.fullmatch(r"uarthub_\d{8}_\d{6}\.log", logs[0].name)
    assert len(logs) == 1
    assert b"\x1b" not in logs[0].read_bytes()


def test_client_capture_log_path(hub_env, tmp_path):
    """-c <file> and -c <existing dir> replace the default log location."""
    env = dict(os.environ, PYTHONPATH=os.path.join(_REPO_ROOT, "src"))
    target = tmp_path / "session.log"
    logdir = tmp_path / "logs"
    logdir.mkdir()
    for args, expected in (([str(target)], target), ([str(logdir)], logdir)):
        proc = subprocess.Popen(
            [
                sys.executable,
                "-u",
                "-c",
                "import sys, uarthub.client as c; "
                f"c._LOG_DIR = {str(tmp_path / 'unused')!r}; "
                f"sys.exit(c.main(['127.0.0.1', '-p', {str(hub_env.port)!r}, "
                "'-c', *sys.argv[1:]]))",
                *args,
            ],
            stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            env=env,
        )
        try:
            proc.stdin.write(b"probe_line\n")
            proc.stdin.flush()
            deadline = time.time() + 3
            buf = b""
            while b"probe_line" not in buf:
                assert time.time() < deadline, "client did not connect in time"
                r, _, _ = select.select([hub_env.device.master], [], [], 0.1)
                if r:
                    buf += os.read(hub_env.device.master, 4096)

            hub_env.device.output(b"captured_from_device\r\r\n")
            deadline = time.time() + 3
            logs = []
            while not any(b"captured_from_device" in p.read_bytes() for p in logs):
                assert time.time() < deadline, (
                    "log file never received the device output"
                )
                logs = (
                    [expected]
                    if expected.is_file()
                    else list(expected.glob("uarthub_*.log"))
                )
                time.sleep(0.05)
        finally:
            proc.stdin.close()
            proc.wait(timeout=3)
        assert len(logs) == 1
        assert b"\x1b" not in logs[0].read_bytes()


def test_client_tty_forwards_ctrl_c_and_exits_on_ctrl_rbracket(hub_env):
    """In tty mode Ctrl-C (0x03) reaches the device verbatim; Ctrl-] exits."""
    import pty

    env = dict(os.environ, PYTHONPATH=os.path.join(_REPO_ROOT, "src"))
    master, slave = pty.openpty()
    proc = subprocess.Popen(
        [
            sys.executable,
            "-u",
            "-m",
            "uarthub.client",
            "127.0.0.1",
            "-p",
            str(hub_env.port),
        ],
        stdin=slave,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        env=env,
    )
    os.close(slave)
    try:

        def device_gets(needle: bytes, timeout: float = 3) -> None:
            deadline = time.time() + timeout
            buf = b""
            while needle not in buf:
                assert time.time() < deadline, f"device never saw {needle!r}"
                r, _, _ = select.select([hub_env.device.master], [], [], 0.1)
                if r:
                    buf += os.read(hub_env.device.master, 4096)

        # Probe byte first — its arrival on the device side proves the client
        # connected AND switched its stdin to cbreak (before that, the pty's
        # default canonical mode swallows a lone byte with no newline).
        deadline = time.time() + 5
        while time.time() < deadline:
            os.write(master, b"z")
            r, _, _ = select.select([hub_env.device.master], [], [], 0.2)
            if r and b"z" in os.read(hub_env.device.master, 4096):
                break
        else:
            raise AssertionError("client never reached cbreak/connected state")

        os.write(master, b"\x03")  # Ctrl-C: forwarded, not a local exit
        device_gets(b"\x03")

        os.write(master, b"\x01")  # Ctrl-A: plain byte, forwarded
        device_gets(b"\x01")

        os.write(master, b"\x1d")  # Ctrl-]: exit
        proc.wait(timeout=3)
        assert proc.returncode == 0
    finally:
        if proc.poll() is None:
            proc.kill()
        os.close(master)


def test_discover_finds_running_server(hub_env):
    """_discover reports the live hub with its device and baud."""
    from uarthub.client import _discover

    found = _discover("127.0.0.1", ports=(hub_env.port,))
    assert found == [(hub_env.port, {"device": hub_env.device.name, "baud": 921600})]


def test_discover_ignores_non_uarthub_listener(hub_env):
    """A plain TCP listener that doesn't speak the probe protocol is skipped."""
    import socket
    import threading

    with socket.socket() as decoy:
        decoy.bind(("127.0.0.1", 0))
        decoy.listen(1)
        decoy_port = decoy.getsockname()[1]
        threading.Thread(target=decoy.accept, daemon=True).start()
        from uarthub.client import _discover

        found = _discover("127.0.0.1", ports=(hub_env.port, decoy_port))
    assert [p for p, _ in found] == [hub_env.port]


def test_u_with_unmatched_device_starts_new_server(hub_env, monkeypatch):
    """`uarthub -u X` when a server holds a DIFFERENT device must not connect
    to it — it starts a fresh server on the first free discovery port."""
    import uarthub.client as client_mod

    monkeypatch.setattr(
        client_mod,
        "_discover",
        lambda host, ports=(): [
            (hub_env.port, {"device": "other-pty", "baud": 921600})
        ],
    )
    seen = {}
    monkeypatch.setattr(
        client_mod,
        "_run",
        lambda h, p, d, b, **kw: seen.update(host=h, port=p, device=d),
    )
    assert client_mod.main(["-u", "/dev/ttyUSB0"]) == 0
    assert seen["device"] == "/dev/ttyUSB0"
    assert seen["port"] == next(
        p for p in client_mod.DISCOVERY_PORTS if p != hub_env.port
    )


def test_u_with_matching_server_jumps_to_it(hub_env, monkeypatch):
    """`uarthub -u X` with a server already holding X connects to that server."""
    import uarthub.client as client_mod

    monkeypatch.setattr(
        client_mod,
        "_discover",
        lambda host, ports=(): [
            (hub_env.port, {"device": hub_env.device.name, "baud": 921600})
        ],
    )
    seen = {}
    monkeypatch.setattr(
        client_mod,
        "_run",
        lambda h, p, d, b, **kw: seen.update(host=h, port=p, device=d),
    )
    assert client_mod.main(["-u", hub_env.device.name]) == 0
    assert seen["port"] == hub_env.port
