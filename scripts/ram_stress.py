#!/usr/bin/env python3
# Copyright (c) 2026, the FlipperEmu contributors
# SPDX-License-Identifier: BSD-3-Clause
"""Sub-GHz Read under memory pressure (Flipware roadmap 2.5).

    scripts/ram_stress.py path/to/flipper-z-f7-update-local.tgz

Boots a throwaway device with BinRAW, Autosave and "Delete Old Signals" on,
opens an RPC session that mirrors the screen (as qFlipper does), starts the
Sub-GHz app through it, enters Read and puts 50 signals on the air (every
fifth an unknown one, for BinRAW).  The firmware must not crash or restart,
the app must still run afterwards, and captures must have been saved (that
Read was entered and heard them).  The lowest free heap is printed as a
`RAM: ...` line, and with --min-low it must be at least that: whether a
firmware with too little headroom crashes in a given run is chance.

Exit status 0 = pass.
"""
import argparse
import os
import pathlib
import random
import re
import shutil
import subprocess
import sys
import tempfile
import time

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import check_limit  # noqa: E402
from fe_cli import FlipperCli, usb_endpoint  # noqa: E402
from fe_fuzz import pb  # noqa: E402
from fe_monitor import Monitor  # noqa: E402
from files_check import Bench, CRASH, ROOT, check, results  # noqa: E402

SIGNALS = 50
SAVED_AT_LEAST = 10
SETTINGS = """Filetype: Flipper SubGhz Last Setting File
Version: 3
Frequency: 433920000
Preset: 1
ProtocolNames: true
Hopping: false
IgnoreFilter: 0
Filter: 1026
RSSI: -90.000000
RemoveDuplicates: false
Repeater: 0
Autosave: true
DelOldSignals: {delete_old}
"""
# PB.Main's requests (flipper.proto) and the OK button
APP_START, SCREEN_START, INPUT = 16, 20, 23
OK, PRESS, RELEASE, SHORT = 4, 0, 1, 2


class Mirror:
    """An RPC session with the screen stream on.  What it sends is read and
    dropped: unread, the firmware would wait for room in the port."""

    def __init__(self, b):
        m = Monitor(str(b.dir / "monitor.sock"))
        try:
            self.cli = FlipperCli(usb_endpoint(m))
        finally:
            m.close()
        self.cli.write(b"\r")
        self.cli.read_until_prompt(15)
        self.cli.write(b"start_rpc_session\r")
        self.number = self.received = 0
        self.pump(1)
        self.send(SCREEN_START)
        self.pump(2)

    def send(self, field, body=b""):
        self.number += 1
        msg = pb(1, self.number) + pb(field, body)
        size, head = len(msg), b""
        while size > 0x7F:
            head, size = head + bytes([size & 0x7F | 0x80]), size >> 7
        self.cli.write(head + bytes([size]) + msg)

    def pump(self, seconds):
        end = time.time() + seconds
        while time.time() < end:
            self.cli._fill(0.05)
            self.received += len(self.cli.buf)
            self.cli.buf = b""

    def press_ok(self):
        for kind in (PRESS, SHORT, RELEASE):
            self.send(INPUT, pb(1, OK) + (pb(2, kind) if kind else b""))
            self.pump(0.15)


def signal(rng, i):
    """The words of `flipperemu subghz` for the i-th signal"""
    if i % 5 != 4:
        return ["princeton", hex(rng.randrange(1 << 24))]
    edges = []
    for _ in range(200):
        edges += [f"+{rng.choice((200, 400, 600))}",
                  f"-{rng.choice((200, 400, 600))}"]
    return ["raw", *edges, "-30000"]


def broken(log):
    return log.count("Startup complete") > 1 or bool(CRASH.search(log))


