# Session notes, 20–21 Nov 2026: PA gate from the Pi 5

Newer than `README_SESSION_2026-11-12.md`, `CLAUDE.md` and `README.md` where they
disagree. Branch `pa-gating`, preset `presets/daniel_2.json`. Bench results with
every scope reading: `PA_gate_bench_results.pdf`. The two gate methods compared
(ours and the colleague's): `PA_gate_options.pdf`.

## What changed

- **`pi_gate.py` (new).** The PA gate is made by the Pi 5's PIO block (RP1,
  `/dev/pio0`, kernel ioctls, no library). USRP GPIO_0 → Pi pin 11 (GPIO17) is
  only the trigger; the gate comes out on Pi pin 13 (GPIO27). On each trigger
  rise the PIO waits a delay and holds the gate for a width, on its 200 MHz
  clock: **5 ns steps**. Counters for triggers, gates and gaps (a missing
  trigger) are printed once a second.
- **`gate_stream.py --zeros-us`.** Puts zeros at the start of every burst so
  GPIO_0 rises early enough for the gate to open the PA turn-on time (2 µs) plus
  the lead before the RF. Same value goes to `pi_gate.py --zeros-us`.
- **`--chirp-dir up|down`** in `gate_stream.py` and `chirp_tx.py`;
  `--chirp-bw 0` is constant frequency.
- **Hard limits (client):** pulse never over 50 µs, duty never over 10 %.
  Checked on the whole-sample values inside `chirp_tx.py` and `gate_stream.py`
  (no `--extended` override) and in the GUI.
- **GUI (`tech_gui.py`):**
  - The user sets the **pulse width (0.3–50 µs)** and **duty (0.1–10 %)**. The
    PRF is calculated: the pulse is rounded to whole 25 MS/s samples (40 ns;
    0.3 µs becomes 0.32 µs), then the shortest whole-sample period that keeps
    the duty at or under the request is used (0.32 µs at 10 % → 312.5 kHz).
  - **LFM profile:** rising, falling or constant frequency.
  - **"PA gate from the Pi"** block: lead %, tail %, PA turn-on, PA turn-off and
    calibration. It shows the leading zeros, the USRP burst and the gate times.
    It starts `pi_gate.py` first and the USRP second. Stop does the USRP first
    and the Pi second. If `pi_gate.py` dies while transmitting, a watchdog
    stops the USRP within 0.2 s. Pi counters show next to the transmit info.
  - Packed-path cap raised from 5000 to 12000 USB transfers/s, because 0.3 µs
    at 10 % needs ~10 k/s. The page warns above 5000/s, which has not been
    soak-tested.

## Gate rule (pi_gate.py)

Times from the GPIO_0 rising edge:

```
RF starts      = zeros + cal                 (cal = 1.48 us, one scope reading)
gate rises     = RF start - lead - PA turn-on
gate falls     = RF end + tail - PA turn-off  (turn-off unknown -> 0 = safe)
zeros (GUI)    = lead + PA turn-on - cal + 0.08 us, rounded up to 40 ns
```

## Measured (scope, `--amp 0`, no RF, no PA)

| Case | USRP pin high | Gate starts after USRP pin |
|---|---|---|
| 0.3 µs, 333 kHz, no zeros | 1.65 µs (exp. 1.62) | gate 0.56 µs every 2.98 µs (exp. 0.60 / 3.00) |
| 50 µs, 2 kHz, no zeros, lead 2 % | 51 µs | 0.53–0.56 µs (exp. 0.48); ends 14 µs after pin (exp. 15.2) |
| 50 µs, 2 kHz, zeros 15.6, lead 30 %, turn-on 2 | 66 µs (exp. 66.9) | 100 ns (exp. 80) |
| 0.3 µs, 333 kHz, zeros 0.76, turn-on 2 | 2.38 µs (exp. 2.40) | 100 ns (exp. 90) |

