#!/usr/bin/env python3
"""
Pulsed LFM chirp transmitter for USRP B200-series (B206mini) on Raspberry Pi.

Each pulse is an LFM UPCHIRP centered on the carrier: the sweep runs from
-BW/2 to +BW/2 around 1 GHz (e.g. BW=20 MHz sweeps 990 -> 1010 MHz).
BW=0 gives an unmodulated CW pulse at the carrier. The chirp fills each pulse;
the rest of the PRI is zero-filled and the stream runs continuously, so USB
load (and underrun behavior) is identical regardless of duty cycle.

Device parameter ranges (validated):
  chirp BW     0 .. 20 MHz  (0 = CW pulse)
  PRF          333 .. 2000 Hz
  pulse length 0.3 .. 50 us
  duty cycle   1 .. 10 %   (derived = PRF x pulse length; warned if outside)

Give --prf plus either --pulse-len or --duty (duty derives the pulse length).

Underrun-avoidance measures:
  - one large precomputed TX buffer (integer number of PRIs), resent in a loop
  - large USB send-frame pool via device args
  - SCHED_FIFO real-time priority if permitted (run with sudo or chrt -f)
  - async message polling: underflows counted and reported per second

Stop with Ctrl-C (or use --duration N to exit after N seconds).

PA GATE (--gate)
----------------
--gate puts a per-pulse TTL gate for an external SSPA on USRP front-panel
GPIO_0, driven by ATR_TX. This changes the TX structure completely:

  without --gate: ONE continuous stream, zero-filled between chirps. The radio
                  transmits 100 % of the time, so ATR_TX would sit high forever.
  with --gate:    ONE TIMED BURST PER PULSE. ATR_TX follows the radio's run_tx
                  signal, which drops at end_of_burst, so the pin falls between
                  bursts and you get a real gate.

The gate is --gate-factor times wider than the pulse and the chirp sits in the
middle of it, zero-padded on both sides. That padding is not cosmetic: the ATR
edge LEADS the RF by the AD9361's TX latency, which UHD neither documents nor
compensates, so without a trailing pad the gate would close while the last of
the RF is still coming out of the PA. Default factor 10 puts 4.5 pulse-widths of
margin on each side.

Read CLAUDE.md before connecting anything. In particular the pin idles HIGH
(FPGA pullup) until this script configures it.

Stop with Ctrl-C (or use --duration N to exit after N seconds).
"""
import argparse
import os
import signal
import sys
import time

import numpy as np
import uhd

BW_MIN, BW_MAX = 0.0, 20e6
PRF_MIN, PRF_MAX = 333.0, 2000.0
PULSE_MIN, PULSE_MAX = 0.3e-6, 50e-6
DUTY_MIN, DUTY_MAX = 0.01, 0.10
# Client hard limits (2026-11-21): NEVER exceeded, --extended does not lift them.
HARD_PULSE_MAX = 50e-6          # s
HARD_DUTY_MAX = 0.10            # fraction

FP_GPIO_BANK = "FP0"
FP_GPIO_LINES = 0xFF        # 8 front-panel lines on the b2xxmini (bits 0..7)
# How long after the gate pin rises the RF shows up at the TX connector when the
# pulse is the first thing in the burst: 1.32 us in the FPGA plus the radio
# chip's transmit delay. From ONE scope reading (gate vs power detector,
# 2026-11-12) combined with the self-receive capture; it includes that
# detector's response time. The RF also ENDS this long after the pulse's last
# sample goes in, so a gate tail has to be counted from there.
RF_EXIT_DELAY = 1.48e-6
GATE_START_LEAD = 0.2       # s of head start for the first timed burst
SEND_TIMEOUT = 0.5          # generous, so send() blocks rather than returning a
                            # partial burst (a partial burst never gets its
                            # end_of_burst, which latches the gate HIGH)
RESYNC_MIN_LEAD = 0.010     # s. Skip PRI slots only once the queue lead drops
                            # this low; below it, bursts risk arriving late and
                            # being dropped.
# Measured on this Pi 2026-11-12: gated bursts are defect-free to 9 kHz and
# break at 10 kHz (the host plateaus near 8200 timed send() calls/s). This caps
# the BURST rate, not the pulse rate -- batch gating puts many pulses in one
# burst, which is how you gate a 200 kHz pulse train.
GATE_BURST_RATE_MAX = 9000.0