def stress(b):
    """Read, and the signals: (how many were sent, the screen bytes seen)"""
    mirror = Mirror(b)
    sent = 0
    try:
        mirror.send(APP_START, pb(1, b"Sub-GHz"))
        mirror.pump(5)
        mirror.press_ok()
        mirror.pump(4)
        rng = random.Random(7)
        for i in range(SIGNALS):
            p = subprocess.Popen(
                [sys.executable, str(ROOT / "flipperemu"), "-d", b.name,
                 "subghz", "--quiet", *signal(rng, i)],
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL)
            while p.poll() is None:
                mirror.pump(0.2)
            mirror.pump(0.8)
            sent += p.returncode == 0
            if broken(b.uart_text()):
                break
        return sent, mirror.received
    except (OSError, ConnectionError, TimeoutError) as e:
        print(f"        the RPC session ended: {e}", flush=True)
        return sent, mirror.received
    finally:
        mirror.cli.close()


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("firmware")
    ap.add_argument("--timeout", type=float, default=120.0,
                    help="seconds to wait for the firmware to start")
    ap.add_argument("--no-delete-old", action="store_true",
                    help="leave \"Delete Old Signals\" off (the history fills)")
    ap.add_argument("--min-low", type=int, default=0,
                    help="the free heap that must never be gone below")
    ap.add_argument("--keep", action="store_true",
                    help="keep the throwaway device")
    args = ap.parse_args()
    check_limit.arm(900)

    b = Bench(f"ramst-{int(time.time())}-{os.getpid()}", args.firmware,
              args.timeout)
    try:
        if check("boot: 'Startup complete'",
                 b.start(first=True), b.uart_text()[-2000:]):
            b.fe("wait", "--timeout", args.timeout)
            with tempfile.TemporaryDirectory() as tmp:
                settings = pathlib.Path(tmp) / "last_subghz.settings"
                settings.write_text(SETTINGS.format(
                    delete_old="false" if args.no_delete_old else "true"))
                code, text = b.fe("push", settings,
                                  "/ext/subghz/assets/last_subghz.settings")
            check("the settings are on the card", code == 0, text)

            sent, screen = stress(b)
            time.sleep(2)
            log = b.uart_text()
            ok = check(f"no crash and no restart with {SIGNALS} signals",
                       not broken(log), log[log.find("[CRASH]"):][:600]
                       if "[CRASH]" in log else log[-2000:])
            if ok:
                check(f"all {SIGNALS} signals went on the air",
                      sent == SIGNALS, f"sent: {sent}")
                check("the screen was mirrored", screen > 1024, f"{screen} B")
                code, text = b.fe("cli", "--timeout", "10", "--",
                                  "loader info")
                check("the Sub-GHz app still runs",
                      'Application "Sub-GHz" is running' in text, text)
                code, text = b.fe("cli", "--timeout", "10", "--", "free")
                low = re.search(r"Minimum heap size: (\d+)", text)
                if check("`free` answers", low, text):
                    print(f"RAM: lowest free heap: {low[1]} B", flush=True)
                    if args.min_low:
                        check(f"the free heap stayed at {args.min_low} B or "
                              "more", int(low[1]) >= args.min_low,
                              f"lowest: {low[1]} B")
                code, text = b.fe("ls", "/ext/subghz/Autosave")
                saved = sum(line.endswith(".sub")
                            for line in text.splitlines())
                print(f"captures saved: {saved} of {sent}", flush=True)
                check(f"{SAVED_AT_LEAST} captures or more were saved",
                      saved >= SAVED_AT_LEAST, text[-1000:])
            else:
                low = re.search(r"heap watermark: (\d+)", log)
                print(f"RAM: lowest free heap: {low[1] if low else '?'} B "
                      f"(at the crash, after {sent} signals)", flush=True)
    finally:
        b.stop()
        if not args.keep:
            shutil.rmtree(b.dir, ignore_errors=True)
    bad = [label for label, ok in results if not ok]
    print(f"{len(results) - len(bad)} of {len(results)} checks passed")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
