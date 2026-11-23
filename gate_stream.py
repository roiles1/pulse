#!/usr/bin/env python3
"""
Continuous per-pulse PA gating at high PRF (e.g. 0.5 us gate every 5 us) on the
STOCK B206mini FPGA image. No FPGA changes.

Why this exists
---------------
The gate on GPIO_0 follows ATR_TX, so one gate pulse needs one burst packet.
chirp_tx.py --gate sends each burst with its own UHD send() call, i.e. its own
USB transfer, and the host tops out near 8-9 thousand of those per second.

But nothing requires one packet per USB transfer. The FPGA frames incoming
packets by the length field in each packet header (gpif2_error_checker.v), not
by USB transfer boundaries. So this tool packs ~100 small burst packets into
every USB transfer. 200,000 bursts/s then needs only ~1,600 transfers/s.

UHD's streamer cannot do that, so the work is split:
  1. a child process uses UHD to configure the radio (rate, frequency, gain,
     ATR gate on GPIO_0) and exits, releasing the USB device;
  2. this process opens the USB device directly (libusb through ctypes) and
     writes pre-built timed burst packets to the TX data endpoint.

Each packet is a complete burst: timestamp + end-of-burst flag, with the chirp
centered in the gate window. The FPGA fires each one at its own timestamp.

Health reporting: the device sends one status message per burst. At 200 kHz
that is more than the host can read, and the FPGA drops what it cannot queue
(tx_responder.v), so the counters here are a SAMPLE (roughly 1 in 10), not a
total. Errors are sampled at the same rate as good bursts.

    python3 gate_stream.py --prf 200000 --pulse-len 0.5e-6 --gain 0
    python3 gate_stream.py --prf 200000 --pulse-len 0.5e-6 --gate-width 2e-6

Read CLAUDE.md first: same safety rules as chirp_tx.py --gate.
"""
import argparse
import ctypes
import gc
import math
import os
import signal
import subprocess
import sys
import tempfile
import threading
import time

import numpy as np

HERE = os.path.dirname(os.path.abspath(__file__))
VID, PID = 0x2500, 0x0023
IF_TX, EP_TX = 1, 0x02          # B200_USB_DATA_SEND_INTERFACE / _ENDPOINT
IF_MSG, EP_MSG = 4, 0x88        # TX status messages arrive on the CTRL endpoint
IF_CTRL, EP_CTRL = 3, 0x04      # register writes go out on the CTRL endpoint
TX_SID = 0x00000050             # B200_TX_DATA0_SID
CTRL_SID = 0x00000010           # B200_CTRL0_MSG_SID (radio 0 settings bus)
SR_ATR_IDLE = 12                # front-end ATR "idle" register (SR_ATR, b200_regs.hpp)
FE_IDLE_OFF = 0x48              # STATE_RX1_OFF: TX driver amp off, TRX port not on TX
FE_TX_ON = 0xE1                 # STATE_TX1_TXRX: TX driver amp on, TRX port on TX
MAX_FRAME = 8176                # UHD's default send_frame_size for B200
START_LEAD = 0.3                # s of head start for the first burst
# Client hard limits (2026-11-21): never exceeded, no override.
HARD_PULSE_MAX_US = 50.0
HARD_DUTY_MAX = 0.10
SKIP_BELOW = 0.001              # s. Skip slots only when the queue is nearly dry
SKIP_TO = 0.005                 # s of lead to restore when we do skip
QUEUE_COVER_S = 0.05            # s of bursts kept in flight inside the kernel, on top
                                # of the ~6 ms the USRP buffers itself. Any longer
                                # stall of this process (ordinary scheduling, no RT
                                # priority) costs skipped slots. Was a fixed 48
                                # transfers (~13 ms at 312 kHz); 2026-11-23 a 3-min
                                # run still had one stall that skipped 1674 slots.
QUEUE_XFERS_MIN, QUEUE_XFERS_MAX = 4, 256
XFER_MAX_S = 0.02               # at most this much time of pulses in one transfer.
                                # Low PRF (down to 20 Hz, 2026-11-23): one transfer
                                # can hold 1 pulse = 50 ms; the old minimum of 48
                                # transfers queued then meant seconds of pulses,
                                # near the 5 s transfer timeout and a slow Stop.