def parse_args():
    p = argparse.ArgumentParser(description=__doc__,
                                formatter_class=argparse.ArgumentDefaultsHelpFormatter)
    p.add_argument("--freq", type=float, default=1e9, help="carrier (center) frequency, Hz")
    p.add_argument("--rate", type=float, default=25e6, help="TX sample rate, Hz")
    p.add_argument("--chirp-bw", type=float, default=20e6,
                   help="LFM upchirp sweep width, Hz, centered on carrier (0 = CW pulse, max 20e6)")
    p.add_argument("--chirp-dir", choices=("up", "down"), default="up",
                   help="LFM sweep direction (--chirp-bw 0 = constant frequency)")
    p.add_argument("--prf", type=float, default=1000.0, help="pulse repetition frequency, Hz")
    p.add_argument("--pulse-len", type=float, default=30e-6, help="pulse length, s")
    p.add_argument("--duty", type=float, default=None,
                   help="duty cycle 0.01..0.10; if given, overrides --pulse-len")
    p.add_argument("--gain", type=float, default=60.0, help="TX gain, dB (B206mini: 0..89.75)")
    p.add_argument("--amp", type=float, default=0.7, help="baseband amplitude, 0..1")
    p.add_argument("--duration", type=float, default=0.0,
                   help="stop after this many seconds (0 = run until Ctrl-C)")
    p.add_argument("--args", type=str,
                   default="num_send_frames=256,master_clock_rate=50e6",
                   help="UHD device args")
    p.add_argument("--setup-check", action="store_true",
                   help="initialize device and streamer, then exit WITHOUT transmitting")
    p.add_argument("--extended", action="store_true",
                   help="lift the validated parameter ranges (duty <1%% / >10%%, wider "
                        "PRF/pulse); only physical limits remain (pulse fits PRI, BW <= rate)")
    p.add_argument("--gate", action="store_true",
                   help="drive a per-pulse PA gate on front-panel GPIO_0 via ATR_TX; "
                        "switches TX to one timed burst per pulse (see module docstring)")
    p.add_argument("--gate-factor", type=float, default=10.0,
                   help="gate width as a multiple of the pulse length; the chirp is "
                        "centered in the gate, so (factor-1)/2 pulse widths of pad each side")
    p.add_argument("--gate-width", type=float, default=None,
                   help="gate width directly, in seconds (e.g. 2e-6). Overrides "
                        "--gate-factor. Must be >= the pulse and < the PRI.")
    p.add_argument("--gate-tail", type=float, default=0.0,
                   help="keep each per-pulse gate high this long after the RF pulse has "
                        "ended at the connector, s (only the falling edge moves)")
    p.add_argument("--gate-bit", type=int, default=0,
                   help="which FP0 line to gate on (0 = GPIO_0 = header pin 2)")
    p.add_argument("--gate-batch", type=int, default=1,
                   help="pulses per gated burst. >1 gates a BATCH: the gate stays high "
                        "across N pulses, so the host sends one timed burst per batch "
                        "instead of one per pulse. This is what lets you gate at PRFs "
                        "far above the ~9 kHz per-pulse ceiling.")
    p.add_argument("--batch-period", type=float, default=None,
                   help="seconds between batch starts (required with --gate-batch > 1). "
                        "The gate is high for the batch and low for the rest of this.")
    p.add_argument("--gate-group", type=int, default=1,
                   help="N INDIVIDUALLY gated pulses per group: N pulses, N gate pulses, "
                        "at the full --prf spacing. The group is pre-queued into the "
                        "device FIFO, so the host only has to average N/--group-period "
                        "sends/s -- which is how 200 kHz per-pulse gating is reachable.")
    p.add_argument("--group-period", type=float, default=None,
                   help="seconds between group starts (required with --gate-group > 1)")
    return p.parse_args()


