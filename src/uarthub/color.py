# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Junbo Zheng

"""Colorize serial log lines by level (uarthub/uarthubd --color).

Two rules, tried in order:

1. Single-letter level after a timestamp and pid, e.g.
   "12/31 00:07:16.590454 47 E ap poll_charge: ..." (also with a prompt
   before it, space-padded pids, a tid, or a 2026-12-31 date):

       E, F, A, C   red        W   yellow        I   green        D   default
       V   gray

2. Otherwise the first level keyword in the line, matched case-insensitively
   as a whole word (so "stderr" / "errno" don't count); "[INFO] got error 5"
   is an info line:

       error, err, fatal, crit, critical, alert, emerg   red
       warning, warn                                     yellow
       info                                              green
       debug                                             gray
"""

import re

RESET = b"\x1b[0m"

# One alternation, so search() returns the leftmost keyword in the line; the
# matching group picks the color.
_LEVEL_RE = re.compile(
    rb"\b(?:"
    rb"(error|err|fatal|critical|crit|alert|emerg)"
    rb"|(warning|warn)"
    rb"|(info)"
    rb"|(debug)"
    rb")\b",
    re.IGNORECASE,
)
RED, YELLOW, GREEN, GRAY = b"\x1b[31m", b"\x1b[33m", b"\x1b[32m", b"\x1b[90m"
_COLORS = (RED, YELLOW, GREEN, GRAY)

# [YYYY-]MM/DD HH:MM:SS[.frac] pid [tid] L  -- the letter must stand alone.
_LETTER_RE = re.compile(
    rb"(?:\d{4}[-/])?\d{2}[-/]\d{2}[ T]\d{2}:\d{2}:\d{2}(?:[.,]\d+)?"
    rb"(?:\s+\d+){1,2}\s+([VDIWEFAC])(?=\s)"
)
# D maps to None: default color, but it still stops the keyword search below
# so a "debug" word on a D line does not turn it gray.
_LETTER_COLORS: dict[bytes, bytes | None] = {
    b"E": RED,
    b"F": RED,
    b"A": RED,
    b"C": RED,
    b"W": YELLOW,
    b"I": GREEN,
    b"D": None,
    b"V": GRAY,
}

# How long a partial line is held back before it is written uncolored: long
# enough to join a log line split across reads, short enough that prompts and
# typed echo still feel instant.
HOLD = 0.03

# Bound on how much of a newline-less line is kept for keyword matching.
_MAX_LINE = 4096


def level_color(line: bytes) -> bytes | None:
    """ANSI color for the line's level (see module doc), else None."""
    m = _LETTER_RE.search(line)
    if m:
        return _LETTER_COLORS[m.group(1)]
    m = _LEVEL_RE.search(line)
    return _COLORS[m.lastindex - 1] if m else None


class LineColorizer:
    """Stateful byte-stream colorizer; feed() raw chunks, write what it returns.

    Complete lines are colored as a whole. A trailing partial line is held
    back (`pending`) so the keyword can be seen before anything is written;
    the caller calls flush() once the stream goes idle, which writes the
    partial line as-is so prompts and interactive echo still show up. If the
    rest of that line later reveals a keyword, the rest gets colored.
    """

    def __init__(self) -> None:
        self._pending = b""  # held back, not yet written
        self._written = b""  # part of the current line already written
        self._color: bytes | None = None  # color of the written part

    @property
    def pending(self) -> bool:
        return bool(self._pending)

    def feed(self, data: bytes) -> bytes:
        buf = self._pending + data
        self._pending = b""
        out = []
        while True:
            nl = buf.find(b"\n")
            if nl < 0:
                break
            out.append(self._emit(buf[: nl + 1], end=True))
            buf = buf[nl + 1 :]
        self._pending = buf
        return b"".join(out)

    def flush(self) -> bytes:
        part, self._pending = self._pending, b""
        return self._emit(part, end=False) if part else b""

    def _emit(self, part: bytes, end: bool) -> bytes:
        line = (self._written + part)[-_MAX_LINE:]
        color = self._color or level_color(line)
        body = part.rstrip(b"\r\n") if end else part
        eol = part[len(body) :]
        if end:
            self._written, self._color = b"", None
        else:
            self._written, self._color = line, color
        if color and body:
            # Reset before the line ending, so the color never bleeds into
            # the next line or the user's typing.
            return color + body + RESET + eol
        return body + eol