LIBUSB_TRANSFER_TYPE_BULK = 2
# Measured 2026-11-12 with the USRP's own receiver (25 MS/s, 50 MHz clock): a
# sample needs the gate to stay high for another 33 samples (1.32 us) before it
# leaves the FPGA's transmit filters. They only run while a burst is in progress
# and what is still inside them when the burst ends is lost. So the gate must be
# at least pulse + 1.32 us or the RF is cut short (gate 38 samples: 0.2 us of RF
# left; gate 30 samples: no RF at all).
FPGA_TX_PIPE = 1.32e-6
# How long after the gate pin rises the RF shows up at the TX connector when the
# pulse is the first thing in the burst: 1.32 us in the FPGA plus the radio
# chip's transmit delay. From ONE scope reading (gate vs power detector,
# 2026-11-12) combined with the self-receive capture; it includes that
# detector's response time. The RF also ENDS this long after the pulse's last
# sample goes in, so a gate tail has to be counted from there.
RF_EXIT_DELAY = 1.48e-6
# event codes from new_tx_control.v
EV_ACK, EV_UNDERRUN, EV_SEQ, EV_LATE, EV_UNDERRUN_PKT, EV_SEQ_BURST = 1, 2, 4, 8, 16, 32

SETUP = r'''
import sys, time
sys.path.insert(0, sys.argv[5])
import uhd, chirp_tx as C
freq, gain, rate, out = float(sys.argv[1]), float(sys.argv[2]), float(sys.argv[3]), sys.argv[4]
u = uhd.usrp.MultiUSRP("num_send_frames=256,master_clock_rate=50e6")
u.set_tx_rate(rate); u.set_tx_freq(uhd.types.TuneRequest(freq))
u.set_tx_gain(gain); u.set_tx_bandwidth(rate)
print(f"[usrp] {u.get_mboard_name()}  freq={u.get_tx_freq()/1e6:.3f} MHz  "
      f"rate={u.get_tx_rate()/1e6:.3f} MS/s  gain={u.get_tx_gain():.1f} dB", flush=True)
sa = uhd.usrp.StreamArgs("fc32", "sc16"); sa.args = "underflow_policy=next_burst"
st = u.get_tx_stream(sa)          # clears the deframer, so it expects seqnum 0
C.setup_pa_gate(u, 0)
u.set_time_now(uhd.types.TimeSpec(0.0))
time.sleep(0.1)
dev = u.get_time_now().get_real_secs(); host = time.monotonic()
open(out, "w").write(f"{host - dev!r} {u.get_tx_rate()!r} {u.get_master_clock_rate()!r}\n")
'''


def uhd_setup(freq, gain, rate):
    """Configure the radio with UHD in a child process. Its output goes straight
    to our stdout so tech_gui can see the 'Loading FPGA' lines and knows not to
    kill us mid-load. Returns (host-minus-device clock offset, rate, tick rate)."""
    with tempfile.NamedTemporaryFile("r", suffix=".setup") as f:
        r = subprocess.run([sys.executable, "-u", "-c", SETUP, str(freq), str(gain),
                            str(rate), f.name, HERE])
        line = f.read().split()
    if r.returncode or len(line) != 3:
        sys.exit("UHD setup failed (see the lines above)")
    return float(line[0]), float(line[1]), float(line[2])


class Transfer(ctypes.Structure):
    """struct libusb_transfer (libusb 1.0), without the iso packet tail."""


TRANSFER_CB = ctypes.CFUNCTYPE(None, ctypes.POINTER(Transfer))
Transfer._fields_ = [("dev_handle", ctypes.c_void_p), ("flags", ctypes.c_uint8),
                     ("endpoint", ctypes.c_ubyte), ("type", ctypes.c_ubyte),
                     ("timeout", ctypes.c_uint), ("status", ctypes.c_int),
                     ("length", ctypes.c_int), ("actual_length", ctypes.c_int),
                     ("callback", TRANSFER_CB), ("user_data", ctypes.c_void_p),
                     ("buffer", ctypes.c_void_p), ("num_iso_packets", ctypes.c_int)]


class Timeval(ctypes.Structure):
    _fields_ = [("tv_sec", ctypes.c_long), ("tv_usec", ctypes.c_long)]


