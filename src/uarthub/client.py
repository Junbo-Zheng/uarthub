# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Junbo Zheng

"""uarthub client: connect to a uarthubd server from your terminal.

    uarthub                     # auto-discovers running servers, asks if several
    uarthub <host> [-p 7000]

Ctrl-C is forwarded to the device (NSH interrupt). Exit with Ctrl-]
(or EOF); the server and other clients are unaffected.
"""

import argparse
import json
import logging
import os
import select
import socket
import subprocess
import sys
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from importlib.metadata import PackageNotFoundError, version

from serial.tools import list_ports

from .color import HOLD, LineColorizer

logger = logging.getLogger(__name__)


def _version() -> str:
    try:
        return version("uarthub")
    except PackageNotFoundError:
        from uarthub import __version__

        return __version__


def pick_device(explicit: str | None) -> str:
    """Resolve the serial device: explicit wins, else auto-detect.

    Lists ports via pyserial (cross-platform: /dev/tty* on Linux, COMx on
    Windows). Legacy ttyS* nodes with no description are noise (32 of them on
    a typical desktop) and are treated as absent. A single real port is used
    directly; with several real ports we refuse to guess — silently picking
    one connects the user to the wrong board with no error (observed
    2026-11-09: defaulted to ttyACM1 while the target was ttyUSB0).
    """
    if explicit:
        return explicit
    ports = [(p.device, p.description) for p in list_ports.comports()]
    real = [
        d
        for d, desc in ports
        if not (d.startswith("/dev/ttyS") and desc in ("n/a", ""))
    ]
    if not real:
        raise SystemExit(
            "uarthub: no serial ports found (legacy ttyS* nodes don't count). "
            "Plug the device in, or pass one explicitly with -u <device>."
        )
    if len(real) == 1:
        return real[0]
    listing = "\n".join(f"  {d}" for d in sorted(real))
    raise SystemExit(
        f"uarthub: multiple serial ports found:\n{listing}\nPick one with -u <device>."
    )


def _complete_uart(**kwargs) -> list[str]:
    """Shell-Tab completion for -u: live list of real serial ports."""
    return [
        d
        for d, desc in ((p.device, p.description) for p in list_ports.comports())
        if not (d.startswith("/dev/ttyS") and desc in ("n/a", ""))
    ]


# Ports scanned when -p is not given; servers answer with their device+baud.
# Wide range: connection-refused on a closed port is instant (and probes run
# in parallel), so scanning hundreds of ports costs well under a second.
DISCOVERY_PORTS = tuple(range(7000, 8100))
QUERY_MAGIC = b"UARTHUB?"

# Where session logs go. macOS would resolve its temp dir to /var/folders/...;
# /tmp is the same place on every Unix and easier to type.
_LOG_DIR = tempfile.gettempdir() if sys.platform == "win32" else "/tmp"


def _probe(host: str, port: int, timeout: float = 0.3) -> dict | None:
    """Ask a server which serial device it holds; None if not a uarthubd."""
    try:
        with socket.create_connection((host, port), timeout=timeout) as sock:
            sock.settimeout(timeout)
            sock.sendall(QUERY_MAGIC + b"\n")
            buf = b""
            while b"\n" not in buf and len(buf) < 256:
                chunk = sock.recv(128)
                if not chunk:
                    break
                buf += chunk
            info = json.loads(buf.split(b"\n", 1)[0] or b"null")
            return info if isinstance(info, dict) and "device" in info else None
    except (OSError, ValueError):
        return None


def _discover(host: str, ports=DISCOVERY_PORTS) -> list[tuple[int, dict]]:
    """All uarthubd servers reachable on `host`, as (port, device-info)."""
    with ThreadPoolExecutor(max_workers=64) as pool:
        results = pool.map(lambda p: (p, _probe(host, p)), ports)
    return [(port, info) for port, info in results if info]


