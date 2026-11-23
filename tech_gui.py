#!/usr/bin/env python3
"""
Technician GUI server for the B206mini LFM chirp transmitter + HackRF spectrum.

Serves tech_gui.html at http://localhost:8800 and drives the hardware:

    GET  /api/status                     -> TX state, params, underruns, log tail
    POST /api/flash    {params}          -> (re)start chirp_tx.py with new params
                                            ("Update & Re-flash" = same endpoint:
                                            stops the running TX, flashes again)
    POST /api/stop                       -> stop transmitting
    POST /api/probe                      -> quick USRP presence check
    GET  /api/spectrum?center_mhz=&lna=&vga=  -> one HackRF capture: spectrum dB
                                            bins + blind pulse measurement

The user sets PULSE WIDTH (0.3..50 us) and DUTY (0.1..10 %); the PRF is derived
here from the pulse in whole 25 MS/s samples, so the duty the radio really sends
never goes over 10 %. Those two limits are hard (client requirement, 2026-11-21)
and are enforced again inside chirp_tx.py and gate_stream.py. LFM profile:
up, down or constant frequency.

Run from a terminal (auto-opens the browser):

    ~/radioconda/bin/python3 tech_gui.py

TX uses the isolated b206 conda env; the server itself needs numpy (radioconda).
Override interpreters with PULSE_B206_PY / PULSE_RC_PY if your setup differs.
"""
import atexit
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import math
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs

import numpy as np

HERE = os.path.dirname(os.path.abspath(__file__))
PORT = 8800
TX_LOG = os.path.join(tempfile.gettempdir(), "tech_gui_tx.log")
CAP_IQ = os.path.join(tempfile.gettempdir(), "tech_gui_cap.iq")


def _pick_python(env_var, *candidates):
    v = os.environ.get(env_var)
    if v:
        return v
    for c in candidates:
        if c and os.path.exists(c):
            return c
    return shutil.which("python3") or sys.executable


B206_PY = _pick_python("PULSE_B206_PY",
                       os.path.expanduser("~/radioconda/envs/b206/bin/python3"))

# Inputs and their allowed ranges. pulse_us and duty_pct are the client's HARD
# limits (never more than 50 us, never more than 10 % duty); the PRF is derived.
LIMITS = {
    "freq_mhz": (70.0, 6000.0),      # B206mini tuning range
    "bw_mhz":   (0.0, 20.0),         # validated chirp BW cap
    "pulse_us": (0.3, 50.0),
    "duty_pct": (0.1, 10.0),
    "gain":     (0.0, 89.75),
    "amp":      (0.05, 1.0),
}
CHIRP_DIRS = ("up", "down", "const")
TX_RATE = 25e6
# Measured on this Pi 2026-11-12: gated bursts are defect-free to 9 kHz and
# break at 10 kHz; the host plateaus at ~8200 timed send() calls/s regardless of
# PRF. This caps the BURST rate, not the pulse rate — batch gating puts many
# pulses in one burst, which is how a 200 kHz pulse train gets gated at all.
GATE_PRF_CLEAN_MAX = 9000.0
GATE_SEND_CEILING = 8200
# Above that PRF, per-pulse gating switches to gate_stream.py, which packs many
# burst packets into each USB transfer. 1575 transfers/s is verified (200 kHz,
# 0.5 us gate); the cap below is a conservative guess, not a measured limit.
PACKED_MAX_FRAME = 8176         # largest single burst packet (UHD's B200 frame size)
# USB transfer size for gate_stream.py. 16000 B halves the transfers/s; with it
# (and gate_stream's status-reader limit + 50 ms queue) 0.32 us at 312.5 kHz ran
# 5 min with 0 skipped slots, 2026-11-23.
PACKED_XFER_BYTES = 16000
RF_EXIT_US = 1.48               # gate_stream.RF_EXIT_DELAY
# Was a 5000/s guess. 0.3 us at 333 kHz needs ~10.1k transfers/s and ran on the
# scope 2026-11-21 (gate followed every pulse it was looked at); a soak test with
# the Pi gap counter has not been done yet, so the GUI warns above 5000/s.
PACKED_XFERS_MAX = 12000.0
PACKED_XFERS_SOAKED = 5000.0

# ---- Pi gate (pi_gate.py): PA gate on Pi pin 13, triggered by USRP GPIO_0 on pin 11 ----
# Measured 2026-11-20/21 on the scope: 0.3 us at 333 kHz and 50 us at 2 kHz, gate
# opens ~0.1 us after GPIO_0 rises when the burst starts with leading zeros.
PI_GATE_LOG = os.path.join(tempfile.gettempdir(), "tech_gui_pigate.log")
PI_PY = sys.executable or shutil.which("python3")
FPGA_PIPE_US = 1.32             # gate_stream.FPGA_TX_PIPE
PI_RISE_MARGIN_US = 0.16        # gate may not rise earlier than this (pi_gate filter + overhead 0.145)
PI_PRF_MIN = 20.0               # user's choice 2026-11-23 (= 50 us at 0.1 %).
                                # Scope-tested 20 kHz .. 312.5 kHz so far
