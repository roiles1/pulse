# Pulsed LFM Chirp — B206mini TX + HackRF Verification

RF front-end experiments for a tumor-detection medical device.
Transmitter: Ettus **USRP B206mini** on a **Raspberry Pi 5**.
Independent receive-side verification: **HackRF One** on a Mac.

## Waveform

Pulsed LFM **upchirp**, centered on the carrier: each pulse sweeps from
−BW/2 to +BW/2 around 1 GHz (BW = 20 MHz sweeps 990 → 1010 MHz).
BW = 0 gives an unmodulated **CW pulse**. Between pulses the stream is
zero-filled and runs continuously at 25 MS/s, so USB load — and underrun
behavior — is identical at any duty cycle.

Validated parameter ranges:

| Parameter | Range |
|---|---|
| Chirp bandwidth | 0 (CW) … 20 MHz |
| PRF | 333 … 2000 Hz |
| Pulse length | 0.3 … 50 µs |
| Duty cycle | 1 … 10 % (derived = PRF × pulse; out-of-range warns) |

Note: not every combination is physically possible — e.g. 10 % duty at
333 Hz would need a 300 µs pulse. The scripts reject infeasible combos
with a clear message.

## Files

| File | Runs on | Purpose |
|---|---|---|
| `chirp_tx.py` | Pi | The transmitter. `--prf`, `--pulse-len` or `--duty`, `--chirp-bw`, `--gain`, `--duration`; counts underruns per second |
| `run_test_sequence.py` | Pi | Transmits every test in `tests.json`, 10 s each, 6 s silence gaps |
| `hackrf_verify.py` | Mac | Captures each test with the HackRF and PASS/FAILs PRF, pulse width, duty, chirp BW + upchirp direction, carrier offset |
| `tests.json` | both | The shared test plan — **order matters**, both sides read the same file |
| `selftest_synthetic.py` | either | Hardware-free regression test of the analyzer DSP (synthesizes HackRF-format captures) |
| `usb_check.sh` | Pi | Verifies the USRP negotiated USB 3 (loads firmware first — see gotcha below) |
| `gate_monitor.py` | Pi | Measures the PA gate with the Pi's own GPIO — no scope, no RF access |
| `gate_sim.py` | Pi | Drives a known pulse train on a Pi pin, to self-test `gate_monitor.py` with no USRP |

## Setup

### Pi (transmit side)
Already working on this Pi: UHD 4.10 + python3-uhd. Each boot:

```bash
echo performance | sudo tee /sys/devices/system/cpu/cpu*/cpufreq/scaling_governor
./usb_check.sh        # must say SuperSpeed / 5000 Mbps
```

### Mac (verify side)

```bash
brew install hackrf
pip3 install numpy
hackrf_info           # must list the HackRF
python3 selftest_synthetic.py   # optional: verify the analyzer, no hardware needed
```

### RF connection — pick one

- **Over the air**: small antennas on both, 0.5–2 m apart, TX `--gain 40`
  (default). Do not use the HackRF `--amp` unless the signal is weak.
- **Cabled**: SMA through **at least 30 dB of attenuation**, TX `--gain 20`.
  The HackRF front end is damaged above ~+10 dBm — never cable directly.

1 GHz is licensed spectrum: keep it cabled/attenuated or very low power
indoors, per your local regulations.

## Running the verification

Order matters — the two sides sync by detecting signal/silence, not clocks:

```bash
# 1. Mac — start FIRST, it waits for the Pi:
python3 hackrf_verify.py

# 2. Pi:
sudo python3 run_test_sequence.py
```

~2.5 min total for the 8 tests, per-test detail plus a final summary
table on the Mac. Single test on both sides: `--only chirp_full_bw`.

You can also analyze any recorded int8-interleaved IQ capture offline:

```bash
python3 hackrf_verify.py --analyze-file cap.iq --test chirp_full_bw
```

## The 8 test cases