def validate_pulse_params(a):
    """Returns pulse_len (s). Errors on out-of-range inputs, warns on derived values.
    With --extended the validated ranges become warnings; only physical limits
    (pulse fits PRI, BW <= rate, checked elsewhere) still abort."""
    fail = (lambda msg: print(f"[extended] {msg}")) if a.extended else sys.exit
    if not (BW_MIN <= a.chirp_bw <= BW_MAX):
        fail(f"chirp BW {a.chirp_bw/1e6:.2f} MHz outside device range "
             f"{BW_MIN/1e6:.0f}..{BW_MAX/1e6:.0f} MHz (0 = CW pulse)")
    if not (PRF_MIN <= a.prf <= PRF_MAX):
        fail(f"PRF {a.prf} Hz outside device range {PRF_MIN:.0f}..{PRF_MAX:.0f} Hz")

    if a.duty is not None:
        if not (DUTY_MIN <= a.duty <= DUTY_MAX):
            fail(f"duty {a.duty} outside device range {DUTY_MIN}..{DUTY_MAX}")
        pulse_len = a.duty / a.prf
        if not (PULSE_MIN <= pulse_len <= PULSE_MAX):
            fail(f"duty {a.duty*100:.1f}% at PRF {a.prf:.0f} Hz needs a "
                 f"{pulse_len*1e6:.1f} us pulse — outside "
                 f"{PULSE_MIN*1e6}..{PULSE_MAX*1e6} us. Pick a different PRF/duty combo.")
    else:
        pulse_len = a.pulse_len
        if not (PULSE_MIN <= pulse_len <= PULSE_MAX):
            fail(f"pulse length {pulse_len*1e6:.2f} us outside device range "
                 f"{PULSE_MIN*1e6}..{PULSE_MAX*1e6} us")

    duty = pulse_len * a.prf
    if pulse_len > HARD_PULSE_MAX * (1 + 1e-9):
        sys.exit(f"pulse {pulse_len*1e6:.2f} us is over the hard limit of "
                 f"{HARD_PULSE_MAX*1e6:.0f} us")
    if duty > HARD_DUTY_MAX * (1 + 1e-9):
        sys.exit(f"duty {duty*100:.3f}% is over the hard limit of {HARD_DUTY_MAX*100:.0f}%")
    if duty >= 1.0:
        sys.exit(f"duty {duty*100:.1f}% >= 100%: pulse ({pulse_len*1e6:.2f} us) "
                 f"does not fit the PRI at PRF {a.prf:.0f} Hz")
    if not (DUTY_MIN <= duty <= DUTY_MAX):
        print(f"[warn] derived duty cycle {duty*100:.3f}% is outside the 1..10% range "
              f"(pulse {pulse_len*1e6:.2f} us x PRF {a.prf:.0f} Hz)")
    return pulse_len


def signed_bw(a):
    """Sweep for the phase formulas: +BW sweeps up (-BW/2 -> +BW/2), -BW sweeps down."""
    return -a.chirp_bw if a.chirp_dir == "down" else a.chirp_bw


def describe_mod(a):
    if a.chirp_bw == 0:
        return "CW pulse (no sweep)"
    lo, hi = (a.freq - a.chirp_bw / 2) / 1e6, (a.freq + a.chirp_bw / 2) / 1e6
    if a.chirp_dir == "down":
        return f"downchirp {a.chirp_bw/1e6:.1f} MHz ({hi:.1f} -> {lo:.1f} MHz)"
    return f"upchirp {a.chirp_bw/1e6:.1f} MHz ({lo:.1f} -> {hi:.1f} MHz)"


def enforce_hard_limits(n_pulse, n_pri, rate):
    """Check the QUANTISED pulse (whole samples), the way the radio sends it."""
    if n_pulse / rate > HARD_PULSE_MAX * (1 + 1e-9):
        sys.exit(f"pulse {n_pulse/rate*1e6:.2f} us is over the hard limit of "
                 f"{HARD_PULSE_MAX*1e6:.0f} us")
    if n_pulse > HARD_DUTY_MAX * n_pri * (1 + 1e-9):
        sys.exit(f"duty {n_pulse/n_pri*100:.3f}% (whole samples) is over the hard limit of "
                 f"{HARD_DUTY_MAX*100:.0f}%. Lower the duty or the PRF.")


def make_pulse_buffer(rate, bw, pulse_len, prf, amp):
    """One full PRI (chirp pulse + zeros), tiled to a large buffer."""
    n_pri = int(round(rate / prf))
    n_pulse = max(2, int(round(rate * pulse_len)))
    if n_pulse > n_pri:
        sys.exit("pulse longer than PRI — reduce pulse length or PRF")
    enforce_hard_limits(n_pulse, n_pri, rate)

    # LFM upchirp: instantaneous freq sweeps -bw/2 -> +bw/2 across the pulse
    # (centered on the carrier). bw=0 collapses to phase=0, i.e. a CW pulse.
    t = np.arange(n_pulse) / rate
    dur = n_pulse / rate
    k = bw / dur                        # sweep rate, Hz/s (0 for CW)
    phase = 2 * np.pi * (-bw / 2 * t + 0.5 * k * t * t)
    pri = np.zeros(n_pri, np.complex64)
    pri[:n_pulse] = (amp * np.exp(1j * phase)).astype(np.complex64)

    # tile to >= 250k samples (~10 ms at 25 MS/s) so each send() call is large
    reps = max(1, int(np.ceil(250_000 / n_pri)))
    # shape (1, N): pyuhd send() expects channels x samples
    return np.tile(pri, reps).reshape(1, -1), n_pulse, n_pri


