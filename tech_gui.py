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

Extended ranges: duty below 1% and above 10% are allowed (chirp_tx.py --extended);
only physical limits remain (pulse fits PRI, BW <= rate, duty < 100%).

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

# physical/sanity limits for extended mode (NOT the validated 1..10% test range)
LIMITS = {
    "freq_mhz": (70.0, 6000.0),      # B206mini tuning range
    "bw_mhz":   (0.0, 20.0),         # validated chirp BW cap
    "prf_hz":   (1.0, 333000.0),
    "duty_pct": (0.001, 95.0),       # extended: below 1% and above 10% allowed
    "gain":     (0.0, 89.75),
    "amp":      (0.05, 1.0),
}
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
PACKED_MAX_FRAME = 8176
RF_EXIT_US = 1.48               # gate_stream.RF_EXIT_DELAY
PACKED_XFERS_MAX = 5000.0

state = {"tx": None, "params": None, "streaming": False}
hackrf_lock = threading.Lock()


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
    pulse_us = out["duty_pct"] / 100.0 / out["prf_hz"] * 1e6
    if pulse_us * 1e-6 * TX_RATE < 2:
        return None, (f"pulse would be {pulse_us:.3f} us — under 2 samples at "
                      f"{TX_RATE/1e6:.0f} MS/s. Raise duty or lower PRF.")
    if out["bw_mhz"] * 1e6 > TX_RATE:
        return None, f"chirp BW {out['bw_mhz']} MHz exceeds TX rate {TX_RATE/1e6} MS/s"
    out["pulse_us"] = pulse_us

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
            per_xfer = max(1, PACKED_MAX_FRAME // (16 + 4 * n_gate))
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


def flash_tx(p):
    """Stop any running TX and start chirp_tx.py with the new params.
    Serves both first flash and 'Update & Re-flash'."""
    params, err = validate(p)
    if err:
        return {"ok": False, "error": err}
    stop_tx()
    packed = params.get("gate") and params.get("gate_kind") == "packed"
    cmd = [B206_PY, "-u", os.path.join(HERE, "gate_stream.py" if packed else "chirp_tx.py")]
    if not packed:
        cmd += ["--extended"]
    cmd += ["--freq", f"{params['freq_mhz']}e6",
           "--rate", str(TX_RATE),
           "--chirp-bw", f"{params['bw_mhz']}e6",
           "--prf", str(params["prf_hz"]),
           "--pulse-len", f"{params['pulse_us']}e-6",
           "--gain", str(params["gain"]),
           "--amp", str(params["amp"])]
    if packed:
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
        return {"tx": False, "starting": False, "params": None,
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