| # | Name | BW | PRF | Pulse | Duty | Checks |
|---|---|---|---|---|---|---|
| 1 | `cw_pulse` | 0 | 1 kHz | 30 µs | 3 % | no sweep, carrier |
| 2 | `chirp_full_bw` | 20 MHz | 1 kHz | 30 µs | 3 % | BW, upchirp |
| 3 | `chirp_mid_bw` | 10 MHz | 1 kHz | 30 µs | 3 % | BW, upchirp |
| 4 | `min_prf` | 20 MHz | 333 Hz | 30 µs | 1 % | PRF limit |
| 5 | `max_pulse_min_prf` | 20 MHz | 333 Hz | 50 µs | 1.7 % | pulse limit |
| 6 | `max_prf_min_duty` | 20 MHz | 2 kHz | 5 µs | 1 % | steepest sweep |
| 7 | `max_duty` | 20 MHz | 2 kHz | 50 µs | 10 % | heaviest case |
| 8 | `min_pulse` | 20 MHz | 2 kHz | 0.3 µs | 0.06 % | detection only¹ |

¹ 0.3 µs is ~6 samples at the HackRF's 20 MS/s — pulse presence, PRF and
width are checked, but the sweep can't be measured that short.

Tolerances (in `hackrf_verify.py`): PRF ±3 %, width ±25 % (min 0.25 µs),
duty ±30 %, BW ±25 % + sweep must be positive (upchirp), carrier within
±150 kHz (covers B206 2 ppm + HackRF 20 ppm oscillator error).

## Verification status

- **TX side**: all 8 cases transmitted from the B206mini with **0 underruns**
  each (10–60 s runs), even without RT priority and with the `ondemand`
  governor.
- **Analyzer DSP**: all 8 cases pass `selftest_synthetic.py` (synthetic
  captures with noise, DC offset, 15 kHz LO error, random pulse phase).
- **Live HackRF capture path** (`hackrf_transfer` invocation, gain choice,
  signal-detection sync): not yet exercised against real hardware — first
  live run may need `--lna/--vga` tuning. Start with defaults; if SNR
  printed per test is < 20 dB, raise gains or move antennas closer.

## PA gate (SSPA)

`chirp_tx.py --gate` drives a per-pulse TTL gate for an external SSPA on the
USRP front-panel **GPIO_0**, using ATR.

**Read `CLAUDE.md` before wiring or connecting an amplifier.** It carries the
safety rules and the verified UHD GPIO reference. The short version of why this
matters: the pin **floats HIGH** on an FPGA pullup from power-on until this
script configures it, so a directly-wired PA is *enabled* during boot and FPGA
load. That is not fail-safe.

### How it works

`--gate` changes the TX structure, it is not just a GPIO call:

- **Without `--gate`**: one continuous stream, zero-filled between chirps. The
  radio transmits 100 % of the time, so ATR_TX would sit high forever — a
  stuck-high gate, useless for gating a PA.
- **With `--gate`**: **one timed burst per pulse.** ATR_TX follows the radio's
  `run_tx`, which drops at `end_of_burst`, so the pin falls between bursts.

The gate is `--gate-factor` × the pulse length, with the chirp **centered** in
it and zeros either side. The padding is load-bearing: the ATR edge *leads* the
RF by the AD9361's TX latency, which UHD neither documents nor compensates, so
without a trailing pad the gate would close while the last of the RF is still
coming out. Factor 10 gives 4.5 pulse-widths of margin on each side.

| `--gate-factor` | 5 µs pulse @ 2 kHz PRF | Gate duty |
|---|---|---|
| 10 | 50 µs gate / 500 µs period | 10 % |
| 4 | 20 µs gate / 500 µs period | 4 % |

The gate must fit inside the PRI; the script rejects combinations that don't and
tells you the maximum factor for your PRF.

### Measuring it without a scope

**If you have a scope, use the scope.** It gives absolute edge timing, rise/fall
shape, overshoot, and — against a power detector — the gate-vs-RF offset, none
of which the Pi-side monitor can see. `gate_monitor.py` is a substitute for not
having one, plus the one job a scope is bad at: long unattended soak runs that
count missing pulses and exit non-zero (`--duration 1200`), suitable for
dropping into `run_test_sequence.py`.

`gate_monitor.py` reads the gate with the Pi's own GPIO, using libgpiod v2
kernel edge timestamps:

```
USRP GPIO header pin 2 (GPIO_0) --[1 kOhm]--> Pi header pin 11 (GPIO17)
USRP GPIO header pin 6 (GND)    ------------> Pi header pin 9  (GND)
```