def validate_batch_gate(a, pulse_len):
    """Batch gating: one timed burst holds N pulses, so the host sends one
    command per BATCH instead of per pulse. Returns (gate width s, period s)."""
    if a.gate_batch < 1:
        sys.exit(f"--gate-batch {a.gate_batch} must be at least 1")
    if a.batch_period is None:
        sys.exit("--gate-batch > 1 needs --batch-period (seconds between batch starts)")
    pri = 1.0 / a.prf
    if pulse_len > pri:
        sys.exit(f"pulse {pulse_len*1e6:.3f} us does not fit the {pri*1e6:.3f} us "
                 f"intra-batch PRI at PRF {a.prf:.0f} Hz")
    # one PRI of guard ahead of the batch; the last PRI's own tail guards the end
    gate_w = (pri - pulse_len) + a.gate_batch * pri
    if gate_w >= a.batch_period:
        sys.exit(f"batch gate {gate_w*1e6:.2f} us ({a.gate_batch} pulses) does not fit "
                 f"the {a.batch_period*1e6:.2f} us batch period. Raise --batch-period "
                 f"or lower --gate-batch.")
    batch_rate = 1.0 / a.batch_period
    if batch_rate > GATE_BURST_RATE_MAX:
        sys.exit(f"batch rate {batch_rate:.0f}/s exceeds the measured ceiling of "
                 f"{GATE_BURST_RATE_MAX:.0f}/s. Raise --batch-period, or put more "
                 f"pulses in each batch with --gate-batch.")
    return gate_w, a.batch_period


def validate_group_gate(a, pulse_len, gate_w):
    """Group mode: N separately-gated pulses, pre-queued, repeating every
    --group-period. The host does not have to keep up with the PULSE rate, only
    with the AVERAGE rate N/group_period, because the whole group is handed to
    the device ahead of time and the FPGA fires each burst off its own
    timestamp."""
    if a.group_period is None:
        sys.exit("--gate-group > 1 needs --group-period (seconds between group starts)")
    pri = 1.0 / a.prf
    span = a.gate_group * pri                      # how long the group occupies
    if span > a.group_period:
        sys.exit(f"group of {a.gate_group} pulses spans {span*1e6:.2f} us, which does "
                 f"not fit the {a.group_period*1e6:.2f} us group period. Raise "
                 f"--group-period or lower --gate-group.")
    avg_rate = a.gate_group / a.group_period
    if avg_rate > GATE_BURST_RATE_MAX:
        sys.exit(f"{avg_rate:.0f} bursts/s average ({a.gate_group} pulses every "
                 f"{a.group_period*1e3:.2f} ms) exceeds the measured host ceiling of "
                 f"{GATE_BURST_RATE_MAX:.0f}/s. Raise --group-period, or lower "
                 f"--gate-group.")
    if gate_w >= pri:
        sys.exit(f"gate {gate_w*1e6:.3f} us does not fit the {pri*1e6:.3f} us pulse "
                 f"spacing — consecutive gates would merge into one")
    return gate_w


def validate_gate(a, pulse_len):
    """Returns the gate width (s). The gate has to fit inside the PRI, or
    consecutive bursts would overlap and ATR would never drop."""
    if a.gate_batch > 1 and a.gate_group > 1:
        sys.exit("--gate-batch and --gate-group are different modes; pick one. "
                 "batch = ONE gate across N pulses, group = N gates for N pulses.")
    if a.gate_batch > 1:
        return validate_batch_gate(a, pulse_len)[0]
    if a.gate_width is not None:
        gate_w = a.gate_width
        if gate_w < pulse_len:
            sys.exit(f"--gate-width {gate_w*1e6:.3f} us is narrower than the "
                     f"{pulse_len*1e6:.3f} us pulse it is supposed to cover")
    else:
        if a.gate_factor < 1.0:
            sys.exit(f"--gate-factor {a.gate_factor} is below 1, which would make the "
                     f"gate narrower than the pulse it is supposed to cover")
        gate_w = pulse_len * a.gate_factor
    total = gate_w                           # what the pin actually stays high for
    if a.gate_tail > 0:
        lead_t = (gate_w - pulse_len) / 2
        total = max(gate_w, lead_t + pulse_len + RF_EXIT_DELAY) + a.gate_tail
    if a.gate_group > 1:
        validate_group_gate(a, pulse_len, total)
        return gate_w
    pri = 1.0 / a.prf
    if total >= pri:
        sys.exit(f"gate {total*1e6:.3f} us does not fit the {pri*1e6:.3f} us PRI at "
                 f"PRF {a.prf:.0f} Hz. Use --gate-width under {pri*1e6:.3f} us, or "
                 f"--gate-factor under {pri/pulse_len:.2f}, or lower --prf.")
    if total > 0.5 * pri:
        print(f"[gate] WARNING: gate duty is {total/pri*100:.1f} % — the PA is on for "
              f"most of the PRI, which may not be what you want thermally")
    return gate_w


