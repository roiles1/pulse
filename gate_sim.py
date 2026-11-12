#!/usr/bin/env python3
"""
Drive a known pulse train on a Pi GPIO line, to self-test gate_monitor.py
without the USRP or any RF.

Wiring (jumper, Pi header to Pi header):
    Pi header pin 13 (GPIO27) -----> Pi header pin 11 (GPIO17)

Then run gate_monitor.py on GPIO17 in another terminal and check it reports
back the width/period you asked for here.

IMPORTANT: disconnect the USRP gate wire from pin 11 first. If the USRP is
still driving GPIO_0 into pin 11 while this script drives pin 13 into it, two
outputs fight over one net. The 1 kOhm series resistor keeps that from
destroying anything, but the readings are meaningless.

Timing comes from userspace, so it is only good to a few hundred us. That is
deliberate: this validates gate_monitor's width/period/duty arithmetic and its
stuck-high / no-edge detection, NOT microsecond accuracy. Use defaults
(5 ms / 50 ms = 10 % duty) and expect gate_monitor to agree within ~1 %.

    python3 gate_sim.py                          # 5 ms / 50 ms, until Ctrl-C
    python3 gate_sim.py --duration 30
    python3 gate_sim.py --width 1e-3 --period 20e-3   # 5 % duty
    python3 gate_sim.py --stuck-high              # exercise the STUCK HIGH path
"""
import argparse
import glob
import os
import signal
import statistics
import sys
import time

import gpiod
from gpiod.line import Direction, Value


def try_realtime():
    """Same trick chirp_tx.py uses. Without it the falling edge jitters by
    several ms, because the scheduler preempts us mid-pulse."""
    try:
        os.sched_setscheduler(0, os.SCHED_FIFO, os.sched_param(60))
        print("[rt] SCHED_FIFO priority 60 set")
    except (PermissionError, AttributeError):
        print("[rt] no permission for real-time priority — pulse widths will jitter.")
        print("     For tighter edges run:  sudo python3 gate_sim.py ...")


def find_line(name):
    for path in sorted(glob.glob("/dev/gpiochip*")):
        try:
            with gpiod.Chip(path) as c:
                return path, c.line_offset_from_id(name)
        except (OSError, ValueError):
            continue
    sys.exit(f"no GPIO line named {name}")


def sleep_until(deadline):
    """Sleep most of the way, then busy-wait. time.sleep alone overshoots by
    ~1 ms, which is 20 % of a 5 ms pulse."""
    remaining = deadline - time.perf_counter()
    if remaining > 1.5e-3:
        time.sleep(remaining - 1e-3)
    while time.perf_counter() < deadline:
        pass


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--line", default="GPIO27", help="Pi line to drive (default GPIO27 = header pin 13)")
    p.add_argument("--width", type=float, default=5e-3, help="high time, s")
    p.add_argument("--period", type=float, default=50e-3, help="period, s")
    p.add_argument("--duration", type=float, default=0, help="seconds, 0 = until Ctrl-C")
    p.add_argument("--stuck-high", action="store_true",
                   help="hold the line high instead of pulsing (tests the STUCK HIGH path)")
    a = p.parse_args()

    if a.width >= a.period:
        sys.exit(f"width {a.width*1e3:.2f} ms must be less than period {a.period*1e3:.2f} ms")
    if a.width < 1e-3:
        print(f"[sim] WARNING: {a.width*1e6:.0f} us pulses are beyond userspace timing; "
              f"expect heavy jitter. Use >= 1 ms.")

    try_realtime()

    chip, off = find_line(a.line)
    req = gpiod.request_lines(
        chip, consumer="gate_sim",
        config={off: gpiod.LineSettings(direction=Direction.OUTPUT,
                                        output_value=Value.INACTIVE)})

    running = [True]
    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, lambda *_: running.__setitem__(0, False))

    try:
        if a.stuck_high:
            req.set_value(off, Value.ACTIVE)
            print(f"[sim] {chip} line {off} ({a.line}) held HIGH. Ctrl-C to stop.")
            t_end = time.perf_counter() + a.duration if a.duration else None
            while running[0] and (t_end is None or time.perf_counter() < t_end):
                time.sleep(0.05)
            return 0

        print(f"[sim] {chip} line {off} ({a.line}): {a.width*1e3:.3f} ms high every "
              f"{a.period*1e3:.3f} ms ({a.width/a.period*100:.2f} % duty). Ctrl-C to stop.")

        widths, periods = [], []
        t0 = time.perf_counter()
        t_end = t0 + a.duration if a.duration else None
        n = 0
        last_rise = None
        while running[0] and (t_end is None or time.perf_counter() < t_end):
            rise = t0 + n * a.period
            sleep_until(rise)
            req.set_value(off, Value.ACTIVE)
            t_hi = time.perf_counter()
            sleep_until(rise + a.width)
            req.set_value(off, Value.INACTIVE)
            t_lo = time.perf_counter()

            widths.append(t_lo - t_hi)
            if last_rise is not None:
                periods.append(t_hi - last_rise)
            last_rise = t_hi
            n += 1
    except KeyboardInterrupt:
        pass
    finally:
        req.set_value(off, Value.INACTIVE)   # never leave a PA gate asserted
        req.release()

    if not widths:
        print("[sim] no pulses emitted")
        return 1
    w, pr = statistics.median(widths), statistics.median(periods) if periods else float("nan")
    print(f"[sim] emitted {len(widths)} pulses | width med {w*1e3:.3f} ms "
          f"(min {min(widths)*1e3:.3f} max {max(widths)*1e3:.3f}) "
          f"| period med {pr*1e3:.3f} ms | duty {w/pr*100:.2f} %")
    print(f"[sim] asked for {a.width*1e3:.3f} ms / {a.period*1e3:.3f} ms — "
          f"gate_monitor should report close to the emitted figures above, not the asked ones.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
