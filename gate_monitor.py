#!/usr/bin/env python3
"""
Measure the PA gate with the Raspberry Pi's own GPIO (no scope, no RF access).

Wiring (3.3 V logic on both sides):
    USRP J5 GPIO_0 (pin 2) --[1 kOhm]--> Pi header pin 11 (GPIO17)
    USRP J5 GND    (pin 6) ------------> Pi header pin 9  (GND)
Never connect the USRP 3.3 V pins (1/7) or anything 5 V to the Pi.

Uses kernel edge timestamps (libgpiod v2). Interrupt latency means a few us of
jitter per edge, so this is good for: gate switching yes/no, stuck high,
gate width / period / duty to ~+-5 us. It says NOTHING about gate-vs-RF timing.

    python3 gate_monitor.py                 # GPIO17, report every 1 s, forever
    python3 gate_monitor.py --duration 30
    python3 gate_monitor.py --expect-width 50e-6 --expect-period 500e-6
"""
import argparse
import datetime
import signal
import statistics
import sys
import time

import gpiod
from gpiod.line import Bias, Direction, Edge, Value


def find_line(name):
    for path in sorted(p for p in __import__("glob").glob("/dev/gpiochip*")):
        try:
            with gpiod.Chip(path) as c:
                return path, c.line_offset_from_id(name)
        except (OSError, ValueError):
            continue
    sys.exit(f"no GPIO line named {name}")


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--line", default="GPIO17", help="Pi line name (default GPIO17 = header pin 11)")
    p.add_argument("--duration", type=float, default=0, help="seconds, 0 = until Ctrl-C")
    p.add_argument("--interval", type=float, default=1.0, help="report period, s")
    p.add_argument("--expect-width", type=float, help="expected gate high time, s")
    p.add_argument("--expect-period", type=float, help="expected PRI, s")
    p.add_argument("--tol", type=float, default=5e-6, help="tolerance for expectations, s")
    a = p.parse_args()

    chip, off = find_line(a.line)
    req = gpiod.request_lines(
        chip, consumer="gate_monitor", event_buffer_size=1024,
        config={off: gpiod.LineSettings(direction=Direction.INPUT, edge_detection=Edge.BOTH,
                                        bias=Bias.PULL_DOWN,
                                        event_clock=gpiod.line.Clock.MONOTONIC)})
    print(f"[mon] {chip} line {off} ({a.line}), pull-down, both edges. "
          f"level now: {'HIGH' if req.get_value(off) == Value.ACTIVE else 'low'}")

    running = [True]
    signal.signal(signal.SIGTERM, lambda *_: running.__setitem__(0, False))

    t_end = time.monotonic() + a.duration if a.duration else None
    last_rise = last_edge_type = None
    widths, periods = [], []           # this interval
    all_w, all_p = [], []
    seq_err = 0
    t_rep = time.monotonic() + a.interval
    try:
        while running[0] and (t_end is None or time.monotonic() < t_end):
            if req.wait_edge_events(datetime.timedelta(seconds=0.05)):
                for ev in req.read_edge_events(1024):
                    t = ev.timestamp_ns * 1e-9
                    rising = ev.event_type == ev.Type.RISING_EDGE
                    if last_edge_type is not None and rising == last_edge_type:
                        seq_err += 1   # missed an edge (buffer overrun / glitch)
                        if rising:
                            last_rise = None
                    if rising:
                        if last_rise is not None:
                            periods.append(t - last_rise)
                        last_rise = t
                    elif last_rise is not None:
                        widths.append(t - last_rise)
                    last_edge_type = rising
            if time.monotonic() >= t_rep:
                t_rep += a.interval
                lvl = "HIGH" if req.get_value(off) == Value.ACTIVE else "low"
                if not widths and not periods:
                    hint = "STUCK HIGH" if lvl == "HIGH" else "no edges (not switching / wrong wire)"
                    print(f"[mon] 0 pulses | level {lvl} -> {hint}")
                else:
                    w = statistics.median(widths) if widths else float("nan")
                    pr = statistics.median(periods) if periods else float("nan")
                    print(f"[mon] {len(widths):5d} pulses | width med {w*1e6:7.2f} us "
                          f"(min {min(widths, default=0)*1e6:.2f} max {max(widths, default=0)*1e6:.2f}) "
                          f"| period med {pr*1e6:8.2f} us | duty {w/pr*100:5.2f}% "
                          f"| missed-edge {seq_err}")
                all_w += widths; all_p += periods
                widths, periods = [], []
    except KeyboardInterrupt:
        pass
    finally:
        all_w += widths; all_p += periods
        req.release()

    if not all_w:
        print("[mon] SUMMARY: no complete gate pulses seen")
        return 1
    w, pr = statistics.median(all_w), statistics.median(all_p) if all_p else float("nan")
    print(f"[mon] SUMMARY: {len(all_w)} pulses, width {w*1e6:.2f} us, period {pr*1e6:.2f} us, "
          f"duty {w/pr*100:.2f}%, missed-edge {seq_err}")
    ok = True
    if a.expect_width is not None and abs(w - a.expect_width) > a.tol:
        print(f"[mon] FAIL width: expected {a.expect_width*1e6:.2f} us"); ok = False
    if a.expect_period is not None and abs(pr - a.expect_period) > a.tol:
        print(f"[mon] FAIL period: expected {a.expect_period*1e6:.2f} us"); ok = False
    if a.expect_width is not None or a.expect_period is not None:
        print("[mon] PASS" if ok else "[mon] FAIL")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