PI_GAP_MIN_US = 0.1             # GPIO_0 must be low this long between bursts
PI_SHIFT_MAX_US = 5.0           # Gate shift knob range, +- us
PI_CAL_US = 2.15                # pi_gate.CAL_US, measured 2026-11-23 against the detector

state = {"tx": None, "params": None, "streaming": False, "pi": None, "pi_error": None}
hackrf_lock = threading.Lock()
tx_lock = threading.RLock()     # flash / stop / watchdog never interleave


# ---------------- TX process management ----------------
def _kill(proc):
    if proc and proc.poll() is None:
        try:
            proc.terminate()
            proc.wait(timeout=3)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass


def tail(path, nchars=600):
    try:
        with open(path, "rb") as f:
            f.seek(0, 2)
            f.seek(max(0, f.tell() - nchars))
            return f.read().decode(errors="ignore").strip()
    except OSError:
        return ""


def _log_contains(path, needle):
    try:
        with open(path, "r", errors="ignore") as f:
            return needle in f.read()
    except OSError:
        return False


def stop_tx():
    with tx_lock:
        _stop_usrp()
        _stop_pi()


def _stop_pi():
    """Stop pi_gate.py with SIGTERM so it releases the pins low. Always AFTER the
    USRP, so the RF never runs without its gate."""
    _kill(state["pi"])
    state["pi"] = None
    try:
        subprocess.run(["pkill", "-TERM", "-f", r"python[0-9.]* .*pi_gate\.py run"],
                       capture_output=True)
    except FileNotFoundError:
        pass


def _stop_usrp():
    # NEVER kill chirp_tx while UHD is writing FX3 firmware / FPGA — interrupting
    # the load wedges the device until it is physically replugged.
    proc = state["tx"]
    if proc and proc.poll() is None:
        deadline = time.time() + 25
        while time.time() < deadline:
            log = tail(TX_LOG, 4000)
            if (state["streaming"] or "transmitting" in log
                    or ("Loading firmware" not in log and "Loading FPGA" not in log)):
                break
            if proc.poll() is not None:
                break
            time.sleep(0.5)
    _kill(proc)
    state["tx"] = None
    state["params"] = None
    state["streaming"] = False
    try:
        subprocess.run(["pkill", "-f", r"python[0-9.]* .*(chirp_tx|gate_stream)\.py"],
                       capture_output=True)
    except FileNotFoundError:
        pass