def setup_pa_gate(usrp, bit):
    """Point one FP0 line at ATR_TX, so it is high exactly while a burst streams.

    CTRL and DDR are written for all 8 lines in a single call on purpose: on
    B2xx those two attributes take a path that ignores the mask and forces every
    bit you leave out to ATR mode (CTRL) or input (DDR). Read-modify-write does
    not work here. The ATR_* attributes do honor the mask.
    See CLAUDE.md, "Verified UHD GPIO/ATR reference"."""
    mask = 1 << bit
    banks = usrp.get_gpio_banks(0)          # the mboard argument is required
    if FP_GPIO_BANK not in banks:
        sys.exit(f"device has no {FP_GPIO_BANK} GPIO bank (found {banks})")
    usrp.set_gpio_attr(FP_GPIO_BANK, "CTRL", mask, FP_GPIO_LINES)   # 1 = ATR
    usrp.set_gpio_attr(FP_GPIO_BANK, "DDR", mask, FP_GPIO_LINES)    # 1 = output
    usrp.set_gpio_attr(FP_GPIO_BANK, "ATR_0X", 0, mask)      # idle        -> low
    usrp.set_gpio_attr(FP_GPIO_BANK, "ATR_RX", 0, mask)      # rx only     -> low
    usrp.set_gpio_attr(FP_GPIO_BANK, "ATR_XX", 0, mask)      # full duplex -> low
    usrp.set_gpio_attr(FP_GPIO_BANK, "ATR_TX", mask, mask)   # tx only     -> HIGH
    print(f"[gate] {FP_GPIO_BANK} GPIO_{bit} (mask 0x{mask:02x}) now driven by ATR_TX")


def park_pa_gate(usrp, bit):
    """Leave the line an output driving LOW — deliberately not back to an input.
    Every front-panel pin has an FPGA pullup, so an input floats high, and a
    floating-high PA gate means 'amplifier enabled'."""
    mask = 1 << bit
    try:
        usrp.set_gpio_attr(FP_GPIO_BANK, "CTRL", 0, FP_GPIO_LINES)     # all manual
        usrp.set_gpio_attr(FP_GPIO_BANK, "DDR", mask, FP_GPIO_LINES)   # ours stays output
        usrp.set_gpio_attr(FP_GPIO_BANK, "OUT", 0, mask)               # drive low
        print(f"[gate] GPIO_{bit} parked as an output driving LOW")
    except RuntimeError as e:
        print(f"[gate] WARNING: could not park the gate low: {e}")
        print(f"[gate] the pin may be floating HIGH on the FPGA pullup — "
              f"treat the PA as live until you have measured the pin")


def make_gate_burst(rate, bw, pulse_len, gate_w, amp, tail=0.0):
    """One burst: the chirp centered in a zero-padded window gate_w seconds long,
    plus `tail` seconds of zeros appended so the gate falls that much later.
    ATR_TX is high for the whole burst, padding included, which is what gives the
    PA settling time ahead of the RF and keeps the gate up until the RF tail has
    drained."""
    n_pulse = max(2, int(round(rate * pulse_len)))
    n_gate = max(n_pulse, int(round(rate * gate_w)))

    # same LFM upchirp as make_pulse_buffer, just placed inside a wider window
    t = np.arange(n_pulse) / rate
    dur = n_pulse / rate
    k = bw / dur
    phase = 2 * np.pi * (-bw / 2 * t + 0.5 * k * t * t)

    lead = (n_gate - n_pulse) // 2
    if tail > 0:
        # count the tail from where the RF ends at the connector (see RF_EXIT_DELAY)
        n_gate = (max(n_gate, lead + n_pulse + int(round(rate * RF_EXIT_DELAY)))
                  + int(round(rate * tail)))
    burst = np.zeros(n_gate, np.complex64)
    burst[lead:lead + n_pulse] = (amp * np.exp(1j * phase)).astype(np.complex64)
    return burst.reshape(1, -1), n_pulse, n_gate, lead


def make_batch_burst(rate, bw, pulse_len, prf, n_batch, amp):
    """One burst holding n_batch chirps spaced at the intra-batch PRI, with a
    lead-in of zeros. ATR holds the gate high across the whole thing, so the host
    sends one timed burst per BATCH rather than per pulse — which is what lets
    the gate work at pulse rates far above the per-pulse ceiling.

    The last PRI's own trailing zeros guard the end; the lead-in matches them."""
    n_pri = int(round(rate / prf))
    n_pulse = max(2, int(round(rate * pulse_len)))
    if n_pulse > n_pri:
        sys.exit("pulse longer than the intra-batch PRI")

    t = np.arange(n_pulse) / rate
    dur = n_pulse / rate
    k = bw / dur
    phase = 2 * np.pi * (-bw / 2 * t + 0.5 * k * t * t)
    pri = np.zeros(n_pri, np.complex64)
    pri[:n_pulse] = (amp * np.exp(1j * phase)).astype(np.complex64)

    lead = n_pri - n_pulse
    burst = np.concatenate([np.zeros(lead, np.complex64), np.tile(pri, n_batch)])
    return burst.reshape(1, -1), n_pulse, n_pri, lead, burst.size