**Check the connector designator against your board first.** UHD 4.10's pinout
table calls the 12-pin GPIO header **J6** and calls J5 the **JTAG** header. Pin
2 = GPIO_0 and pin 6 = GND match that table; only the J-number is in doubt.
Never connect the 3.3 V pins (1 and 7) or anything 5 V to the Pi.

```bash
# terminal 1
python3 chirp_tx.py --freq 2000e6 --prf 2000 --pulse-len 5e-6 \
    --gate --gate-factor 10 --gain 0 --duration 30
# terminal 2 — chirp_tx prints this exact line for you
python3 gate_monitor.py --duration 30 --expect-width 50e-6 --expect-period 500e-6
```

It prints width / period / duty once a second plus a missed-edge count, flags
**STUCK HIGH** or **no edges**, and `--expect-width` / `--expect-period` /
`--tol` (default 5 µs) give PASS/FAIL and an exit code.

Accuracy is about **±5 µs** — interrupt latency. Good for: is the gate
switching, is it stuck, what are the width/period/duty. It says **nothing**
about gate-vs-RF timing. That needs a scope (see below).

If `chirp_tx` reports **late/dropped** bursts, that many gate pulses are simply
missing, and `gate_monitor`'s missed-edge count should agree. **Underruns** are
worse: each one truncates a gate pulse mid-pulse.

### Self-testing the monitor with no USRP

Only worth doing if you have **no scope and no radio**. With a scope on the
bench, calibrate `gate_monitor.py` by running it alongside the scope on the real
gate instead — same signal, two instruments. That is a better check than this
one, because `gate_sim.py`'s timing is userspace and jitters by hundreds of µs
while the monitor resolves ±5 µs.

`gate_sim.py` drives a known pulse train from the Pi so you can validate
`gate_monitor.py` with no radio and no RF. Jumper **pin 13 (GPIO27) → pin 11
(GPIO17)**, disconnect the USRP gate wire first so two outputs aren't fighting,
then:

```bash
python3 gate_sim.py --duration 20            # terminal 1: 5 ms / 50 ms, 10 % duty
python3 gate_monitor.py --duration 20        # terminal 2: should agree
```

Its timing is userspace, so use the millisecond defaults, not microseconds —
this validates the monitor's arithmetic and its stuck/no-edge logic, not µs
accuracy. `--stuck-high` exercises the STUCK HIGH path.

### What still needs a scope

The **gate-vs-RF offset** is unknown and unbounded by anything in UHD. To
measure it, scope the gate on one channel and a power detector on the other —
**with the detector on the USRP output directly, not on a PA.** Only once that
offset is known, and the padding is confirmed to cover it, does connecting an
amplifier make sense.

## Technician GUI (Mac)

Browser console for the LFM pulse block with **extended duty range**
(below 1% and above 10% — the validated 1–10% band is marked in the UI):

```bash
~/radioconda/bin/python3 tech_gui.py     # or double-click TechGUI.command
# -> http://localhost:8800
```

- **Flash & Transmit** starts `chirp_tx.py --extended`; **Update & Re-flash**
  stops the running TX and flashes again with the edited parameters.
- Live **HackRF spectrum** in the browser (canvas + peak hold), with a blind
  pulse measurement readout (PRF / width / duty / SNR) under the plot.
- TX status shows seconds sent + underflow count; UHD errors (e.g. USRP
  unplugged) surface directly in the page.

## Gotchas learned the hard way

- **USB 2 before firmware**: the B206mini's Cypress FX3 bootloader is
  USB 2-only. Any speed check made before UHD loads the firmware reads
  480 Mbps and looks like a fault. `usb_check.sh` handles this correctly;
  the authoritative sign is UHD printing `Operating over USB 3`.
- **pyuhd 4.10 `send()` wants a 2-D array** (channels × samples); a 1-D
  buffer fails with a confusing "channels (1) does not match dimensions (1)".
- **Scheduler jitter causes sporadic underruns** without `sudo` (RT
  priority) and the `performance` governor — and anything heavy running on
  the Pi (including Claude Code) makes it worse. For clean runs: both
  measures on, nothing else running.
- The CPU governor resets to `ondemand` on every reboot.