def validate(p):
    out = {}
    for k, (lo, hi) in LIMITS.items():
        try:
            v = float(p[k])
        except (KeyError, TypeError, ValueError):
            return None, f"missing/bad parameter: {k}"
        eps = 1e-9 * max(1.0, abs(hi))
        if not (lo - eps <= v <= hi + eps):
            return None, f"{k}={v} outside allowed range {lo}..{hi}"
        out[k] = v
    # Pulse in whole samples (40 ns at 25 MS/s; 0.3 us -> 0.32 us), then the
    # SHORTEST period in whole samples that keeps duty <= the requested duty.
    n_p = max(2, int(round(out["pulse_us"] * 1e-6 * TX_RATE)))
    if n_p / TX_RATE * 1e6 > LIMITS["pulse_us"][1] + 1e-9:
        n_p -= 1
    n_pri = math.ceil(n_p * 100.0 / out["duty_pct"] - 1e-9)
    out["pulse_req_us"] = out["pulse_us"]
    out["pulse_us"] = n_p / TX_RATE * 1e6
    out["prf_hz"] = TX_RATE / n_pri
    out["duty_pct"] = n_p / n_pri * 100.0             # what is really sent, <= request
    if out["prf_hz"] > 333334.0:
        return None, f"PRF {out['prf_hz']:.0f} Hz is above 333 kHz"
    d = p.get("chirp_dir", "up")
    if d not in CHIRP_DIRS:
        return None, f"chirp_dir must be one of {CHIRP_DIRS}"
    out["chirp_dir"] = d
    if d == "const":
        out["bw_mhz"] = 0.0
    if out["bw_mhz"] * 1e6 > TX_RATE:
        return None, f"chirp BW {out['bw_mhz']} MHz exceeds TX rate {TX_RATE/1e6} MS/s"
    pulse_us = out["pulse_us"]

    if p.get("pi_gate"):
        return validate_pi_gate(out, p)

    # ---- PA gate (optional) ----
    out["gate"] = bool(p.get("gate"))
    if out["gate"] and p.get("gate_kind") == "batch":
        # One burst carries N pulses, so the host sends one command per BATCH.
        # The ceiling applies to the BATCH rate, not the pulse rate — which is
        # how a 200 kHz pulse train can be gated at all.
        try:
            nb = int(p.get("gate_batch", 40))
            bp_us = float(p.get("batch_period_us", 1000.0))
        except (TypeError, ValueError):
            return None, "bad batch parameters"
        if nb < 2:
            return None, "pulses per batch must be at least 2"
        if bp_us <= 0:
            return None, "batch period must be positive"
        pri_us = 1e6 / out["prf_hz"]
        gate_us = (pri_us - pulse_us) + nb * pri_us
        if gate_us >= bp_us:
            return None, (f"batch gate {gate_us:.2f} us ({nb} pulses at {pri_us:.2f} us "
                          f"spacing) does not fit the {bp_us:.2f} us batch period. "
                          f"Raise the period or lower the batch size.")
        rate = 1e6 / bp_us
        if rate > GATE_PRF_CLEAN_MAX:
            return None, (f"{rate:.0f} gate pulses/s exceeds the measured ceiling of "
                          f"{GATE_PRF_CLEAN_MAX:.0f}/s. Raise the batch period.")
        out.update(gate_kind="batch", gate_batch=nb, batch_period_us=bp_us,
                   gate_us=gate_us, gate_factor=gate_us / pulse_us)
        return out, None

    if out["gate"]:
        out["gate_kind"] = p.get("gate_kind") or "pulse"
        gw = p.get("gate_width_us")
        if gw not in (None, "", 0):
            # explicit width wins over factor, matching chirp_tx --gate-width
            try:
                gate_us = float(gw)
            except (TypeError, ValueError):
                return None, "bad gate_width_us"
            if gate_us < pulse_us:
                return None, (f"gate width {gate_us:.3f} us is narrower than the "
                              f"{pulse_us:.3f} us pulse it is meant to cover")
            gf = gate_us / pulse_us
        else:
            try:
                gf = float(p.get("gate_factor", 10.0))
            except (TypeError, ValueError):
                return None, "bad gate_factor"
            if not (1.0 <= gf <= 100.0):
                return None, f"gate_factor {gf} outside 1..100"
            gate_us = pulse_us * gf
        # optional extension of the END of the gate, as a percentage of the pulse
        try:
            tail_pct = float(p.get("gate_tail_pct", 0.0) or 0.0)
        except (TypeError, ValueError):
            return None, "bad gate_tail_pct"
        if not (0.0 <= tail_pct <= 500.0):
            return None, f"gate tail {tail_pct}% outside 0..500"
        out["gate_base_us"] = gate_us
        out["gate_tail_us"] = pulse_us * tail_pct / 100.0
        if out["gate_tail_us"] > 0:
            # The tail counts from where the RF ends at the connector, which is
            # RF_EXIT_US after the pulse's last sample enters the radio. Same sum
            # as gate_stream.py (pulse first) and chirp_tx.py (pulse centered).
            fast = out["gate_kind"] == "pulse" and out["prf_hz"] > GATE_PRF_CLEAN_MAX
            lead_us = 0.0 if fast else (gate_us - pulse_us) / 2
            gate_us = max(gate_us, lead_us + pulse_us + RF_EXIT_US) + out["gate_tail_us"]
        pri_us = 1e6 / out["prf_hz"]
        if gate_us >= pri_us:
            return None, (f"gate {gate_us:.3f} us ({gf:g} x {pulse_us:.3f} us pulse) does "
                          f"not fit the {pri_us:.3f} us pulse spacing — consecutive gates "
                          f"would merge. Use a width under {pri_us:.3f} us.")
        out["gate_us"], out["gate_factor"] = gate_us, gf

        if out["gate_kind"] == "group":
            # Each pulse keeps its own gate; the GROUP repeats slowly so the host
            # only has to average N/group_period sends/s. The whole group is
            # pre-queued and the FPGA fires each burst off its own timestamp.
            try:
                ng = int(p.get("gate_group", 100))
                gp_us = float(p.get("group_period_us", 20000.0))
            except (TypeError, ValueError):
                return None, "bad group parameters"
            if ng < 2:
                return None, "pulses per group must be at least 2"
            span_us = ng * pri_us
            if span_us > gp_us:
                return None, (f"{ng} pulses span {span_us:.2f} us, which does not fit the "
                              f"{gp_us:.2f} us group period. Raise the period or lower "
                              f"the group size.")
            avg = ng / gp_us * 1e6
            if avg > GATE_PRF_CLEAN_MAX:
                return None, (f"{avg:.0f} bursts/s average ({ng} pulses every "
                              f"{gp_us/1000:.2f} ms) exceeds the measured host ceiling of "
                              f"{GATE_PRF_CLEAN_MAX:.0f}/s. Raise the group period, or "
                              f"put fewer pulses in each group.")
            out.update(gate_group=ng, group_period_us=gp_us)
            return out, None

        if out["prf_hz"] > GATE_PRF_CLEAN_MAX:
            # Too fast for one USB transfer per burst. gate_stream.py packs many
            # burst packets into each transfer instead (stock FPGA, verified on
            # hardware 2026-11-12 at 200 kHz), so the limit becomes transfers/s.
            n_gate = max(2, round(gate_us * 1e-6 * TX_RATE))
            per_xfer = max(1, PACKED_XFER_BYTES // (16 + 4 * n_gate))
            xfers = out["prf_hz"] / per_xfer
            if xfers > PACKED_XFERS_MAX:
                return None, (f"{xfers:.0f} USB transfers/s needed (gate of {n_gate} "
                              f"samples, {per_xfer} bursts per transfer) is above the "
                              f"{PACKED_XFERS_MAX:.0f}/s this host is trusted for. Use a "
                              f"narrower gate or a lower PRF.")
            out["gate_kind"] = "packed"
            out["allow_short_gate"] = bool(p.get("allow_short_gate"))
            min_us = pulse_us + 1.32       # gate_stream.FPGA_TX_PIPE
            if gate_us < min_us - 1e-6 and not out["allow_short_gate"]:
                return None, (f"gate {gate_us:.2f} us is under pulse + 1.32 us "
                              f"({min_us:.2f} us): the RF pulse would be cut short or "
                              f"missing. Widen the gate, or tick 'Short gate'.")
    return out, None


def validate_pi_gate(out, p):
    """PA gate made by the Pi (pi_gate.py), USRP GPIO_0 only as the trigger.
    Same sums as pi_gate.plan() and gate_stream.py, in whole 25 MS/s samples."""
    try:
        lead_pct = float(p.get("pi_lead_pct", 30))
        tail_pct = float(p.get("pi_tail_pct", 30))
        cal = float(p.get("pi_cal_us", PI_CAL_US))
        pa_on = float(p.get("pi_pa_on_us", 2.0))
        pa_off = float(p.get("pi_pa_off_us", 0.0))
        shift = float(p.get("pi_shift_us", 0.0) or 0.0)
    except (TypeError, ValueError):
        return None, "bad Pi gate number"
    if not (-PI_SHIFT_MAX_US <= shift <= PI_SHIFT_MAX_US):
        return None, f"Pi gate shift {shift} outside -{PI_SHIFT_MAX_US}..{PI_SHIFT_MAX_US} us"
    for name, v, hi in (("lead", lead_pct, 500), ("tail", tail_pct, 500), ("calibration", cal, 20),
                        ("PA turn-on", pa_on, 20), ("PA turn-off", pa_off, 20)):
        if not (0.0 <= v <= hi):
            return None, f"Pi gate {name} {v} outside 0..{hi}"
    prf = out["prf_hz"]
    if prf < PI_PRF_MIN:
        return None, (f"Pi gate needs PRF >= {PI_PRF_MIN:.0f} Hz (it uses the packed USB path, "
                      f"tested 2-333 kHz)")
    n_p = max(2, int(round(out["pulse_us"] * 1e-6 * TX_RATE)))
    pulse = n_p / TX_RATE * 1e6                       # what the radio really sends
    lead, tail = pulse * lead_pct / 100, pulse * tail_pct / 100
    n_z = max(0, math.ceil((lead + pa_on - cal - shift + PI_RISE_MARGIN_US) * TX_RATE * 1e-6
                           - 1e-6))
    zeros = n_z / TX_RATE * 1e6
    n_burst = n_z + n_p + int(round(FPGA_PIPE_US * 1e-6 * TX_RATE))
    burst = n_burst / TX_RATE * 1e6
    pri = int(round(TX_RATE / prf)) / TX_RATE * 1e6
    rf = zeros + cal
    rise, fall = rf - lead - pa_on + shift, rf + pulse + tail - pa_off + shift
    if fall <= rise:
        return None, "Pi gate would end before it starts (PA turn-off too large?)"
    if 16 + 4 * n_burst > PACKED_MAX_FRAME:
        return None, (f"USRP burst {burst:.2f} us (zeros {zeros:.2f} + pulse {pulse:.2f} + "
                      f"{FPGA_PIPE_US} us) does not fit one USB packet; max about "
                      f"{(PACKED_MAX_FRAME - 16) / 4 / TX_RATE * 1e6:.1f} us")
    if burst > pri - PI_GAP_MIN_US:
        return None, (f"USRP burst {burst:.2f} us leaves GPIO_0 low for less than "
                      f"{PI_GAP_MIN_US} us in the {pri:.2f} us period; the Pi cannot see the "
                      f"next edge. Lower the lead or PA turn-on, or the PRF.")
    if fall + 0.05 >= pri:
        return None, (f"Pi gate ends {fall:.2f} us after the trigger but the next trigger comes "
                      f"at {pri:.2f} us. Lower the tail or the PRF.")
    per_xfer = max(1, PACKED_XFER_BYTES // (16 + 4 * n_burst))
    if prf / per_xfer > PACKED_XFERS_MAX:
        return None, f"{prf / per_xfer:.0f} USB transfers/s is above {PACKED_XFERS_MAX:.0f}/s"
    out.update(gate=True, gate_kind="pigate", pi_gate=True, pi_lead_pct=lead_pct,
               pi_tail_pct=tail_pct, pi_cal_us=cal, pi_pa_on_us=pa_on, pi_pa_off_us=pa_off,
               pi_shift_us=shift,
               pulse_q_us=pulse, zeros_us=zeros, burst_us=burst, pri_us=pri,
               pi_rise_us=rise, pi_fall_us=fall, gate_us=fall - rise,
               gate_factor=(fall - rise) / pulse)
    return out, None


def _start_pi(params):
    """Start pi_gate.py and wait until it is armed. Returns an error string or None."""
    cmd = [PI_PY, "-u", os.path.join(HERE, "pi_gate.py"), "run",
           "--pulse-us", f"{params['pulse_q_us']:.4f}", "--prf", repr(params["prf_hz"]),
           "--lead-pct", str(params["pi_lead_pct"]), "--tail-pct", str(params["pi_tail_pct"]),
           "--cal-us", str(params["pi_cal_us"]), "--zeros-us", f"{params['zeros_us']:.2f}",
           "--pa-on-us", str(params["pi_pa_on_us"]),
           "--pa-off-us", str(params["pi_pa_off_us"]),
           "--shift-us", str(params.get("pi_shift_us", 0.0))]
    log = open(PI_GATE_LOG, "w")
    state["pi"] = subprocess.Popen(cmd, cwd=HERE, stdout=log, stderr=log)
    state["pi_error"] = None
    for _ in range(40):
        time.sleep(0.1)
        if state["pi"].poll() is not None:
            state["pi"] = None
            return "Pi gate failed to start: " + tail(PI_GATE_LOG, 800)
        if _log_contains(PI_GATE_LOG, "[run] running"):
            return None
    _stop_pi()
    return "Pi gate did not report running within 4 s: " + tail(PI_GATE_LOG, 800)


def parse_pi_stats():
    """Last once-a-second line from pi_gate.py."""
    txt = tail(PI_GATE_LOG, 2000)
    lines = [l for l in txt.splitlines() if l.startswith(("[run] ", "RESULT ")) and " s |" in l]
    if not lines:
        return None
    l = lines[-1]
    return {"t_s": _grab(r"([\d.]+) s \|", l, float), "triggers": _grab(r"triggers (\d+)", l),
            "gates": _grab(r"gates (\d+)", l), "gaps": _grab(r"gaps (\d+)", l),
            "diff": _grab(r"trigger-gate ([+-]\d+)", l)}


def watchdog():
    """If the Pi gate dies while the USRP transmits, stop the USRP at once: no RF
    without its gate. If the USRP stops, stop the Pi gate too."""
    while True:
        time.sleep(0.2)
        with tx_lock:
            pi, tx = state["pi"], state["tx"]
            if pi is None:
                continue
            if pi.poll() is not None:
                state["pi_error"] = ("Pi gate stopped unexpectedly, so the USRP was stopped too: "
                                     + tail(PI_GATE_LOG, 400))
                state["pi"] = None
                _stop_usrp()
            elif tx is None or tx.poll() is not None:
                _stop_pi()


def flash_tx(p):
    """Stop any running TX and start chirp_tx.py with the new params.
    Serves both first flash and 'Update & Re-flash'."""
    params, err = validate(p)
    if err:
        return {"ok": False, "error": err}
    with tx_lock:
        return _flash_locked(params)


def _flash_locked(params):
    stop_tx()
    if params.get("pi_gate"):
        err = _start_pi(params)          # gate armed BEFORE the USRP sends anything
        if err:
            return {"ok": False, "error": err}
    packed = params.get("gate") and params.get("gate_kind") in ("packed", "pigate")
    cmd = [B206_PY, "-u", os.path.join(HERE, "gate_stream.py" if packed else "chirp_tx.py")]
    if not packed:
        cmd += ["--extended"]
    cmd += ["--freq", f"{params['freq_mhz']}e6",
           "--rate", str(TX_RATE),
           "--chirp-bw", f"{params['bw_mhz']}e6",
           "--prf", repr(params["prf_hz"]),
           "--pulse-len", f"{params['pulse_us']!r}e-6",
           "--chirp-dir", "down" if params["chirp_dir"] == "down" else "up",
           "--gain", str(params["gain"]),
           "--amp", str(params["amp"])]
    if packed:
        cmd += ["--frame-bytes", str(PACKED_XFER_BYTES)]
    if params.get("pi_gate"):
        # shortest burst that lets the whole pulse out; the Pi makes the PA gate
        cmd += ["--zeros-us", f"{params['zeros_us']:.2f}"]
    elif packed:
        cmd += ["--gate-width", f"{params['gate_base_us']}e-6",
                "--gate-tail", f"{params['gate_tail_us']}e-6"]
        if params.get("allow_short_gate"):
            cmd += ["--allow-short-gate"]
    elif params.get("gate"):
        if params.get("gate_kind") == "batch":
            cmd += ["--gate", "--gate-batch", str(params["gate_batch"]),
                    "--batch-period", f"{params['batch_period_us']}e-6"]
        elif params.get("gate_kind") == "group":
            cmd += ["--gate", "--gate-width", f"{params['gate_base_us']}e-6",
                    "--gate-tail", f"{params['gate_tail_us']}e-6",
                    "--gate-group", str(params["gate_group"]),
                    "--group-period", f"{params['group_period_us']}e-6"]
        else:
            # pass the width explicitly so the GUI and chirp_tx cannot disagree
            cmd += ["--gate", "--gate-width", f"{params['gate_base_us']}e-6",
                    "--gate-tail", f"{params['gate_tail_us']}e-6"]
    log = open(TX_LOG, "w")
    state["tx"] = subprocess.Popen(cmd, cwd=HERE, stdout=log, stderr=log)
    state["params"] = params
    # wait briefly; firmware/FPGA load after replug can take 30+ s -> "pending"
    for _ in range(24):
        time.sleep(0.25)
        if state["tx"].poll() is not None:
            state["params"] = None
            detail = tail(TX_LOG, 1200)
            state["tx"] = None
            _stop_pi()
            return {"ok": False, "error": "transmitter exited during startup",
                    "detail": detail}
        if "transmitting" in tail(TX_LOG, 4000):
            state["streaming"] = True
            return {"ok": True}
    return {"ok": True, "pending": True,
            "note": "USRP initializing (loading firmware/FPGA) — up to ~30 s"}


def _grab(pat, text, cast=int):
    m = re.search(pat, text)
    return cast(m.group(1)) if m else None


def parse_tx_stats():
    """Latest per-second health line from chirp_tx. Handles BOTH shapes:

    continuous: [tx]   5.0 s sent | underflows: 0 | other events: 0
    gated:      [tx] 2734 bursts (  1.4 s of pulses) | underflows: 0
                     | late/dropped: 0 | short: 0 | other: 0
    """
    log = tail(TX_LOG, 4000)
    for line in reversed(log.splitlines()):
        if not line.startswith("[tx]") or "underflows:" not in line:
            continue
        return {
            "underflows": _grab(r"underflows:\s*(\d+)", line),
            "late": _grab(r"late/dropped:\s*(\d+)", line),
            "short": _grab(r"short:\s*(\d+)", line),
            "other": _grab(r"other(?: events)?:\s*(\d+)", line),
            "bursts": _grab(r"^\[tx\]\s*(\d+)\s*bursts", line),
            "sent_s": (_grab(r"([\d.]+)\s*s sent", line, float)
                       or _grab(r"\(\s*([\d.]+)\s*s of pulses\)", line, float)),
        }
    return None


def parse_resyncs():
    """Sum the skipped-slot counts. A resync means pulses went missing even
    though every error counter still reads zero, so surface it like an error."""
    total = 0
    try:
        with open(TX_LOG, errors="ignore") as f:
            for ln in f:
                n = _grab(r"skipped (\d+) PRI slots", ln)
                if n:
                    total += n
    except OSError:
        return 0
    return total


def parse_gate_info():
    """The [gate] line chirp_tx prints once, with the real quantised numbers.

    Read the HEAD of the log, not tail(): the line is emitted before the
    transmit loop starts, so on a long run it scrolls out of any tail window.
    """
    try:
        with open(TX_LOG, errors="ignore") as f:
            head = f.read(8000)
    except OSError:
        return None
    # per-pulse / group mode
    m = re.search(r"\[gate\] width ([\d.]+) us \((\d+) samp\) \| period ([\d.]+) us"
                  r" \| gate duty ([\d.]+)%", head)
    if m:
        info = {"width_us": float(m.group(1)), "samps": int(m.group(2)),
                "period_us": float(m.group(3)), "duty_pct": float(m.group(4))}
        g = re.search(r"\[gate\] GROUP of (\d+) separately-gated pulses every "
                      r"([\d.]+) ms", head)
        if g:
            info.update(mode="group", group=int(g.group(1)),
                        group_period_ms=float(g.group(2)))
        elif "[gate] PACKED" in head:
            info["mode"] = "packed"
        else:
            info["mode"] = "pulse"
        return info
    # batch mode prints a different shape
    m = re.search(r"\[gate\] BATCH of (\d+) pulses \| gate ([\d.]+) us \((\d+) samp\)"
                  r" every ([\d.]+) us \| gate duty ([\d.]+)%", head)
    if m:
        return {"mode": "batch", "batch": int(m.group(1)), "width_us": float(m.group(2)),
                "samps": int(m.group(3)), "period_us": float(m.group(4)),
                "duty_pct": float(m.group(5))}
    return None


def status():
    proc = state["tx"]
    alive = proc is not None and proc.poll() is None
    if proc is not None and not alive:
        detail = tail(TX_LOG, 1200)
        state["tx"] = None
        state["params"] = None
        state["streaming"] = False
        return {"tx": False, "starting": False, "params": None, "pi_error": state["pi_error"],
                "detail": "transmitter stopped: " + detail[-400:]}
    if alive and not state["streaming"] and _log_contains(TX_LOG, "transmitting"):
        state["streaming"] = True
    streaming = alive and state["streaming"]
    stats = parse_tx_stats() if streaming else None
    out = {"tx": streaming, "starting": alive and not streaming,
           "params": state["params"], "stats": stats,
           "resyncs": parse_resyncs() if streaming else None,
           "gate_info": parse_gate_info() if streaming else None,
           "detail": tail(TX_LOG, 400) if alive else ""}
    # keep the old flat keys so nothing else that reads this breaks
    out["pi"] = parse_pi_stats() if state["pi"] is not None else None
    out["pi_error"] = state["pi_error"]
    out["sent_s"] = stats.get("sent_s") if stats else None
    out["underflows"] = stats.get("underflows") if stats else None
    return out


def probe_usrp():
    find = os.path.join(os.path.dirname(B206_PY), "uhd_find_devices")
    if not os.path.exists(find):
        return {"ok": False, "error": f"uhd_find_devices not found near {B206_PY}"}
    try:
        r = subprocess.run([find], capture_output=True, text=True, timeout=30)
    except subprocess.TimeoutExpired:
        return {"ok": False, "error": "uhd_find_devices timed out"}
    found = "B206" in r.stdout or "b200" in r.stdout
    serial = ""
    for line in r.stdout.splitlines():
        if "serial" in line:
            serial = line.strip()
            break
    return {"ok": True, "found": found, "serial": serial}


# ---------------- HackRF spectrum ----------------
def capture_spectrum(center_mhz, lna, vga, rate=20e6, sec=0.15):
    """One HackRF capture -> Welch spectrum (dB) + blind pulse measurement."""
    if shutil.which("hackrf_transfer") is None:
        return {"ok": False, "error": "hackrf_transfer not found (brew install hackrf)"}
    n = int(sec * rate)
    cmd = ["hackrf_transfer", "-r", CAP_IQ, "-f", str(int(center_mhz * 1e6)),
           "-s", str(int(rate)), "-b", str(int(rate)), "-n", str(n),
           "-l", str(int(lna)), "-g", str(int(vga)), "-a", "0"]
    r = subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    if r.returncode != 0 or not os.path.exists(CAP_IQ) or os.path.getsize(CAP_IQ) < 1000:
        return {"ok": False,
                "error": "HackRF capture failed — is it plugged in / free?"}
    raw = np.fromfile(CAP_IQ, dtype=np.int8)
    raw = raw[: 2 * (len(raw) // 2)]
    x = raw[0::2].astype(np.float32) + 1j * raw[1::2].astype(np.float32)
    x /= 128.0
    x -= x.mean()

    # Welch: 4096-pt segments, Hann, averaged, -> 1024 display bins (max-decimate)
    NF = 4096
    nseg = max(1, len(x) // NF)
    acc = np.zeros(NF)
    win = np.hanning(NF).astype(np.float32)
    for i in range(nseg):
        seg = x[i * NF:(i + 1) * NF] * win
        acc += np.abs(np.fft.fftshift(np.fft.fft(seg))) ** 2
    psd_db = 10 * np.log10(acc / nseg + 1e-12)
    bins = psd_db.reshape(1024, NF // 1024).max(axis=1)  # keep narrow peaks visible
    clip = int(np.abs(raw).max())

    # blind pulse measurement (same approach as hackrf_verify)
    meas = None
    env = np.abs(x).astype(np.float64)
    w = 25
    c = np.cumsum(np.concatenate(([0.0], env)))
    sm = (c[w:] - c[:-w]) / w
    noise = max(float(np.median(sm)), 1e-4)
    peak = float(sm.max())
    snr_db = 20 * np.log10(peak / noise)
    if peak > 4 * noise:
        thr = max(4 * noise, 0.25 * peak)
        m = sm > thr
        d = np.diff(m.astype(np.int8))
        rises = np.flatnonzero(d == 1) + 1
        falls = np.flatnonzero(d == -1) + 1
        if len(falls) and (not len(rises) or falls[0] <= rises[0]):
            falls = falls[1:]
        k = min(len(rises), len(falls))
        rises, falls = rises[:k], falls[:k]
        if k > 1:
            keep = (rises[1:] - falls[:-1]) >= 100
            rises = rises[np.concatenate(([True], keep))]
            falls = falls[np.concatenate((keep, [True]))]
        ok = (falls - rises) >= 3
        rises, falls = rises[ok], falls[ok]
        if len(rises) >= 3:
            prf = rate / float(np.median(np.diff(rises)))
            width = float(np.median(falls - rises)) / rate
            meas = {"prf_hz": round(prf, 1), "width_us": round(width * 1e6, 2),
                    "duty_pct": round(prf * width * 100, 3), "n": int(len(rises))}
    return {"ok": True, "center_mhz": center_mhz, "rate": rate,
            "db": [round(float(v), 1) for v in bins],
            "clip": clip, "snr_db": round(snr_db, 1), "pulse": meas}


# ---------------- HTTP ----------------
class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _json(self, obj, code=200):
        body = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        u = urlparse(self.path)
        if u.path in ("/", "/index.html"):
            try:
                with open(os.path.join(HERE, "tech_gui.html"), "rb") as f:
                    body = f.read()
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            except OSError:
                self._json({"error": "tech_gui.html not found"}, 404)
        elif u.path == "/api/status":
            self._json(status())
        elif u.path == "/api/spectrum":
            q = parse_qs(u.query)
            try:
                center = float(q.get("center_mhz", ["1000"])[0])
                lna = int(q.get("lna", ["24"])[0])
                vga = int(q.get("vga", ["26"])[0])
            except ValueError:
                self._json({"ok": False, "error": "bad query params"}, 400)
                return
            lna = max(0, min(40, lna - lna % 8))
            vga = max(0, min(62, vga - vga % 2))
            if not (1.0 <= center <= 6000.0):
                self._json({"ok": False, "error": "center out of range"}, 400)
                return
            with hackrf_lock:
                self._json(capture_spectrum(center, lna, vga))
        else:
            self._json({"error": "not found"}, 404)

    def do_POST(self):
        n = int(self.headers.get("Content-Length") or 0)
        try:
            payload = json.loads(self.rfile.read(n) or b"{}")
        except json.JSONDecodeError:
            payload = {}
        if self.path == "/api/flash":
            self._json(flash_tx(payload))
        elif self.path == "/api/stop":
            stop_tx()
            self._json({"ok": True})
        elif self.path == "/api/probe":
            self._json(probe_usrp())
        else:
            self._json({"error": "not found"}, 404)


def cleanup(*_a):
    stop_tx()
    os._exit(0)


def main():
    atexit.register(stop_tx)
    threading.Thread(target=watchdog, daemon=True).start()
    for name in ("SIGINT", "SIGTERM", "SIGHUP"):
        sig = getattr(signal, name, None)
        if sig is not None:
            try:
                signal.signal(sig, cleanup)
            except (ValueError, OSError):
                pass
    # 0.0.0.0: reachable from other machines on the bench LAN (e.g. server on
    # the Pi, browser on the Mac at http://<pi-ip>:8800)
    srv = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    url = f"http://localhost:{PORT}"
    print(f"[tech-gui] serving {url}  (Ctrl-C to quit)")
    try:
        import socket
        lan_ip = socket.gethostbyname(socket.gethostname())
        if not lan_ip.startswith("127."):
            print(f"[tech-gui] LAN access: http://{lan_ip}:{PORT}")
    except OSError:
        pass
    print(f"[tech-gui] TX python: {B206_PY}")
    print("[tech-gui] TX stops automatically when this window is closed.")
    # auto-open the browser only for interactive terminal launches
    if sys.stdout.isatty() and os.environ.get("TECH_GUI_NO_OPEN") != "1":
        if sys.platform == "darwin":
            subprocess.Popen(["open", url])
        elif shutil.which("xdg-open"):   # Linux desktop (Raspberry Pi)
            subprocess.Popen(["xdg-open", url],
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    srv.serve_forever()


if __name__ == "__main__":
    main()
