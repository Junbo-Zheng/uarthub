# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Junbo Zheng

"""Unit tests for the --color log-level colorizer."""

import pytest

from uarthub.color import RESET, LineColorizer, level_color

RED, YELLOW, GREEN, GRAY = b"\x1b[31m", b"\x1b[33m", b"\x1b[32m", b"\x1b[90m"


@pytest.mark.parametrize(
    "line, color",
    [
        (b"[ERROR] boom", RED),
        (b"sensor: err -5", RED),
        (b"Err: bad crc", RED),
        (b"ERR timeout", RED),
        (b"[WARN] low battery", YELLOW),
        (b"Warning: retry", YELLOW),
        (b"[INFO] boot ok", GREEN),
        (b"Info: x", GREEN),
        (b"[DEBUG] reg=0x1", GRAY),
        (b"nsh> ls", None),
        (b"redirect to stderr", None),  # whole words only
        (b"errno=2 errors", None),
        (b"information", None),
        (b"[INFO] got error 5", GREEN),  # first keyword wins
        (b"[DEBUG] warn: x", GRAY),
        (b"boot: Error then info", RED),
        (b"[FATAL] oops", RED),
        (b"[CRIT] x", RED),
        (b"critical: y", RED),
        (b"[ALERT] z", RED),
        (b"[EMERG] w", RED),
        (b"criteria alerted", None),
        # timestamp + pid + single-letter level
        (b"12/31 00:07:16.590454 47 E ap poll_charge: healthd state:0", RED),
        (b"12/31 00:07:16.533325  3 I ap soft_gauge: period:210000", GREEN),
        (b"12/31 00:07:16.587524 50 D ap kvstore_monitor: mirrored", None),
        (b"12/31 00:07:16.587524 50 W ap low", YELLOW),
        (b"ap> 12/31 00:07:16.533325  3 I ap soft_gauge_get_period_time", GREEN),
        (b"12/31 00:07:10.507263 89 E ap [storage]: dump: info", RED),
        (b"12-31 00:06:22.984 1234 5678 I tag: logcat", GREEN),
        (b"2026-12-31 00:06:22.984 57 W ap x", YELLOW),
        (b"12/31 00:06:22.984619 57 Iap", None),  # letter must stand alone
        (b"I am here", None),  # bare letters elsewhere don't count
    ],
)
def test_level_color(line, color):
    assert level_color(line) == color


def test_full_lines_colored_reset_before_eol():
    c = LineColorizer()
    out = c.feed(b"[ERROR] a\r\nplain\n[info] b\n")
    assert out == (
        RED
        + b"[ERROR] a"
        + RESET
        + b"\r\nplain\n"
        + GREEN
        + b"[info] b"
        + RESET
        + b"\n"
    )
    assert not c.pending


def test_split_line_is_joined_before_coloring():
    c = LineColorizer()
    assert c.feed(b"12:00 [ER") == b""
    assert c.pending
    assert c.feed(b"ROR] x\n") == RED + b"12:00 [ERROR] x" + RESET + b"\n"


def test_flush_writes_partial_line_then_colors_rest():
    c = LineColorizer()
    c.feed(b"nsh> ")
    assert c.flush() == b"nsh> "
    assert not c.pending
    # Rest of the same line reveals a keyword: only the rest is colored.
    assert c.feed(b"cmd error\n") == RED + b"cmd error" + RESET + b"\n"
    # Next line starts fresh.
    assert c.feed(b"ok\n") == b"ok\n"


def test_flush_keeps_color_for_continuation():
    c = LineColorizer()
    c.feed(b"[warn] partial")
    assert c.flush() == YELLOW + b"[warn] partial" + RESET
    assert c.feed(b" more\n") == YELLOW + b" more" + RESET + b"\n"


def test_blank_and_uncolored_passthrough():
    c = LineColorizer()
    assert c.feed(b"\n\r\nhello\n") == b"\n\r\nhello\n"
    assert c.flush() == b""