PIO clock 199.96–199.99 MHz. Bench test (fake trigger) inside the Pi: rise
1330 ns and width 600 ns, 20/20 captures identical. Gap counter: a 50 ms
trigger pause counted 1.

## Gate vs RF, 23 Nov 2026 (power detector, second B206mini)

USRP TX straight into the power detector, 2000 MHz up-chirp, gain 80; scope
CH1 = Pi gate (pin 13), CH2 = detector. Lead and tail 30 %, PA turn-on 2 us.

- With cal 1.48 the RF came **0.67 us late** at both edges (5 us pulse: gate
  rise -> RF 4.15-4.2 us instead of 3.5; RF end -> gate fall 0.83-0.87 instead
  of 1.5). **Calibration is now 2.15 us** (pi_gate.CAL_US and the GUI default).
  It includes the detector's delay and is for this USRP unit.
- With cal 2.15, read from scope photos (about +-0.1 us):

| Pulse (sent) | PRF | Gate rise -> RF start (target) | RF end -> gate fall (target) | Gate width |
|---|---|---|---|---|
| 5 us | 20 kHz | 3.53-3.56 (3.5) | 1.49-1.6 (1.5) | 10.0 |
| 1 us | 100 kHz | 2.25-2.32 (2.3) | 0.27-0.4 (0.3) | 3.64 (3.6) |
| 0.48 us | 208.3 kHz | about 2.1 (2.14) | about 0.18 (0.14) | 2.74 (2.77) |

- Counts (Pi vs pulses the USRP really sent = bursts - skipped slots):
  5 us, 11 min: 13,161,530 sent, 13,161,535 gates, 13,161,554 triggers.
  1 us, 2.4 min: 13,375,230 sent, 13,375,231 triggers and gates.
  No sent pulse without a gate in the totals. The extra triggers (up to ~970
  in one 5-min run, often while probes were being moved) are spikes on the
  pin 11 wire: they make a gate with no RF. A spike just before a real pulse
  could hide that pulse (the gate program is busy), so a 100 ns trigger filter
  in the PIO and a short wire with ground beside it are still to do.
- At 208 kHz the host skipped ~3.6 % of slots (USB/host limit); skipped
  slots have no RF and no gate. Try `--frame-bytes 16000`.
- The trigger-gate figure in the once-a-second lines drifts by tens at high
  PRF because the counters are read one after the other; use the final line.

## Trigger spike filter (23 Nov 2026)

The PIO gate program now accepts a trigger only if pin 11 stays high for about
105 ns (21 cycles, sampled every 10 ns); otherwise it goes back to waiting for
the next rise. The delay is compensated (DELAY_OVERHEAD 8 -> 29 cycles), so the
gate edges are where they were. Bench test, fake trigger inside the Pi:

- timing: rise 2000 ns (asked 2000), width 600 ns, 20/20 captures;
- 50 ns and 90 ns spikes at 333 kHz: 0 gates; 150 ns pulses: all gated.

The trigger counter (SM1) still counts every raw edge, so in `run` mode
"trigger-gate" now shows the spikes that were ignored. The earliest possible
gate is 0.145 us after the trigger, so the GUI adds 0.16 us when it works out
the leading zeros. Not yet re-checked on the scope with the USRP.

## Fastest case, tight gate (23 Nov 2026, with the filter)

0.32 us pulse at 312.5 kHz (10 %), lead/tail 30 %, PA turn-on 2 us and
**turn-off 2 us** (the user's rule; not in the datasheet), zeros 0.12 us,
`--frame-bytes 16000`. Scope at 500 ns/div: gate 0.50 us every 3.19 us (asked
0.51 / 3.2); gate rise -> RF start 2.07 us (2.10); gate fall -> RF start
1.57 us (1.59); RF end -> next gate 0.82 us (0.78). The whole gate ends before
its RF pulse, as the 2 us rule requires. Pi: triggers = gates. USRP still
skips ~3 % of slots at this rate even with 16000-byte transfers (no RF, no gate
for those).

5 us with the filter, 5.4 min: 6,293,180 sent, 0 skipped, 6,293,181 triggers
and gates; scope lead about 3.6 us, tail about 1.5 us.

## USRP skipping pulses at high PRF: fixed (23 Nov 2026)

Cause: gate_stream.py's status reader did one USB read per status message (one
per burst, hundreds of thousands per second). It ran ~33 % CPU and fought the
send loop for the Python GIL and libusb's event lock, so the send loop stalled
and skipped slots (94,000 in the first minute at 312.5 kHz). Fixes:

- `--status-max` (default 2000 msgs/s): the reader reads at most that many;
  the FPGA drops the rest, as it always did above ~20 kHz. Reader CPU 33 % ->
  6 %, send loop 44 % -> 35 %. The health counters stay a sample; missing pulses
  are counted by pi_gate.py.
- USB queue sized to ~50 ms of bursts (48..256 transfers) instead of a fixed
  48 (~13 ms at 312 kHz).
- GUI passes `--frame-bytes 16000` on the packed path.

Result, 0.32 us at 312.5 kHz, 5 min, Pi gate running: 93,674,630 bursts,
**0 skipped**, min queue 37 ms; Pi 93,674,632 triggers, 93,674,631 gates.
Before (14 min): 145,621 skipped, late 28 (sampled).

## First working run with the PA: stable_v2 (23 Nov 2026)

Pi gate on pin 13 wired to the AMP50010 gate. Settings (presets/stable_v2.json,
git tag stable_v2): 2000 MHz up-chirp 20 MHz, 2 us at 1 % (5 kHz), gain 70,
amp 0.7, lead 30 %, tail 30 %, **PA turn-on 0, PA turn-off 0**, cal 2.15,
shift 0. Gate 3.2 us: opens 0.6 us before the RF, closes 0.6 us after.
User confirmed the PA output on the scope and the spectrum analyser (about
20 MHz wide). The datasheet's 2 us turn-on did not show up in practice; the
real turn-on/turn-off times were not measured. Pi: triggers = gates, 0
skipped slots.

Added the same day: Gate shift knob (move the whole gate +- 5 us), Pi gate
PRF floor 20 Hz, USB queue sized by time at low PRF.

## Not done yet

- Read the gate widths for the zeros cases (expected 82 µs and 2.6 µs).
- 5-minute run at 312–333 kHz: gates = triggers, gaps 0.
- Jitter (scope persistence); expected about ±5 ns.
- Boot safety: pin 13 must stay low through a Pi reboot and the USRP
  firmware load.
- 3.3 V gate vs the PA's TTL input (5 V buffer unless Exodus says 3.3 V is
  fine), and a pull-down on the gate line.
- PA turn-off delay from Exodus: decides between the safe gate (2.6 µs) and
  the tight one (0.6 µs) at 0.3 µs.
- The reported Pi gate rate reads ~2 % low (e.g. 325–328 vs 333 kHz). It
  looks like the rate sum, not missing gates (gaps 0), but this has not been
  checked.

## Gotchas found

- **Never do a blocking PIO FIFO put/get that cannot complete.** It locks the
  RP1 firmware: every PIO call times out until reboot. `pi_gate.py` checks the
  FIFO level first and uses a timeout.
- Pins must be on the PIO function (`pinctrl` shows `a7`), the input as well.
- `pinctrl lev` does not show a pin's input while the PIO owns it (it read 0
  while the trigger toggled). Use the scope or the Pi counters.
- The USRP shows as "WestBridge" at 480M until UHD loads the firmware, then
  re-attaches at USB 3 (5000M).

## Quick start

```bash
python3 tech_gui.py          # http://localhost:8800
```

Set the pulse width and duty, then tick "PA gate from the Pi" and set the lead
and tail %. Wiring: USRP J6 pin 2 → Pi pin 11, J6 pin 6 → Pi pin 14; the gate
is on Pi pin 13 (scope only until the gate vs RF timing is confirmed).