def try_realtime():
    try:
        os.sched_setscheduler(0, os.SCHED_FIFO, os.sched_param(60))
        print("[rt] SCHED_FIFO priority 60 set")
    except (PermissionError, AttributeError):  # AttributeError: macOS has no sched_setscheduler
        print("[rt] WARNING: no permission for real-time priority.")
        print("     For best results run:  sudo python3 chirp_tx.py ...")


def run_gated(usrp, streamer, a, pulse_len, gate_w, actual_rate):
    """One timed burst per pulse, with the gate on GPIO_0 following ATR_TX.

    Each burst carries its own time_spec and the FPGA fires it at that tick, so
    we are not relying on 2000 real-time USB round-trips a second — bursts queue
    ahead in the device FIFO and send() self-throttles on flow control."""
    batching = a.gate_batch > 1
    if batching:
        burst, n_pulse, n_intra, lead, n_gate = make_batch_burst(
            actual_rate, signed_bw(a), pulse_len, a.prf, a.gate_batch, a.amp)
        n_period = int(round(actual_rate * a.batch_period))
    else:
        burst, n_pulse, n_gate, lead = make_gate_burst(
            actual_rate, signed_bw(a), pulse_len, gate_w, a.amp, a.gate_tail)
        n_intra = n_period = int(round(actual_rate / a.prf))
    enforce_hard_limits(n_pulse, n_intra, actual_rate)
    if n_gate > n_period:
        sys.exit(f"gate burst ({n_gate} samp) longer than its period ({n_period} samp)")

    grouping = a.gate_group > 1
    pri = n_period / actual_rate                 # time between burst starts
    actual_prf = actual_rate / n_intra           # pulse rate (intra-batch when batching)
    actual_pl = n_pulse / actual_rate
    actual_gate = n_gate / actual_rate
    mod = describe_mod(a)
    print(f"[tx] PRF {actual_prf:.1f} Hz | pulse {actual_pl*1e6:.2f} us ({n_pulse} samp) "
          f"| duty {actual_prf*actual_pl*100:.2f}% | {mod}")
    if batching:
        print(f"[gate] BATCH of {a.gate_batch} pulses | gate {actual_gate*1e6:.2f} us "
              f"({n_gate} samp) every {pri*1e6:.2f} us | gate duty "
              f"{actual_gate/pri*100:.2f}% | {1/pri:.0f} gate pulses/s "
              f"(ceiling {GATE_BURST_RATE_MAX:.0f}/s)")
        print(f"[gate] inside the batch: {a.gate_batch} x {actual_pl*1e6:.2f} us pulses "
              f"spaced {n_intra/actual_rate*1e6:.2f} us "
              f"| pad {lead/actual_rate*1e6:.2f} us lead / "
              f"{(n_intra-n_pulse)/actual_rate*1e6:.2f} us trail")
    else:
        print(f"[gate] width {actual_gate*1e6:.2f} us ({n_gate} samp) | period {pri*1e6:.2f} us "
              f"| gate duty {actual_gate/pri*100:.2f}% "
              f"| pad {lead/actual_rate*1e6:.2f} us lead / "
              f"{(n_gate-lead-n_pulse)/actual_rate*1e6:.2f} us trail")
    if grouping:
        span = a.gate_group * pri
        print(f"[gate] GROUP of {a.gate_group} separately-gated pulses every "
              f"{a.group_period*1e3:.3f} ms | group spans {span*1e6:.2f} us "
              f"| {a.gate_group} gate pulses per group, {a.gate_group/a.group_period:.0f} "
              f"bursts/s average (ceiling {GATE_BURST_RATE_MAX:.0f}/s)")
        print(f"[gate] the group is pre-queued, so the FPGA fires each burst off its own "
              f"timestamp at {pri*1e6:.2f} us spacing — the host never has to keep up "
              f"with the {1/pri:.0f} Hz pulse rate")
    print(f"[gate] measure with:  python3 gate_monitor.py "
          f"--expect-width {actual_gate:.9g} --expect-period {pri:.9g}")

    setup_pa_gate(usrp, a.gate_bit)

    if a.setup_check:
        print("[setup-check] device + streamer + GPIO OK, exiting without transmitting.")
        park_pa_gate(usrp, a.gate_bit)
        return

    md = uhd.types.TXMetadata()
    md.start_of_burst = True
    md.end_of_burst = True
    md.has_time_spec = True

    amd = uhd.types.TXAsyncMetadata()
    underflows = late = other_events = 0

    running = True
    def stop(*_):
        nonlocal running
        running = False
    signal.signal(signal.SIGINT, stop)
    signal.signal(signal.SIGTERM, stop)

    # keep the word "transmitting" — tech_gui.py watches the log for it to know
    # the device finished loading firmware/FPGA and is actually on air
    print("[tx] transmitting (gated)... Ctrl-C to stop"
          + (f" (auto-stop after {a.duration:.0f} s)" if a.duration > 0 else ""))
    t0 = usrp.get_time_now().get_real_secs() + GATE_START_LEAD
    # Closes a burst that send() left open. UHD only sets end_of_burst on the
    # final fragment, so a short send leaves run_tx — and the gate — HIGH.
    md_eob = uhd.types.TXMetadata()
    md_eob.start_of_burst = False
    md_eob.end_of_burst = True
    md_eob.has_time_spec = False

    k = 0
    short_sends = dropped = resyncs = 0
    t_start = time.monotonic()
    t_report = t_start
    def schedule(i):
        """When burst i fires. In group mode the pulses sit at the full PRI
        spacing inside a group, and groups repeat on group_period."""
        if not grouping:
            return t0 + i * pri
        g, j = divmod(i, a.gate_group)
        return t0 + g * a.group_period + j * pri

    try:
        while running:
            md.time_spec = uhd.types.TimeSpec(schedule(k))
            n = streamer.send(burst, md, SEND_TIMEOUT)
            k += 1
            if n == 0:
                # nothing left the host, so no burst was opened
                dropped += 1
            elif n < n_gate:
                # a fragment went out carrying start_of_burst but never
                # end_of_burst. Close it or the gate stays asserted forever.
                short_sends += 1
                streamer.send(burst[:, n:], md_eob, SEND_TIMEOUT)
            while streamer.recv_async_msg(amd, 0.0):
                ec = amd.event_code
                if ec in (uhd.types.TXMetadataEventCode.underflow,
                          uhd.types.TXMetadataEventCode.underflow_in_packet):
                    underflows += 1      # gate truncated mid-pulse
                elif ec == uhd.types.TXMetadataEventCode.time_error:
                    late += 1            # burst dropped -> missing gate pulse
                elif ec != uhd.types.TXMetadataEventCode.burst_ack:
                    other_events += 1
            now = time.monotonic()
            if now - t_report >= 1.0:
                print(f"[tx] {k} bursts ({k*pri:8.1f} s of pulses) | underflows: {underflows} "
                      f"| late/dropped: {late} | short: {short_sends} | other: {other_events}")
                t_report = now
                # If we have fallen behind device time, every further burst would
                # be late and silently dropped. Skip forward instead of grinding.
                # get_time_now() is a USB round-trip, so only once a second.
                #
                # Compare against RESYNC_MIN_LEAD, not GATE_START_LEAD: flow
                # control settles the queue at whatever depth the device FIFO
                # allows (~135 ms here), which is healthy. Measuring against the
                # 200 ms start lead made this fire every single second and throw
                # away ~6 % of the pulses.
                step = (a.group_period / a.gate_group) if grouping else pri
                lead = schedule(k) - usrp.get_time_now().get_real_secs()
                if lead < RESYNC_MIN_LEAD:
                    skip = int((RESYNC_MIN_LEAD - lead) / step) + 1
                    k += skip
                    resyncs += skip
                    print(f"[tx] resync: only {lead*1e3:.1f} ms of queue lead left, "
                          f"skipped {skip} PRI slots")
            if a.duration > 0 and now - t_start >= a.duration:
                running = False
    finally:
        park_pa_gate(usrp, a.gate_bit)

    print(f"RESULT gated prf={actual_prf:.0f}Hz pulse={actual_pl*1e6:.2f}us "
          f"gate={actual_gate*1e6:.2f}us gate_duty={actual_gate/pri*100:.2f}% "
          f"bursts={k} underflows={underflows} late={late} short={short_sends} "
          f"dropped={dropped} resyncs={resyncs} other={other_events}")
    if late or dropped or resyncs:
        print(f"[tx] WARNING: {late} late + {dropped} unsent + {resyncs} skipped slots — "
              f"that many gate pulses are simply missing. Expect gate_monitor to report "
              f"missed edges. Try sudo (RT priority), the performance governor, "
              f"a lower PRF, or nothing else running on the Pi.")
    if underflows:
        print(f"[tx] WARNING: {underflows} underruns — each one cut a gate pulse short "
              f"mid-pulse, which is the dangerous case for a real PA.")
    if short_sends:
        print(f"[tx] WARNING: {short_sends} partial sends — each was force-terminated to "
              f"stop the gate latching high, but those pulses are malformed.")