def _pick_server(found: list[tuple[int, dict]]) -> int:
    """Interactive menu over the discovered servers; returns the TCP port."""
    import questionary
    from questionary import Choice, Style

    style = Style([("desc", "fg:#888888")])
    choices = [
        Choice(
            title=[
                ("class:title", f"{i}. {info['device']}\n"),
                ("class:desc", f"     port {port} · baud {info.get('baud', '?')}"),
            ],
            value=port,
        )
        for i, (port, info) in enumerate(found, 1)
    ]
    answer = questionary.select(
        "Multiple uarthubd servers found — connect to which?",
        choices=choices,
        pointer="❯",
        style=style,
        instruction="(use arrow keys)",
    ).ask()
    if answer is None:  # Esc / Ctrl-C
        raise SystemExit(1)
    return answer


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(
        level=logging.INFO,
        datefmt="%Y-%m-%d %H:%M:%S",
        format=(
            "%(asctime)-19s.%(msecs)03d %(levelname)-8s "
            "%(filename)s %(lineno)-3d %(process)d %(message)s"
        ),
    )
    p = argparse.ArgumentParser(
        prog="uarthub",
        description=(
            f"uarthub {_version()} — client for a uarthubd server. "
            "Ctrl-C goes to the device; exit with Ctrl-]. "
        ),
        epilog=(
            "examples:\n"
            "  uarthub                          local: auto-detect serial port "
            "and server\n"
            "  uarthub /dev/ttyUSB0             local: use this serial device\n"
            "  uarthub -p 7001                  local: connect to the server on "
            "port 7001\n"
            "\n"
            "  uarthub 192.168.1.10 -p 7000     remote: server IP, "
            "then its TCP port\n"
            "  uarthub 192.168.1.10             remote: scan ports 7000-8099 "
            "to find it\n"
            "  telnet 192.168.1.10 7000         any TCP client works too\n"
            "\n"
            "host and port are separate arguments: 10.0.0.1 -p 7000 (not 10.0.0.1:7000)"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p.add_argument(
        "-V",
        "--version",
        action="version",
        version=f"uarthub {_version()}",
        help="Show the version and exit",
    )
    p.add_argument(
        "host",
        nargs="?",
        default="127.0.0.1",
        help="IP address or hostname of the machine running uarthubd, "
        "e.g. 192.168.1.10 (default: 127.0.0.1); a /dev/... or COMx path here "
        "means the serial device instead",
    )
    p.add_argument(
        "-p",
        "--port",
        type=int,
        help="TCP port the server listens on, e.g. 7000 (default: scan ports 7000-8099 "
        "on the host and use the server found there, else 7000)",
    )
    p.add_argument(
        "-u",
        "--uart",
        help="serial device to start a server with if none is running "
        "(default: auto-detect; with multiple ports, pick one with -u)",
    ).completer = _complete_uart
    p.add_argument(
        "-b",
        "--baud",
        type=int,
        default=921600,
        help="baud rate for the auto-started server (default: 921600)",
    )
    p.add_argument(
        "-c",
        "--capture",
        metavar="PATH",
        help="save the raw device output to this file, or to the default file "
        "name inside this existing directory (default: "
        "<temp dir>/uarthub_<YYYYMMDD>_<HHMMSS>.log)",
    )
    p.add_argument(
        "--color",
        action="store_true",
        help="color serial output lines by log level: error/err red, "
        "warn/warning yellow, info green, debug gray (case-insensitive); "
        "lines like '12/31 00:07:16.590454 47 E ap ...' use the level letter "
        "instead: E/F/A/C red, W yellow, I green, D default, V gray "
        "(default: off)",
    )
    # Tab completion (uarthub -u <TAB>) when argcomplete is hooked into the
    # shell; no-op otherwise.
    try:
        import argcomplete

        argcomplete.autocomplete(p)
    except ImportError:
        pass
    args = p.parse_args(argv)

    host = args.host
    if host.startswith("/dev/") or host[:3].upper() == "COM":
        # "uarthub /dev/ttyACM3" / "uarthub COM3" — the user meant the serial
        # device, but the positional argument is a host. A host can never look
        # like a device path, so rewrite unconditionally.
        host = "127.0.0.1"
        if not args.uart:
            args.uart = args.host
    # Device resolution is deferred to the auto-start path in _connect: when a
    # server is already running, the client never touches a serial port.
    port = args.port
    if port is None:
        found = _discover(host)
        taken = {p for p, _ in found}
        # -u names a device: jump straight to the server already holding it.
        match = [p for p, info in found if info["device"] == args.uart]
        if len(match) == 1:
            port = match[0]
        elif args.uart:
            # The requested device has no server yet — start one on a free
            # port. Never hijack an existing server for a different device.
            port = next(p for p in DISCOVERY_PORTS if p not in taken)
        elif len(found) == 1:
            port = found[0][0]
        elif found and sys.stdin.isatty():
            port = _pick_server(found)
        elif found:
            listing = "\n".join(f"  port {p} — {info['device']}" for p, info in found)
            raise SystemExit(
                "uarthub: multiple servers found:\n"
                f"{listing}\nPick one with -p <port> (no menu: stdin is not a tty)."
            )
        else:
            port = 7000  # nothing running — try to start one there
    try:
        _run(host, port, args.uart, args.baud, color=args.color, capture=args.capture)
    except KeyboardInterrupt:
        pass  # the intended way out
    return 0


def _other_openers(device: str) -> list[int]:
    """PIDs of other processes holding `device` open (Linux /proc scan).

    A serial port open without an exclusive lock can be opened again, so a
    plain open() proves nothing — but two readers on one port steal each
    other's bytes, so we refuse to start a server next to an existing opener.
    """
    if not os.path.isdir("/proc"):
        return []  # best-effort detection, Linux-only
    me = str(os.getpid())
    pids = []
    for pid in os.listdir("/proc"):
        if not pid.isdigit() or pid == me:
            continue
        try:
            fds = os.listdir(f"/proc/{pid}/fd")
        except OSError:  # not ours / already gone
            continue
        for fd in fds:
            try:
                if os.readlink(f"/proc/{pid}/fd/{fd}") == device:
                    pids.append(int(pid))
                    break
            except OSError:
                continue
    return pids


def _connect(host: str, port: int, device: str | None, baud: int) -> socket.socket:
    try:
        return socket.create_connection((host, port))
    except OSError as e:
        if host not in ("127.0.0.1", "localhost"):
            raise  # can't start a server on a remote host
        logger.debug("no server at %s:%d (%s) -- starting one", host, port, e)
        device = pick_device(device)
        pids = _other_openers(device)
        if pids:
            raise SystemExit(
                f"uarthub: {device} is already open by another process "
                f"(PID {' '.join(map(str, pids))}).\n"
                f"  Two readers on one port tear each other's data — close "
                f"that program first, then run uarthub again.\n"
                f"  (check: lsof {device})"
            )
        subprocess.Popen(
            [
                sys.executable,
                "-m",
                "uarthub.cli",
                device,
                str(baud),
                "--auto-exit",
                "--port",
                str(port),
            ],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,  # its serial echo would duplicate ours
            stderr=subprocess.DEVNULL,
            start_new_session=True,  # survive the client that spawned it
        )
        for _ in range(20):  # give the daemon a moment to bind
            time.sleep(0.25)
            try:
                return socket.create_connection((host, port))
            except OSError:
                continue
        raise


def _run(
    host: str,
    port: int,
    device: str | None,
    baud: int,
    color: bool = False,
    capture: str | None = None,
) -> None:
    sock = _connect(host, port, device, baud)
    colorizer = LineColorizer() if color else None
    logfile = _open_log(capture)

    def _write(data: bytes) -> None:
        if data:
            sys.stdout.buffer.write(data)
            sys.stdout.buffer.flush()

    def _pump() -> None:
        while True:
            try:
                if colorizer is not None and colorizer.pending:
                    ready, _, _ = select.select([sock], [], [], HOLD)
                    if not ready:  # stream idle: show the partial line now
                        _write(colorizer.flush())
                        continue
                data = sock.recv(4096)
            except (OSError, ValueError):  # main thread closed the socket
                break
            if not data:
                break
            if logfile is not None:
                # Raw device bytes, before any color is added for the terminal.
                logfile.write(data)
                logfile.flush()
            _write(colorizer.feed(data) if colorizer is not None else data)
        if colorizer is not None:
            _write(colorizer.flush())

    reader = threading.Thread(target=_pump, daemon=True)
    reader.start()
    try:
        if sys.stdin.isatty() and os.name == "posix":
            # Byte-for-byte forwarding so device-side line editing (NSH tab
            # completion, backspace) works. ISIG is cleared on top of cbreak
            # so Ctrl-C (0x03) reaches the device instead of raising
            # KeyboardInterrupt; exit is Ctrl-].
            import termios
            import tty

            fd = sys.stdin.fileno()
            old_attrs = termios.tcgetattr(fd)
            tty.setcbreak(fd)
            attrs = termios.tcgetattr(fd)
            attrs[3] &= ~termios.ISIG  # lflag: no signal generation
            termios.tcsetattr(fd, termios.TCSADRAIN, attrs)
            try:
                while True:
                    b = sys.stdin.buffer.read(1)
                    if not b:  # EOF
                        break
                    if b == b"\x1d":  # Ctrl-]: exit
                        break
                    sock.sendall(b)
            finally:
                termios.tcsetattr(fd, termios.TCSADRAIN, old_attrs)
        elif sys.stdin.isatty():
            # Windows console: msvcrt gives us unbuffered key reads without
            # needing the ReadConsole mode dance. Ctrl-C is delivered as a
            # plain \x03 character (no ISIG to worry about) and forwarded to
            # the device, same as the posix branch; exit is Ctrl-].
            import msvcrt

            while True:
                if msvcrt.kbhit():
                    ch = msvcrt.getwch()
                    if ch in ("\x00", "\xe0"):  # arrow/function key prefix
                        msvcrt.getwch()  # discard the code — not typeable on NSH anyway
                        continue
                    if ch == "\x1d":  # Ctrl-]: exit
                        break
                    sock.sendall(ch.encode("utf-8", "replace"))
                else:
                    time.sleep(0.02)  # kbhit is a poll — don't spin the core
        else:
            # Piped stdin: line-based forwarding, no tty to reconfigure.
            for line in sys.stdin:
                sock.sendall(line.encode("utf-8", "replace"))
    except OSError as e:
        # Server dropped the connection (e.g. its serial write path died);
        # exit cleanly instead of dumping a traceback into the console.
        logger.error("connection lost: %s", e)
    finally:
        sock.close()
        if logfile is not None:
            logfile.close()


def _open_log(capture: str | None = None):
    """Session log in _LOG_DIR (/tmp on Linux and macOS, %TEMP% on Windows)."""
    name = f"uarthub_{datetime.now():%Y%m%d_%H%M%S}.log"
    if capture is None:
        path = os.path.join(_LOG_DIR, name)
    elif os.path.isdir(capture):
        path = os.path.join(capture, name)
    else:
        path = capture
    try:
        f = open(path, "ab")
    except OSError as e:
        logger.warning("not saving a log file (%s: %s)", path, e)
        return None
    logger.info("saving log to %s", path)
    return f


if __name__ == "__main__":
    raise SystemExit(main())
