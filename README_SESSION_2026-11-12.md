# Session notes, 12 Nov 2026: PA gate on the B206mini

> Newer notes: see `README_SESSION_2026-11-21.md` (PA gate from the Pi 5, GUI pulse width + duty, LFM profile, hard limits).

What was built, measured and learned in one long bench session on the Raspberry
Pi 5 + USRP B206mini (serial 365C065). Branch `pa-gating`. Everything here was
done with the stock FPGA image; no FPGA code was changed.

`CLAUDE.md` and the "PA gate (SSPA)" section of `README.md` were written early in
the session. Where they disagree with this file, this file is newer.

## Goal

A TTL gate for the external pulse amplifier on USRP front-panel GPIO_0 (12-pin
header, pin 2), synchronized with each RF pulse. Target case: 0.5 us pulse every
5 us (10 % duty), smallest case 0.3 us at 10 % duty.

## What exists now

| File | What it does |
|---|---|
| `chirp_tx.py --gate` | Gate through UHD, one timed burst per `send()`. Modes: per pulse (`--gate-width` / `--gate-factor`), `--gate-group N` (N separately gated pulses, groups repeat slowly), `--gate-batch N` (one gate across N pulses). |
| `gate_stream.py` | Fast path. Continuous per-pulse gating at any PRF by packing many burst packets into each USB transfer. |
| `tech_gui.py` / `tech_gui.html` | Gate controls, live health tiles, automatic switch to the fast path above 9 kHz, "Short gate" checkbox. |
| `gate_monitor.py`, `gate_sim.py` | Pi-GPIO gate monitor and its self-test. Not needed when a scope is available. |

## How the gate works

The gate pin follows ATR_TX, the radio's "a burst is being transmitted" signal.
So one gate pulse needs one burst packet (timestamp + end-of-burst flag).

- **UHD path limit.** One burst per `send()` is one USB transfer. Measured
  ceiling on this Pi: clean to 9 kHz, broken at 10 kHz (about 8200 sends/s).
- **Fast path.** The FPGA finds packet boundaries from the length field in each
  packet header (`gpif2_error_checker.v`), not from USB transfer boundaries.
  `gate_stream.py` lets UHD configure the radio in a child process, then writes
  pre-built packets straight to the TX endpoint with libusb, 127 small bursts
  per transfer. 200 kHz needs only about 1600 transfers/s.
- **Queue depth.** The radio buffers only about 6 ms of bursts. `gate_stream.py`
  keeps 48 transfers queued in the kernel so an ordinary scheduling stall of the
  Python process does not drop pulses.

## Measured facts about the radio

Measured with the USRP's own receiver (TX leaks into RX on the board), captures
time-aligned to the burst schedule, 25 MS/s, 50 MHz master clock.

1. **The gate must stay high for pulse + 1.32 us (33 samples).** The FPGA's
   transmit filters only run while a burst is in progress, and a sample needs
   33 more samples of "transmitting" before it leaves them. What is still inside
   when the burst ends is lost.

   | Gate, for a 0.48 us pulse | RF that came out |
   |---|---|
   | 0.48 us | none |
   | 1.2 us | none |
   | 1.5 us | 0.2 us, partial sweep |
   | 1.8 us or more | full 0.48 us chirp |

2. **The radio's own TX driver amplifier and TRX switch are also switched by
   ATR.** UHD turns them off when idle and they cannot turn on inside a
   sub-microsecond burst. `gate_stream.py` writes the front-end ATR idle
   register so they stay on between pulses. Side effect: a little carrier
   leakage is present between pulses.

3. **The gate pin always rises before the RF.** With the pulse at the start of
   the burst the lead is 1.32 us plus the radio chip's transmit delay. One scope
   reading (gate vs power detector) puts the total at about 1.5 us; that figure
   includes the detector's response time and has not been re-measured.

4. **Gate equal to pulse gives a wrong RF pulse even when it is long.** With a
   5 us pulse and a 5 us gate, the first 0.68 us of RF in each gate is the end
   of the previous pulse and the last 1.32 us of the current pulse is cut off.

5. **GPIO pins float high.** All eight front-panel pins have an FPGA pull-up and
   start as inputs, so the gate reads high until software configures it.

## What this means for the target

- RF of 0.5 us every 5 us at 10 % duty: works, continuous, with a gate of
  1.8 us or wider.
- A gate pin of 0.5 us (or 0.7 us) around a 0.5 us pulse: not possible from the
  USRP pin alone on the stock FPGA. It would need an external delay-and-shorten
  stage triggered by the USRP pin (the Pi's PIO block is a candidate, untested)
  or an FPGA change.
- The amplifier manual asks for the RF to start about 2 us after the gate rises.
  The radio's natural lead of about 1.5 us is close to that.

## Tried and removed

A "PA timing" mode (gate rises a set time before the RF and falls a set time
after it, using leading zeros in the burst) was built, ran clean at 200 kHz and
was verified with the self-receive capture, then removed again at the user's
request. It is not in this commit. Larger USB transfers (16 kB and 32 kB) were
tested clean in the same work and removed with it; `--frame-bytes` still exists
for experiments, default 8176.

## Known problems

- With the default 8176-byte transfers, wide gates at 200 kHz drop pulses: a
  1.84 us gate skipped about 0.2 % of slots, a 2.8 us gate about 0.7 %.
- Health counters on the fast path are a sample (roughly 1 in 10 bursts at
  200 kHz); the FPGA drops status messages the host cannot read in time.
- The GUI's minimum-gate check uses the nominal pulse length, so it refuses a
  1.80 us gate for a 0.5 us pulse although the radio's real pulse is 0.48 us.
  Use 1.84 us.
- The GUI still starts at gain 80 dB. The amplifier manual says to start the
  drive at -25 dBm and never exceed 0 dBm.
- Gate-to-RF timing at the connector has one scope reading behind it. Measure it
  again before connecting the amplifier.

## Quick start

```bash
python3 tech_gui.py          # then open http://localhost:8800
```

For 0.5 us every 5 us: PRF 200000, duty 10 %, tick "Gate on GPIO_0", gate mode
"one gate per pulse (continuous)", set gate by "width in us", gate width 1.84.

Command line equivalent:

```bash
python3 gate_stream.py --freq 2000e6 --prf 200000 --pulse-len 0.5e-6 --gate-width 1.84e-6 --gain 0
```