def main():
    a = parse_args()
    if a.chirp_bw > a.rate:
        sys.exit(f"chirp bandwidth ({a.chirp_bw/1e6} MHz) exceeds sample rate ({a.rate/1e6} MS/s)")
    pulse_len = validate_pulse_params(a)
    gate_w = None
    if a.gate:
        gate_w = validate_gate(a, pulse_len)
        if a.gain > 0:
            print(f"[gate] WARNING: --gain {a.gain:.1f} dB with the PA gate enabled. "
                  f"Gate work is meant to run at --gain 0 into a 50 ohm load or no "
                  f"antenna, with no amplifier connected. See CLAUDE.md.")

    try_realtime()

    usrp = uhd.usrp.MultiUSRP(a.args)
    usrp.set_tx_rate(a.rate)
    usrp.set_tx_freq(uhd.types.TuneRequest(a.freq))
    usrp.set_tx_gain(a.gain)
    usrp.set_tx_bandwidth(a.rate)

    actual_rate = usrp.get_tx_rate()
    print(f"[usrp] {usrp.get_mboard_name()}  freq={usrp.get_tx_freq()/1e6:.3f} MHz  "
          f"rate={actual_rate/1e6:.3f} MS/s  gain={usrp.get_tx_gain():.1f} dB")
    if abs(actual_rate - a.rate) > 1.0:
        print(f"[usrp] WARNING: requested {a.rate/1e6} MS/s, got {actual_rate/1e6} MS/s")

    st_args = uhd.usrp.StreamArgs("fc32", "sc16")
    if a.gate:
        # next_burst: an underrun costs exactly one pulse. Never "wait", which
        # leaves TX dead until reset; the default next_packet would resume
        # mid-burst and emit a runt gate.
        st_args.args = "underflow_policy=next_burst"
    streamer = usrp.get_tx_stream(st_args)

    if a.gate:
        return run_gated(usrp, streamer, a, pulse_len, gate_w, actual_rate)

    buf, n_pulse, n_pri = make_pulse_buffer(actual_rate, signed_bw(a), pulse_len, a.prf, a.amp)
    actual_prf = actual_rate / n_pri
    actual_pl = n_pulse / actual_rate
    mod = describe_mod(a)
    print(f"[tx] PRF {actual_prf:.1f} Hz | pulse {actual_pl*1e6:.2f} us ({n_pulse} samp) "
          f"| duty {actual_prf*actual_pl*100:.2f}% | {mod} "
          f"| buffer {buf.shape[1]} samp ({buf.shape[1]/actual_rate*1e3:.1f} ms)")

    if a.setup_check:
        print("[setup-check] device + streamer OK, exiting without transmitting.")
        return

    md = uhd.types.TXMetadata()
    md.start_of_burst = False
    md.end_of_burst = False
    md.has_time_spec = False

    amd = uhd.types.TXAsyncMetadata()
    underflows = 0
    other_events = 0

    running = True
    def stop(*_):
        nonlocal running
        running = False
    signal.signal(signal.SIGINT, stop)
    signal.signal(signal.SIGTERM, stop)

    print("[tx] transmitting... Ctrl-C to stop"
          + (f" (auto-stop after {a.duration:.0f} s)" if a.duration > 0 else ""))
    sent = 0
    t_start = time.monotonic()
    t_report = t_start
    while running:
        sent += streamer.send(buf, md)
        while streamer.recv_async_msg(amd, 0.0):
            ec = amd.event_code
            if ec in (uhd.types.TXMetadataEventCode.underflow,
                      uhd.types.TXMetadataEventCode.underflow_in_packet):
                underflows += 1
            elif ec != uhd.types.TXMetadataEventCode.burst_ack:
                other_events += 1
        now = time.monotonic()
        if now - t_report >= 1.0:
            print(f"[tx] {sent/actual_rate:8.1f} s sent | underflows: {underflows} "
                  f"| other events: {other_events}")
            t_report = now
        if a.duration > 0 and now - t_start >= a.duration:
            running = False

    # clean shutdown: send an end-of-burst so the DAC stops cleanly
    md.end_of_burst = True
    streamer.send(np.zeros((1, 0), np.complex64), md)
    print(f"RESULT prf={a.prf:.0f}Hz pulse={actual_pl*1e6:.2f}us "
          f"duty={actual_prf*actual_pl*100:.2f}% sent={sent/actual_rate:.1f}s "
          f"underflows={underflows} other={other_events}")


if __name__ == "__main__":
    main()