class Usb:
    """The TX data endpoint (queued, asynchronous) and the status endpoint
    (synchronous reads from a helper thread), through libusb."""

    def __init__(self):
        self.lib = L = ctypes.CDLL("libusb-1.0.so.0")
        L.libusb_open_device_with_vid_pid.restype = ctypes.c_void_p
        L.libusb_open_device_with_vid_pid.argtypes = [ctypes.c_void_p, ctypes.c_uint16,
                                                      ctypes.c_uint16]
        L.libusb_claim_interface.argtypes = [ctypes.c_void_p, ctypes.c_int]
        L.libusb_release_interface.argtypes = [ctypes.c_void_p, ctypes.c_int]
        L.libusb_close.argtypes = [ctypes.c_void_p]
        L.libusb_bulk_transfer.argtypes = [ctypes.c_void_p, ctypes.c_ubyte, ctypes.c_void_p,
                                           ctypes.c_int, ctypes.POINTER(ctypes.c_int),
                                           ctypes.c_uint]
        L.libusb_alloc_transfer.restype = ctypes.POINTER(Transfer)
        L.libusb_alloc_transfer.argtypes = [ctypes.c_int]
        L.libusb_submit_transfer.argtypes = [ctypes.POINTER(Transfer)]
        L.libusb_handle_events_timeout_completed.argtypes = [
            ctypes.c_void_p, ctypes.POINTER(Timeval), ctypes.c_void_p]
        self.ctx = ctypes.c_void_p()
        if L.libusb_init(ctypes.byref(self.ctx)):
            sys.exit("libusb_init failed")
        self.h = L.libusb_open_device_with_vid_pid(self.ctx, VID, PID)
        if not self.h:
            sys.exit("could not open the USRP over USB (is another program using it?)")
        for i in (IF_TX, IF_MSG, IF_CTRL):
            rc = L.libusb_claim_interface(self.h, i)
            if rc:
                sys.exit(f"could not claim USB interface {i} (libusb error {rc}) — "
                         f"is another program using the USRP?")

    def make_queue(self, n, nbytes):
        """n reusable bulk OUT transfers, each with its own nbytes buffer.
        Returns the buffers (as uint32 arrays) for the caller to fill."""
        self.free = [True] * n
        self.failed = 0
        self.xfers, bufs = [], []

        def done(tp):
            t = tp.contents
            if t.status != 0 or t.actual_length != t.length:
                self.failed += 1
            self.free[t.user_data or 0] = True

        self._cb = TRANSFER_CB(done)             # keep a reference alive
        for i in range(n):
            arr = np.zeros(nbytes // 4, np.uint32)
            t = self.lib.libusb_alloc_transfer(0)
            t.contents.dev_handle = self.h
            t.contents.endpoint = EP_TX
            t.contents.type = LIBUSB_TRANSFER_TYPE_BULK
            t.contents.timeout = 5000
            t.contents.length = nbytes
            t.contents.callback = self._cb
            t.contents.user_data = i
            t.contents.buffer = arr.ctypes.data
            self.xfers.append(t)
            bufs.append(arr)
        return bufs

    def pump(self, timeout_s):
        """Let libusb run completion callbacks."""
        tv = Timeval(int(timeout_s), int((timeout_s % 1) * 1e6))
        self.lib.libusb_handle_events_timeout_completed(self.ctx, ctypes.byref(tv), None)

    def submit(self, i):
        self.free[i] = False
        if self.lib.libusb_submit_transfer(self.xfers[i]):
            self.free[i] = True
            self.failed += 1

    def drain(self, timeout_s=2.0):
        end = time.monotonic() + timeout_s
        while not all(self.free) and time.monotonic() < end:
            self.pump(0.05)

    def read(self, buf, timeout_ms=100):
        n = ctypes.c_int(0)
        rc = self.lib.libusb_bulk_transfer(self.h, EP_MSG, buf, len(buf), ctypes.byref(n),
                                           timeout_ms)
        return n.value if rc == 0 else 0

    def poke(self, reg, value, seq=0):
        """Write one radio-0 settings register: the same 16-byte control packet
        b200_radio_ctrl_core sends (context packet, register number, data)."""
        pkt = np.array([(1 << 31) | ((seq & 0xFFF) << 16) | 16, CTRL_SID, reg, value],
                       np.uint32)
        n = ctypes.c_int(0)
        rc = self.lib.libusb_bulk_transfer(self.h, EP_CTRL, pkt.ctypes.data, 16,
                                           ctypes.byref(n), 1000)
        return rc == 0 and n.value == 16

    def close(self):
        for i in (IF_TX, IF_MSG, IF_CTRL):
            self.lib.libusb_release_interface(self.h, i)
        self.lib.libusb_close(self.h)


def burst_payload(rate, bw, pulse_len, gate_w, amp, n_zeros=0):
    """Samples for one burst: n_zeros leading zeros (they make GPIO_0 rise that much
    earlier before the RF, so the Pi has time to open the PA gate ahead of it), the
    same LFM upchirp as chirp_tx.py, then zeros. The zeros are what push the pulse through the
    FPGA's transmit filters before the burst ends (see FPGA_TX_PIPE). Returned
    as sc16 words (I in the high 16 bits, Q in the low 16)."""
    n_pulse = max(2, int(round(rate * pulse_len)))
    n_gate = max(n_zeros + n_pulse, int(round(rate * gate_w)))
    t = np.arange(n_pulse) / rate
    k = bw / (n_pulse / rate)
    phase = 2 * np.pi * (-bw / 2 * t + 0.5 * k * t * t)
    iq = np.zeros(n_gate, np.complex128)
    lead = n_zeros
    iq[lead:lead + n_pulse] = amp * np.exp(1j * phase)
    i = np.round(iq.real * 32767).astype(np.int16).astype(np.uint16).astype(np.uint32)
    q = np.round(iq.imag * 32767).astype(np.int16).astype(np.uint16).astype(np.uint32)
    return (i << 16) | q, n_pulse, n_gate, lead


def main():
    p = argparse.ArgumentParser(description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--freq", type=float, default=1e9, help="carrier, Hz")
    p.add_argument("--rate", type=float, default=25e6, help="TX sample rate, Hz")
    p.add_argument("--chirp-bw", type=float, default=20e6, help="LFM sweep, Hz (0 = CW pulse)")
    p.add_argument("--chirp-dir", choices=("up", "down"), default="up",
                   help="LFM sweep direction (--chirp-bw 0 = constant frequency)")
    p.add_argument("--prf", type=float, default=200000.0, help="pulse AND gate rate, Hz")
    p.add_argument("--pulse-len", type=float, default=0.5e-6, help="RF pulse length, s")
    p.add_argument("--gate-width", type=float, default=None,
                   help="gate width, s (default: pulse + 1.32 us, the shortest gate "
                        "that still lets the whole pulse out)")
    p.add_argument("--gate-tail", type=float, default=0.0,
                   help="keep the gate high this long after the RF pulse has ended at "
                        "the connector, s. Widens the gate to pulse + 1.48 us first if "
                        "it is shorter, so the whole pulse gets out.")
    p.add_argument("--zeros-us", type=float, default=0.0,
                   help="leading zeros at the start of every burst, us. GPIO_0 then "
                        "rises this much earlier before the RF (for the Pi PA gate, "
                        "pi_gate.py --zeros-us). Rounded to whole samples.")
    p.add_argument("--frame-bytes", type=int, default=MAX_FRAME,
                   help="largest USB transfer to build, bytes")
    p.add_argument("--allow-short-gate", action="store_true",
                   help="accept a gate shorter than pulse + 1.32 us (the RF pulse will "
                        "be cut short or missing; only useful for looking at the gate pin)")
    p.add_argument("--gain", type=float, default=0.0, help="TX gain, dB")
    p.add_argument("--amp", type=float, default=0.7, help="baseband amplitude, 0..1")
    p.add_argument("--duration", type=float, default=0.0, help="seconds, 0 = until Ctrl-C")
    p.add_argument("--status-max", type=float, default=2000.0,
                   help="status messages read per second (0 = all of them, the old "
                        "behaviour). Reading all of them at 200+ kHz made the send loop "
                        "skip slots.")
    p.add_argument("--fe-gated", action="store_true",
                   help="leave the USRP's own TX driver amp and TRX switch switching with "
                        "every burst (UHD's default). They cannot turn on inside a "
                        "sub-microsecond burst, so expect little or no RF with this set.")
    a = p.parse_args()

    # compare in whole samples, the way the radio will actually see it
    n_p = max(2, int(round(a.rate * a.pulse_len)))
    n_z = max(0, int(round(a.rate * a.zeros_us * 1e-6)))
    n_pri = int(round(a.rate / a.prf))
    if n_p / a.rate * 1e6 > HARD_PULSE_MAX_US * (1 + 1e-9):
        sys.exit(f"pulse {n_p/a.rate*1e6:.2f} us is over the hard limit of {HARD_PULSE_MAX_US:.0f} us")
    if n_p > HARD_DUTY_MAX * n_pri * (1 + 1e-9):
        sys.exit(f"duty {n_p/n_pri*100:.3f}% (whole samples) is over the hard limit of "
                 f"{HARD_DUTY_MAX*100:.0f}%. Lower the duty or the PRF.")
    min_gate = (n_z + n_p + int(round(a.rate * FPGA_TX_PIPE))) / a.rate
    gate_w = a.gate_width if a.gate_width is not None else min_gate
    if a.gate_tail > 0:
        # Count the tail from where the RF ENDS at the connector. Just making the
        # burst longer is not enough: the RF trails the gate by RF_EXIT_DELAY and
        # is cut when the gate closes, so extra time shows up before the RF.
        gate_w = max(gate_w, (n_z + n_p) / a.rate + RF_EXIT_DELAY) + a.gate_tail
    if gate_w < a.pulse_len:
        sys.exit(f"gate {gate_w*1e6:.3f} us is narrower than the {a.pulse_len*1e6:.3f} us pulse")
    if gate_w < min_gate - 1e-9:
        msg = (f"gate {gate_w*1e6:.2f} us is shorter than zeros + pulse + "
               f"{FPGA_TX_PIPE*1e6:.2f} us "
               f"= {min_gate*1e6:.2f} us. The pulse cannot get through the FPGA's transmit "
               f"filters before the burst ends, so the RF comes out cut short or not at all.")
        if not a.allow_short_gate:
            sys.exit(msg + " Widen the gate, or pass --allow-short-gate.")
        print("[gate] WARNING: " + msg)
    if gate_w >= 1.0 / a.prf:
        sys.exit(f"gate {gate_w*1e6:.3f} us does not fit the {1e6/a.prf:.3f} us period — "
                 f"consecutive gates would merge into one")
    if a.chirp_bw > a.rate:
        sys.exit("chirp bandwidth exceeds the sample rate")
    if a.gain > 0:
        print(f"[gate] WARNING: --gain {a.gain:.1f} dB with the PA gate enabled. Gate work is "
              f"meant to run at --gain 0 with no amplifier connected. See CLAUDE.md.")

    running = [True]
    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, lambda *_: running.__setitem__(0, False))

    off, rate, mcr = uhd_setup(a.freq, a.gain, a.rate)
    if not running[0]:
        return

    sweep = -a.chirp_bw if a.chirp_dir == "down" else a.chirp_bw   # -BW sweeps down
    payload, n_pulse, n_gate, lead = burst_payload(rate, sweep, a.pulse_len, gate_w, a.amp, n_z)
    ticks_per_samp = int(round(mcr / rate))
    pri_ticks = int(round(rate / a.prf)) * ticks_per_samp     # whole samples per period
    pri = pri_ticks / mcr
    words = 4 + n_gate                       # header, stream id, 2 x timestamp, samples
    pkt_bytes = 4 * words
    per_xfer = a.frame_bytes // pkt_bytes
    if per_xfer < 1:
        sys.exit(f"gate of {n_gate} samples is too long for one USB frame")
    # At low PRF a full frame holds seconds of pulses: cap one transfer at
    # XFER_MAX_S of pulses so the queue (and Stop) stays short.
    per_xfer = max(1, min(per_xfer, int(XFER_MAX_S / pri)))
    if (per_xfer * pkt_bytes) % 1024 == 0:   # always end a transfer on a short USB packet
        per_xfer = max(1, per_xfer - 1)
    xfer_bytes = per_xfer * pkt_bytes

    lo_f, hi_f = (a.freq - a.chirp_bw / 2) / 1e6, (a.freq + a.chirp_bw / 2) / 1e6
    mod = ("CW pulse (no sweep)" if a.chirp_bw == 0 else
           f"downchirp {a.chirp_bw/1e6:.1f} MHz ({hi_f:.1f} -> {lo_f:.1f} MHz)"
           if a.chirp_dir == "down" else
           f"upchirp {a.chirp_bw/1e6:.1f} MHz ({lo_f:.1f} -> {hi_f:.1f} MHz)")
    print(f"[tx] PRF {1/pri:.1f} Hz | pulse {n_pulse/rate*1e6:.2f} us ({n_pulse} samp) "
          f"| duty {n_pulse/rate/pri*100:.2f}% | {mod}")
    print(f"[gate] width {n_gate/rate*1e6:.2f} us ({n_gate} samp) | period {pri*1e6:.2f} us "
          f"| gate duty {n_gate/rate/pri*100:.2f}% | pad {lead/rate*1e6:.2f} us lead / "
          f"{(n_gate-lead-n_pulse)/rate*1e6:.2f} us trail")
    if lead:
        print(f"[gate] leading zeros {lead/rate*1e6:.3f} us ({lead} samp): GPIO_0 rises "
              f"~{lead/rate*1e6 + RF_EXIT_DELAY*1e6:.2f} us before the RF. "
              f"Pi side: pi_gate.py --zeros-us {lead/rate*1e6:.3f}")
    print(f"[gate] PACKED continuous per-pulse gating: one gate per pulse, {per_xfer} burst "
          f"packets per USB transfer, {1/pri/per_xfer:.0f} transfers/s")

    hdr = np.uint32(pkt_bytes | (1 << 28) | (1 << 29))         # length | EOB | has time
    idx = np.arange(per_xfer, dtype=np.int64)

    usb = Usb()
    if not a.fe_gated:
        # UHD powers the TX driver amp down and flips the TRX switch away between
        # bursts, on the same run_tx signal that drives the gate. With bursts this
        # short they never get to turn on. Hold the front end in its TX state
        # while idle; the front-panel gate pin has its own ATR table and still
        # toggles per burst.
        if usb.poke(SR_ATR_IDLE, FE_TX_ON):
            print("[fe] USRP TX driver amp and TRX switch held ON between pulses "
                  "(gate pin still toggles per pulse)")
        else:
            print("[fe] WARNING: could not hold the TX front end on; expect little RF")
    ev = {EV_ACK: 0, EV_UNDERRUN: 0, EV_SEQ: 0, EV_LATE: 0, EV_UNDERRUN_PKT: 0,
          EV_SEQ_BURST: 0, "other": 0}

    def reader():
        # One status message per USB read, one per burst from the radio. At
        # 200-300 kHz reading them all kept this thread ~35 % busy and fought the
        # send loop for the GIL and libusb's event lock: the send loop stalled and
        # had to skip ~3 % of slots. So read at most --status-max messages/s; the
        # FPGA drops the ones nobody reads (it always did, above ~20 kHz), and the
        # counters stay a sample. Missing pulses are counted by pi_gate.py.
        buf = (ctypes.c_ubyte * 4096)()
        n, t0 = 0, time.monotonic()
        while running[0]:
            if a.status_max > 0 and n >= a.status_max * (time.monotonic() - t0):
                time.sleep(0.01)
                continue
            n += 1
            # buf[6] == 0x50 picks out TX status messages (stream id 0x0050_0000)
            # and ignores replies to our own register writes
            if usb.read(buf) >= 24 and buf[6] == 0x50:
                code = buf[16]               # low byte of the first payload word
                ev[code if code in ev else "other"] += 1

    threading.Thread(target=reader, daemon=True).start()
    try:
        os.sched_setscheduler(0, os.SCHED_FIFO, os.sched_param(60))
        print("[rt] SCHED_FIFO priority 60 set")
    except (PermissionError, AttributeError, OSError):
        pass
    gc.disable()                             # no collector pauses in the write loop

    dev_now = lambda: time.monotonic() - off
    t0 = int(round((dev_now() + START_LEAD) * mcr))            # ticks
    print("[tx] transmitting (packed)... Ctrl-C to stop"
          + (f" (auto-stop after {a.duration:.0f} s)" if a.duration > 0 else ""), flush=True)
    n_queue = int(min(QUEUE_XFERS_MAX,
                      max(QUEUE_XFERS_MIN, math.ceil(QUEUE_COVER_S / (per_xfer * pri)))))
    print(f"[tx] {n_queue} USB transfers in flight = {n_queue * per_xfer * pri * 1e3:.0f} ms "
          f"of bursts queued ahead", flush=True)
    bufs = [x.reshape(per_xfer, words) for x in usb.make_queue(n_queue, xfer_bytes)]
    for blk in bufs:
        blk[:, 1] = TX_SID
        blk[:, 4:] = payload
    k = seq = 0
    skipped = 0
    min_lead = 1e9
    slot = 0
    t_start = time.monotonic()
    t_rep = t_start
    while running[0]:
        while not usb.free[slot] and running[0]:
            usb.pump(0.1)                    # kernel queue full: wait for a completion
        if not running[0]:
            break
        # How far ahead of the radio's clock is the burst we are about to queue?
        queue = (t0 + k * pri_ticks) / mcr - dev_now()
        if queue < SKIP_BELOW:
            # About to be late. Move the schedule forward (sequence numbers stay
            # continuous) rather than send bursts the FPGA would drop anyway.
            skip = int((SKIP_TO - queue) / pri) + 1
            k += skip
            skipped += skip
            print(f"[tx] resync: only {queue*1e3:.1f} ms of queue lead left, "
                  f"skipped {skip} PRI slots", flush=True)
        blk = bufs[slot]
        ticks = t0 + (k + idx) * pri_ticks
        blk[:, 0] = hdr | (((seq + idx) & 0xFFF).astype(np.uint32) << 16)
        blk[:, 2] = (ticks >> 32).astype(np.uint32)
        blk[:, 3] = (ticks & 0xFFFFFFFF).astype(np.uint32)
        usb.submit(slot)
        slot = (slot + 1) % n_queue
        k += per_xfer
        seq += per_xfer
        usb.pump(0)                          # reap whatever has completed
        now = time.monotonic()
        if now - t_start > START_LEAD + 0.5:
            min_lead = min(min_lead, queue)
        if now - t_rep >= 1.0:
            t_rep = now
            und = ev[EV_UNDERRUN] + ev[EV_UNDERRUN_PKT]
            oth = ev[EV_SEQ] + ev[EV_SEQ_BURST] + ev["other"]
            print(f"[tx] {k} bursts ({k*pri:8.1f} s of pulses) | underflows: {und} "
                  f"| late/dropped: {ev[EV_LATE]} | short: {usb.failed} | other: {oth} "
                  f"| acks sampled: {ev[EV_ACK]} | queue {queue*1e3:.1f} ms", flush=True)
        if a.duration > 0 and now - t_start >= a.duration:
            break
    usb.drain()
    short = usb.failed
    if not a.fe_gated:
        usb.poke(SR_ATR_IDLE, FE_IDLE_OFF, seq=1)    # TX driver back off when idle
    running[0] = False
    time.sleep(0.25)                         # let the queued bursts play out
    usb.close()
    # Every burst ends with end-of-burst, so with no more data the radio idles
    # and ATR holds GPIO_0 low (ATR_0X = 0, pin still driven as an output).
    und = ev[EV_UNDERRUN] + ev[EV_UNDERRUN_PKT]
    oth = ev[EV_SEQ] + ev[EV_SEQ_BURST] + ev["other"]
    print(f"RESULT packed prf={1/pri:.0f}Hz pulse={n_pulse/rate*1e6:.2f}us "
          f"zeros={lead/rate*1e6:.3f}us gate={n_gate/rate*1e6:.2f}us gate_duty={n_gate/rate/pri*100:.2f}% bursts={k} "
          f"underflows={und} late={ev[EV_LATE]} short={short} resyncs={skipped} other={oth} "
          f"acks_sampled={ev[EV_ACK]} min_queue={min_lead*1e3:.1f}ms")
    print("[gate] stream ended on an end-of-burst; ATR idle holds GPIO_0 low")


if __name__ == "__main__":
    main()
