# PA gate from a Raspberry Pi 5 for a USRP B206mini pulse transmitter — full handoff

**Archive date:** 23 Nov 2026. **Repository:** `chirp_project`, branch `pa-gating`,
tag **`stable_v2`** (commit `af7b8e4`) + this `handoff/` folder.
**Audience:** Claude (or an engineer) who has to understand, run, extend or merge this
system into a larger one. Read this whole file before changing anything. Section 3
(safety) is not negotiable.

---

## 0. How to use this archive (instructions for Claude)

1. **Read order:** this file → `CLAUDE.md` (repo root, older but has the verified UHD
   GPIO facts) → `README_SESSION_2026-11-21.md` (session log, newest) →
   `README_SESSION_2026-11-12.md` (earlier session) → the code.
   Where documents disagree, **this file and `README_SESSION_2026-11-21.md` win**
   (they are newer). `CLAUDE.md` still says "no USRP attached" and "1 kΩ resistor";
   both are out of date (see §4).
2. **Source of truth for numbers:** measured values are marked *measured* with the
   instrument and date. Datasheet values are marked *datasheet*. Anything else is a
   design value or an estimate and says so.
3. **Do not trust a software-only result for timing.** Every timing claim in this
   project was confirmed on an oscilloscope by the user. The Pi's own counters are
   good for "did every pulse get a gate"; only the scope shows *where* the gate is
   relative to the RF.
4. **When merging into a larger system:** keep the three programs (`pi_gate.py`,
   `gate_stream.py`, `tech_gui.py`) and their start/stop order (§7.4) intact; keep the
   client hard limits (§6) enforced in the transmitters, not only in the GUI; re-measure
   the calibration (§5.3) on any new USRP, cable or detector.
5. **Photos** are in `handoff/photos/`, each described in §10 with the settings that
   were running and what was read off the screen.
6. Nothing in this archive has been pushed to GitHub: the Pi's SSH key is rejected.
   The git history and tags are inside the repo.

---

## 1. What the system does

A Raspberry Pi 5 drives a **USRP B206mini** to transmit **pulsed LFM chirps** (radar-like
pulses) and generates the **gate (enable) signal for an external RF power amplifier**
(Exodus **AMP50010**). The PA must be switched on shortly *before* each RF pulse and off
shortly *after* it, for every pulse, at pulse rates from 20 Hz to 312.5 kHz.

The gate is made by the **Pi 5's PIO block** (RP1 chip, programmable I/O state machines
clocked at ~200 MHz → 5 ns steps). The USRP's front-panel pin **GPIO_0** (driven by the
FPGA's ATR "transmitting" state) is wired to a Pi input and used **only as a trigger**:
every USRP burst raises GPIO_0, the Pi waits a programmed delay and drives its gate pin
for a programmed width.

To let the gate open *before* the RF, every USRP burst starts with a stretch of
**leading zeros** (silence): GPIO_0 rises at the start of the burst, the RF comes out
later, and the Pi has time to open the gate ahead of it ("Option A", §8).

A web GUI (`tech_gui.py` + `tech_gui.html`, port 8800) lets a technician set carrier,
chirp profile, **pulse width** and **duty cycle** (the PRF is calculated), gain, and all
gate timing parameters, and starts/stops everything.

---

## 2. Hardware and wiring

### 2.1 Equipment

| Item | Details |
|---|---|
| Host | Raspberry Pi 5, Linux 6.18.34+rpt-rpi-2712, Debian 13. 4 cores. User `roie`, in group `gpio` (no sudo needed for `/dev/pio0`). No passwordless sudo → no real-time priority. |
| SDR | Ettus **USRP B206mini**. First unit serial 365C065 (used until 20 Nov). **Second unit used from 23 Nov** (serial not recorded); the 2.15 µs calibration belongs to the second unit. UHD **4.10.0** built from source (`~/src/uhd`), images in `/usr/local/share/uhd/images/`. Runs the B205mini FPGA image. Master clock 50 MHz, TX sample rate **25 MS/s**. |
| PA | Exodus **AMP50010**. Gate input TTL. See §2.4. |
| RF power detectors | Diode detectors, negative-going output (scope CH2 set to *Invert*). Slow recovery into 1 MΩ (§11.9). |
| Scope | Agilent/Keysight **DSO-X 2012A**, 100 MHz, 2 GS/s, **1 MΩ inputs only**. CH1 = gate, CH2 = detector. |
| Spectrum analyser | HP (photo 18); HackRF is also supported by the GUI's spectrum panel but was not used for these results. |
| Attenuators | Fixed attenuator between USRP and PA input (value not recorded; with it, **gain 55 → −12 dBm** measured). High-power attenuator/load on the PA output before any detector or analyser. |

### 2.2 Pinout used (final)

```
USRP J6 (GPIO header, 12 pins)          Raspberry Pi 5 40-pin header
  pin 2  GPIO_0  ───── direct wire ────► pin 11  GPIO17  (trigger input, PIO)
  pin 6  GND     ───────────────────────  pin 14  GND
                                          pin 13  GPIO27  (gate output, PIO) ──► PA gate input + scope CH1
                                          pin 15  GPIO22  (fake trigger output, bench test only; leave unconnected)
J6: 1=3.3V 2=GPIO_0 3=GPIO_1 4=GPIO_2 5=GPIO_3 6=GND 7=3.3V 8..11=GPIO_4..7 12=GND
```

* **J6 is the GPIO header. J5 is JTAG.** (UHD 4.10 docs, `usrp_b200.dox`.)
* J6 pins 1 and 7 are 3.3 V supply: never connect them to the Pi.
* Trigger wire: a direct wire was used (no 1 kΩ available). A 1 kΩ series resistor is
  recommended (current limit if a direction is ever wrong). Keep it short with a ground
  wire beside it: noise spikes on it were seen (§11.6).
* Scope probes: ground to Pi pin 14 (or 9). **Never 50 Ω on a GPIO pin.**

### 2.3 RF chain (final, stable_v2)

```
USRP TX/RX SMA ─► fixed attenuator ─► PA input
                                       PA gate ◄── Pi pin 13
PA output ─► high-power attenuator / load ─► power detector ─► scope CH2 (Invert)
                                         └─► spectrum analyser (photo 18 shows the
                                             analyser centred at 10.000 GHz; any frequency
                                             conversion between the 2 GHz USRP and the
                                             PA chain is outside this software and not
                                             documented here — ask the client)
```

During calibration (§5.3) the detector was on the **USRP output** directly (no PA).

### 2.4 AMP50010 facts (datasheet / manual, as given by the user)

| Parameter | Value |
|---|---|
| Gate input | TTL, **5.5 V max**. Enable = TTL high; Disable = open or low. 3.3 V as a valid high: not specified (worked in practice). |
| Turn-on delay Td | **2.0 µs typ** ("RF pulse must be delayed approximately 2.0 µs after the gate pulse"). **In practice (23 Nov) the PA worked with the gate only 0.6 µs before the RF; the 2 µs was not observed. Real value not measured.** |
| Turn-off delay | Not specified. |
| Rise/fall | 60 ns typ (measured 27.3/17.2 ns by the manufacturer). |
| Pulse | 0.3–100 µs, duty ≤ 10 %, PRF ≤ 500 kHz. **No CW.** |
| Drive | Start at **−25 dBm**, **never above 0 dBm**. Input protection +5 dBm for < 10 s. |
| Hot switching | Not specified. |
| Shutdown pin P5 | Polarity inconsistent between manual and pin table — check the wiring. |

---

## 3. Safety rules (keep these in any merged system)

1. **PA drive:** start at −25 dBm, never above 0 dBm, never CW. With the attenuator used,
   gain 55 gave −12 dBm, so gain ≈ 42 → −25 dBm and gain 70 → ≈ +3 dBm (estimate,
   1 dB/step). **stable_v2 runs at gain 70: the user verified the PA input level with
   the attenuation in place; re-check it whenever the attenuation changes.**
2. **Never connect the PA output directly to a detector or analyser**: use a
   high-power attenuator/load rated for the PA's full output.
3. **3.3 V logic only on the Pi header.** Nothing 5 V, never the USRP J6 3.3 V pins.
   Before connecting the PA gate, measure the gate pin with the Pi gate stopped: it must
   be ~0 V (if the PA pulls it up to 5 V it would back-feed the Pi).
4. **USRP GPIO_0 idles HIGH at power-up** (FPGA pull-ups, inputs until UHD configures
   them). The Pi gate program waits for the trigger to go **low first**, so a stuck-high
   pin never makes a gate; a PA wired straight to GPIO_0 would be enabled during power-up.
5. **Only one program may use the USRP.** Check nothing is transmitting before starting
   another. Never kill the transmitter while UHD is loading firmware/FPGA ("Loading
   firmware/FPGA" lines; wait for `[usrp]`): it can leave the USRP needing a replug.
6. **Start/stop order:** Pi gate first, then USRP; stop USRP first, then Pi gate (no RF
   without its gate). The GUI does this and has a watchdog (§7.4).
7. **Never put 50 Ω on a GPIO pin** (3.3 V into 50 Ω = 66 mA). 50 Ω terminators only on
   the detector line.
8. **Client hard limits:** pulse ≤ 50 µs, duty ≤ 10 % — enforced in GUI, server *and*
   both transmitters (§6). Do not remove the transmitter-side checks.
9. A blocking PIO FIFO read/write that cannot complete **locks the RP1 firmware** until
   reboot (§11.1). `pi_gate.py` never blocks; keep it that way.
10. The gate pin and the GUI's "Stop" were bench-tested; **pin 13 staying low through a Pi
    reboot / USRP firmware load and the watchdog stopping the USRP when `pi_gate.py`
    dies were NOT tested on hardware** (§13).

---

## 4. What changed versus older documents

* `CLAUDE.md` says no USRP attached, 1 kΩ in the trigger wire, gate from USRP GPIO_0 only.
  Now: USRP attached (second unit), direct wire, gate from the Pi.
* RF calibration (USRP pin → RF): was **1.48 µs** (one reading, first unit, 12 Nov) →
  **2.15 µs** (second unit + detector, 23 Nov). Constants `RF_EXIT_DELAY = 1.48e-6` in
  `gate_stream.py`/`chirp_tx.py` still say 1.48 (used only by the *old* USRP-gate path and
  a printout); the Pi gate uses `pi_gate.CAL_US = 2.15` and the GUI default 2.15.
* GUI inputs changed: the user now sets **pulse width + duty**, not PRF (§6).

---

## 5. Timing model

### 5.1 USRP burst structure (one burst per RF pulse)

```
GPIO_0 (trigger) ___/‾‾‾‾‾‾‾‾‾‾‾‾‾‾‾‾‾‾‾‾‾‾‾‾‾‾‾‾‾‾‾‾‾‾‾‾‾‾‾\______
burst samples       [ zeros  ][  chirp pulse  ][ flush zeros 1.32 µs ]
RF at the output    ______________________/‾‾‾‾‾‾‾‾‾‾‾‾‾‾‾\__________   starts CAL after GPIO_0 rises
                                                                         (when zeros = 0)
```

* **FPGA pipe 1.32 µs** (*measured* 12 Nov with the USRP's own receiver): a sample needs
  the burst to continue another 33 samples before it leaves the FPGA's transmit filters.
  So every burst = zeros + pulse + **1.32 µs** of flush zeros, otherwise the RF is cut.
* **Calibration CAL = 2.15 µs** (*measured* 23 Nov, second unit, gate vs detector at
  2000 MHz): time from GPIO_0 rising to the RF appearing at the detector when zeros = 0.
  Includes the detector's own delay. With zeros Z, RF starts at Z + CAL.
* GPIO_0 high time = zeros + pulse + 1.32 µs. GPIO_0 falls ≈ CAL − 1.32 = 0.83 µs before
  the RF ends.
* Samples are 40 ns (25 MS/s): pulse widths are rounded to whole samples
  (**0.3 µs → 0.32 µs**, 0.5 → 0.48), zeros to multiples of 0.04 µs.

### 5.2 Gate rule (pi_gate.py `plan()`, server `validate_pi_gate()`, page `refreshPi()`)

All times from the GPIO_0 rising edge. `pulse` is the pulse actually sent.

```
lead      = pulse × lead%      tail = pulse × tail%
RF start  = zeros + CAL        RF end = RF start + pulse
gate rise = RF start − lead − PA_turn_on  + shift
gate fall = RF end   + tail − PA_turn_off + shift
zeros (auto, GUI) = ceil_to_40ns( lead + PA_turn_on − CAL − shift + 0.16 µs ), min 0
```

* The 0.16 µs margin exists because the gate cannot rise earlier than **0.145 µs** after
  the trigger (input synchroniser + 100 ns spike filter + set-up; `DELAY_OVERHEAD` = 29
  PIO cycles).
* **PA turn-on**: the gate opens this much earlier to cover the PA's start-up time.
  **PA turn-off**: the gate closes this much earlier to cover the PA's shut-down time.
  Too small a turn-off only keeps the PA on longer (safe); too large switches the PA off
  during the RF (unsafe), hence default 0.
* **Gate shift**: moves the whole gate later (+) or earlier (−), width unchanged. A trim
  knob for lining up on the scope.
* PA on-time actually achieved (if the PA's delays equal the settings):
  from (lead − shift) before the RF to (tail + shift) after it.

### 5.3 How to (re)calibrate CAL

Detector on the **USRP output** (no PA), gain high enough for the detector (80 here).
Set lead 0, tail 0, PA turn-on 0, turn-off 0, shift 0. The gate should then rise exactly
at the RF start and fall at the RF end. If the RF starts X µs **after** the gate rise,
CAL += X; if **before**, CAL −= X. Read the RF start where the detector trace *starts* to
move. (On 23 Nov, with lead 30 % and turn-on 2, the RF came 0.67 µs later than CAL 1.48
predicted on both edges → CAL = 2.15. Later photos suggest the RF may be ~0.05–0.15 µs
early against 2.15, i.e. CAL ≈ 2.0–2.1; within photo reading error.)

### 5.4 Worked numbers (lead 30 %, tail 30 %, CAL 2.15)

PA turn-on 2, turn-off 0 ("safe" gate, stable_v1):

| Pulse sent | PRF @10 % | Zeros | Gate rise→RF | RF end→gate fall | Gate width |
|---|---|---|---|---|---|
| 0.32 µs | 312.5 kHz | 0.12 µs | 2.10 µs | 0.10 µs | 2.51 µs |
| 0.48 µs | 208.3 kHz | 0.16 µs | 2.14 µs | 0.14 µs | 2.77 µs |
| 1 µs | 100 kHz | 0.32 µs | 2.3 µs | 0.3 µs | 3.6 µs |
| 5 µs | 20 kHz | 1.52 µs | 3.5 µs | 1.5 µs | 10.0 µs |
| 50 µs | 2 kHz | 15.04 µs | 17 µs | 15 µs | 82 µs |

PA turn-on 2, turn-off 2 ("tight" gate, user's rule "all gating on/off 2 µs earlier"):
gate = lead + pulse + tail, shifted 2 µs early (0.32 µs → 0.51 µs gate that ends before
its RF starts). PA turn-on 0, turn-off 0 (stable_v2): gate = lead + pulse + tail around
the RF (2 µs → 3.2 µs gate, 0.6 µs each side).

---

## 6. Client requirements (from the client's notes, 21 Nov) and where they are enforced

1. **Set pulse width (0.3–50 µs) and duty (0.1–10 %) directly; PRF is computed in the
   background.** GUI: pulse and duty inputs; PRF shown as "calculated". Server
   (`validate()`): pulse rounded to whole samples, then the **shortest whole-sample period
   that keeps the duty ≤ the request**: `n_pri = ceil(n_pulse × 100 / duty)`,
   `PRF = 25e6 / n_pri`. So 0.3 µs @10 % → 0.32 µs @ 312.5 kHz, duty sent exactly 10 %.
2. **Never more than 10 % duty** and 3. **never more than 50 µs** — clamped in the page,
   refused by the server, and refused again inside `chirp_tx.py` and `gate_stream.py`
   on the *whole-sample* values (`HARD_PULSE_MAX`, `HARD_DUTY_MAX`; `--extended` does not
   lift them).
4. **LFM profile: rising / falling / constant frequency.** GUI select; server
   `chirp_dir`; transmitters `--chirp-dir up|down` (down = sweep sign flipped);
   constant = `--chirp-bw 0` (unmodulated pulse at the carrier).

---

## 7. Software

### 7.1 Files

| File | Runs | Role |
|---|---|---|
| `pi_gate.py` | Pi (system python3, stdlib only) | **PA gate generator** on the RP1 PIO via kernel ioctls (`/dev/pio0`, `/usr/include/misc/rp1_pio_if.h`). Modes: `run` (real USRP trigger), `test` (fake trigger, bench), `clock`. Prints a once-a-second line with trigger / gate / gap counters and a final `RESULT` line. |
| `gate_stream.py` | Pi (UHD python) | **Fast transmitter**: configures the radio with UHD in a child process, then writes pre-built timed bursts straight to the USB endpoint with libusb (many bursts per USB transfer). One burst = one gate/trigger. Used for all Pi-gate runs and for the USRP-gate path above 9 kHz. |
| `chirp_tx.py` | Pi | Older UHD streaming transmitter: continuous (no gate) or USRP-gate modes (per-pulse ≤ 9 kHz, group, batch). Used by the GUI when no Pi gate and PRF ≤ 9 kHz. |
| `tech_gui.py` | Pi | HTTP server (port 8800, all interfaces). Validates parameters, starts/stops `pi_gate.py` + `gate_stream.py`/`chirp_tx.py`, watchdog, status/counters, HackRF spectrum panel. |
| `tech_gui.html` | browser | The page. |
| `launch_tech_gui.sh` | Pi desktop | Opens the server in a terminal and the browser. |
| `presets/*.json` | — | Saved settings: `daniel_1`, `daniel_2`, `stable_v1`, `stable_v2` (§9). The page does not load them automatically; type the values in. |
| `PA_gate_options.pdf` | — | Design comparison: Option A (own pulse + leading zeros, implemented) vs Option B (colleague's: gate n timed from pulse n−1). |
| `PA_gate_bench_results.pdf` | — | Bench results 20–21 Nov (before the detector). |
| `gate_monitor.py`, `gate_sim.py`, `hackrf_verify.py`, others | — | Older tools (libgpiod gate monitor ±5 µs, HackRF checks). Not needed for the Pi gate. |

### 7.2 `pi_gate.py` internals

* PIO clock **199.96–199.99 MHz** (*measured*, `pi_gate.py clock`) → 5.000 ns per cycle.
* State machines: **SM0 gate** (12-instruction program below), **SM1** trigger edge
  counter (run) or fake trigger (test), **SM2** gate edge counter, **SM3** gap detector
  (a trigger missing for > 1.5 periods counts 1 gap).
* Gate program (jumps relative to load address; the driver relocates them):
  ```
  0 mov x, isr        ; x = delay count
  1 wait 0 pin 0      ; trigger low first (stuck-high never fires)
  2 wait 1 pin 0      ; rising edge
  3 set y, 9          ; spike filter: pin must stay high 21 cycles (~105 ns)
  4 jmp pin 6         ;   still high → keep counting
  5 jmp 2             ;   went low → spike, wait for next rise
  6 jmp y-- 4
  7 jmp x-- 7         ; delay
  8 set pins, 1       ; gate high
  9 mov x, osr        ; width
 10 jmp x-- 10
 11 set pins, 0       ; gate low, wrap
  ```
  `delay = cycles(rise) − 29`, `width = cycles(fall − rise) − 3`; edges land exactly
  (bench: rise 2000/2000 ns, width 600/600 ns, 20/20 captures).
* Pins must be on the PIO function (`pinctrl get 17,27` shows `a7` while running); on
  exit both are released as inputs with pull-down (`no pd | lo`).
* SIGINT/SIGTERM → clean shutdown. FIFO access is non-blocking with timeouts (§11.1).
* CLI:
  ```
  python3 pi_gate.py clock [--seconds 3]
  python3 pi_gate.py run  --pulse-us P --prf F --lead-pct 30 --tail-pct 30 --cal-us 2.15 \
         --zeros-us Z --pa-on-us 2 --pa-off-us 0 --shift-us 0 [--duration S]
  python3 pi_gate.py test [same] [--internal] [--check] [--trig-high-us T] [--gap-test]
  ```
  `test --internal` needs no jumper (gate reads the fake trigger pin directly).
  `--zeros-us` must equal the USRP's leading zeros; if the gate would have to rise before
  the trigger it refuses and prints the zeros needed.

### 7.3 `gate_stream.py` internals

* UHD child process sets rate/frequency/gain, ATR on GPIO_0, clock offset; then this
  process talks libusb directly (TX endpoint 0x02, status 0x88, control 0x04).
* Each burst packet: header (length, EOB, has-time), stream id, 64-bit timestamp, samples
  (`burst_payload()`: zeros, chirp, flush zeros). `per_xfer` packets per USB transfer
  (frame `--frame-bytes`, GUI uses **16000**; capped at **20 ms of pulses per transfer**).
* **Queue** of in-flight USB transfers sized to **~50 ms of pulses** (4–256 transfers).
* Status reader limited to **`--status-max` 2000 messages/s** (§11.8).
* TX front end held on between bursts (`SR_ATR_IDLE`), restored at exit.
* Prints once a second `[tx] N bursts | underflows | late/dropped | short | other | acks
  sampled | queue ms`, `resync: ... skipped N PRI slots` when it had to catch up, and a
  final `RESULT` line. Health counters are a **sample** (most status messages are
  dropped by the FPGA); missing pulses are counted reliably by `pi_gate.py` (gaps) and by
  "skipped slots".
* Options: `--freq --rate --chirp-bw --chirp-dir --prf --pulse-len --zeros-us
  --gate-width --gate-tail --allow-short-gate --frame-bytes --status-max --gain --amp
  --duration --fe-gated`.

### 7.4 GUI (`tech_gui.py`)

* Start: `cd ~/chirp_project && python3 tech_gui.py` → http://localhost:8800 (or
  `http://<pi-ip>:8800`). `TECH_GUI_NO_OPEN=1` skips opening a browser.
* API: `GET /api/status`, `POST /api/flash` (params JSON), `POST /api/stop`,
  `POST /api/probe`, `GET /api/spectrum` (HackRF).
* **Pi-gate mode** (checkbox "Gate from the Pi"): fields Lead %, Tail %, PA turn-on,
  PA turn-off, Calibration, **Gate shift** (box + slider −2..+2, box −5..+5 µs, 5 ns).
  Derived lines show leading zeros, USRP burst, period, gate rise/fall, RF position and
  "PA on from … before to … after the RF"; warnings for untested PRF (< 20 kHz), high
  gate duty, > 5000 USB transfers/s, or a shift that leaves RF outside the PA on-time.
* Flash: `stop_tx()` → start `pi_gate.py` and wait for "running" → start
  `gate_stream.py --zeros-us Z --frame-bytes 16000`. Stop/exit: USRP first, then Pi gate.
  **Watchdog** thread (0.2 s): if `pi_gate.py` dies while transmitting → stop the USRP;
  if the USRP stops → stop the Pi gate. (Not tested on hardware.)
* Logs: `/tmp/tech_gui_tx.log` (transmitter), `/tmp/tech_gui_pigate.log` (Pi gate).
* Ticking a gate box sets TX gain to 0 (safety default); type the gain back on purpose.
* The server loads its code at start: **restart it after editing `tech_gui.py`**
  (restarting stops any transmission). The page (`.html`) is re-read on every reload.
* Other modes still present: USRP gate on GPIO_0 via ATR (per-pulse, group, batch) —
  this is what `daniel_1` uses; it cannot open the gate more than ~CAL before the RF.

### 7.5 Limits (enforced)

| Limit | Value | Reason |
|---|---|---|
| Pulse | 0.3–50 µs (40 ns steps) | client |
| Duty | 0.1–10 % | client |
| PRF (derived) | 20 Hz – 312.5 kHz | from the two above |
| Pi gate PRF | ≥ 20 Hz | user's choice; scope-tested 5 kHz–312.5 kHz |
| Earliest gate | 0.145 µs after trigger | filter + overhead |
| Burst (zeros + pulse + 1.32) | ≤ 81.6 µs | one USB packet (8176 B) |
| GPIO_0 low between bursts | ≥ 0.1 µs | Pi must see the next edge |
| Gate must end before next trigger | fall + 0.05 µs < period | |
| USB transfers/s | ≤ 12000 (warn > 5000) | host |
| Gate shift | ±5 µs | GUI |
| Chirp BW | 0–20 MHz at 25 MS/s | |

---

## 8. Design decisions (why it is built this way)

* **The Pi cannot command individual USRP pulses** (USB timestamps are queued
  milliseconds ahead), so the USRP is the master and the Pi follows its GPIO_0.
* **Option A (implemented):** each gate is triggered by its own pulse; leading zeros give
  the time to open the gate early. A dropped USRP burst gives no edge → no gate and no RF
  (consistent). Cost: longer bursts.
* **Option B (colleague's, not built):** time gate n from pulse n−1. Shorter bursts, any
  lead, but a dropped pulse k leaves RF pulse k+1 ungated, needs the period known and
  two state machines. See `PA_gate_options.pdf`.
* **Spike filter** (100 ns) on the trigger: real bursts are ≥ 1.6 µs high; noise and the
  short GPIO blips of late-dropped bursts are ignored.

---

## 9. Presets and tags (restore points)

| Name | Git tag | Mode | Key settings | Status |
|---|---|---|---|---|
| daniel_1 | `daniel_1` (0ad6742) | USRP gate (ATR) | 2000 MHz, 20 MHz up, 5 µs @10 % (20 kHz), gain 85, gate width 5 µs + 30 % tail (8 µs), short gate allowed | Scope-confirmed 12 Nov (first USRP). Re-flashed 23 Nov fine. |
| daniel_2 | — | Pi gate | 1 µs @10 %, lead/tail 30 %, turn-on 2 | Work in progress record |
| stable_v1 | `stable_v1` (e9bebfe) | Pi gate | 2000 MHz, 20 MHz up, 5 µs @10 %, gain 80, lead/tail 30 %, turn-on 2, turn-off 0, CAL 2.15 | Gate vs RF confirmed at 5, 1, 0.5, 0.3 µs (detector on USRP output) |
| **stable_v2** | **`stable_v2` (af7b8e4)** | Pi gate **with the PA** | 2000 MHz, 20 MHz up, **2 µs @1 % (5 kHz)**, **gain 70**, amp 0.7, lead/tail 30 %, **turn-on 0, turn-off 0**, CAL 2.15, shift 0 → gate 3.2 µs, 0.6 µs before/after the RF | **Working with the PA** (user, scope + analyser) |

Command-line equivalent of stable_v2 (start the Pi gate first):
```
python3 pi_gate.py run --pulse-us 2 --prf 5000 --lead-pct 30 --tail-pct 30 --cal-us 2.15 --zeros-us 0 --pa-on-us 0 --pa-off-us 0
python3 gate_stream.py --freq 2000e6 --chirp-bw 20e6 --prf 5000 --pulse-len 2e-6 --gain 70 --amp 0.7 --frame-bytes 16000 --zeros-us 0
```
Restore code: `git checkout stable_v2`.

---

## 10. Measurement log and photos

Scope: CH1 (yellow) = Pi gate pin 13 unless stated; CH2 (green) = RF power detector
(on the **USRP output** for photos 1–17, inverted from photo 14 on). All readings are from
photos of the screen (±0.1 µs at 2 µs/div, ±0.3 µs at 10 µs/div) or the scope's cursors
(ΔX shown on screen). All with lead/tail 30 % unless stated.

### 10.1 Before the photos (20–21 Nov, recorded in `PA_gate_bench_results.pdf`)

* Bench, fake trigger 0.3 µs/333 kHz: gate 0.6 µs, rise 1330 ns, 20/20 identical (inside
  the Pi); scope agreed. Gap counter: 50 ms pause → 1 gap.
* Real USRP, no zeros: 0.3 µs/333 kHz → gate followed every pulse (gate 0.56 µs/2.98 µs);
  50 µs/2 kHz → gate 66 µs, starts 0.53–0.56 µs after GPIO_0.
* With leading zeros: 50 µs/2 kHz (zeros 15.6) → gate 0.1 µs after GPIO_0, GPIO_0 high
  66 µs; 0.3 µs/333 kHz (zeros 0.76) → GPIO_0 high 2.38 µs, gate 0.1 µs after.

### 10.2 Photos (`handoff/photos/`)

| # | File | Settings | What it shows / readings |
|---|---|---|---|
| 1 | `01_5us_20kHz_cal1.48_10usdiv_gate_vs_rf_first.jpg` | 5 µs @20 kHz, gain 80, CAL 1.48, zeros 2.12, turn-on 2; 10 µs/div | First gate-vs-RF with the detector. Gate 9.996 µs (cursors). RF starts ≈4.0–4.2 µs after gate rise (expected 3.5) and ends ≈0.7 µs before gate fall (expected 1.5): RF ~0.6 µs late. |
| 2 | `02_5us_20kHz_cal1.48_2usdiv_rf_0.67us_late.jpg` | same, 2 µs/div | Cursors 4.94 µs = RF width. Gate rise→RF ≈4.16 µs, RF end→gate fall ≈0.83 µs. |
| 3 | `03_5us_20kHz_cal1.48_2usdiv_detector_recovery.jpg` | same | Gate rise→RF ≈4.2 µs, tail ≈0.87 µs. Cursors 4.4 µs = detector **recovery** after the RF (not RF). → RF 0.67 µs later than CAL 1.48 on both edges ⇒ **CAL = 2.15**. |
| 4 | `04_5us_20kHz_cal2.15_2usdiv_lead3.5_tail1.5.jpg` | CAL 2.15, zeros 1.44 | Gate rise→RF ≈3.56 µs (target 3.5), RF end→gate fall ≈1.6 µs (1.5). |
| 5 | `05_5us_20kHz_cal2.15_2usdiv_rf_width_4.96us.jpg` | same | Cursors 4.96 µs RF width. Lead ≈3.53, tail ≈1.49. **Calibration confirmed.** |
| 6 | `06_1us_100kHz_cal2.15_2usdiv_lead2.3_tail0.3.jpg` | 1 µs @100 kHz, zeros 0.24 | Gate 3.64 µs (3.6), lead 2.25–2.32 (2.3), tail 0.27–0.4 (0.3). Cursors 6.42 µs = gate low time. V-shaped detector (short pulse). |
| 7 | `07_0.48us_208kHz_cal2.15_1usdiv_lead2.1_tail0.18.jpg` | 0.48 µs @208.3 kHz, zeros 0.08 | Gate 2.74 µs (cursors; 2.77). Lead ≈2.07–2.11 (2.14), tail ≈0.18 (0.14). |
| 8 | `08_5us_filter_10usdiv_gate9.8us.jpg` | 5 µs, **spike filter**, zeros 1.52 | Cursors 9.8 µs (gate). Lead ≈3.4, tail ≈1.4 at 10 µs/div. |
| 9 | `09_5us_filter_10usdiv_rf_end_to_recovery.jpg` | same | Lead ≈3.7, tail ≈1.4; cursors 5.6 µs = RF end → detector recovered. |
| 10 | `10_5us_filter_2usdiv_lead3.6_tail1.5.jpg` | same, 2 µs/div | Lead ≈3.6 (3.5), tail ≈1.5 (1.5), cursors 10.2 µs gate. **Filter does not move the gate.** |
| 11 | `11_0.32us_312kHz_tight_gate_500nsdiv.jpg` | 0.32 µs @312.5 kHz, turn-on 2, **turn-off 2**, zeros 0.12, gain 80 | Tight gate: 0.50 µs (0.51) every 3.19 µs; gate rise→RF 2.07 µs (2.10); gate ends 1.57 µs before RF starts; RF end→next gate 0.82 µs. Whole gate precedes its RF, by design. |
| 12 | `12_0.32us_312kHz_tight_gate_from_GUI_1usdiv.jpg` | same, started **from the GUI** | Gate ≈0.52 µs, gate→RF ≈2.1 µs. GUI = command line. |
| 13 | `13_0.32us_312kHz_from_GUI_500nsdiv_detector_sawtooth.jpg` | same | Detector sawtooth: fast drop on RF, slow recovery into 1 MΩ never completes in 3.2 µs (§11.9). Not an RF problem. |
| 14 | `14_2us_5kHz_shift0_lead2.6_tail0.6.jpg` | 2 µs @1 % (5 kHz), turn-on 2, turn-off 0, **shift 0**, gain 80, CH2 inverted | Gate ≈5.1 µs (5.2), gate→RF ≈2.56 µs (2.6), tail ≈0.55 µs (0.6). |
| 15 | `15_2us_5kHz_shift+2_lead0.6.jpg` | same, **shift +2** | Gate→RF ≈0.45 µs (0.6), gate falls ≈2.6 µs after RF end (2.6). **Shift knob works.** |
| 16 | `16_2us_5kHz_shift-2_lead4.6.jpg` | same, **shift −2** | Gate→RF ≈4.5 µs (4.6), gate falls ≈1.3 µs before RF end (1.4). |
| 17 | `17_2us_5kHz_pa_on2_off0_before_pa_tuning.jpg` | 2 µs @5 kHz, turn-on 2, turn-off 0, shift 0 | Gate opens 2.6 µs before RF, closes 0.6 µs after. The user then asked for the gate to be only 30 % each side of the RF. |
| 18 | `18_spectrum_PA_output_10GHz_20MHz_stable_v2.jpg` | stable_v2 with the PA | HP analyser: centre 10.000 GHz, span 100 MHz, RBW/VBW 3 MHz, ref 19 dBm, att 30 dB, peak detector. ~20 MHz wide chirp spectrum (fine lines = pulsed signal), top ≈ −5 dBm on the display. |
| 19 | `19_GUI_pi_gate_section_stable_v2.jpg` | stable_v2 | Page: lead 30, tail 30, turn-on 0, turn-off 0, CAL 2.15, shift 0 → zeros 0.00, USRP burst 3.32 µs, period 200 µs, Pi gate 3.200 µs from 1.550 to 4.750 µs after GPIO_0, RF expected 2.150 µs, "PA on 0.600 µs before to 0.600 µs after". |
| 20 | `20_GUI_top_stable_v2_transmitting.jpg` | stable_v2 | Page top: TRANSMITTING, 2000 MHz, up-chirp, 20 MHz, pulse 2 µs, duty 1 %, PRF 5000 Hz, gain 70, amp 0.7, Pi gate ticked, USRP gate unticked. |

### 10.3 Count checks (Pi triggers/gates vs USRP bursts actually sent)

| Run | Duration | USRP sent (bursts − skipped) | Pi triggers | Pi gates | Note |
|---|---|---|---|---|---|
| 5 µs @20 kHz, before filter | 5 min | 5,992,677 | 5,993,648 | 5,992,905 | ~970 extra trigger spikes (probes being moved) |
| 5 µs @20 kHz, before filter | 11 min | 13,161,530 | 13,161,554 | 13,161,535 | |
| 1 µs @100 kHz | 2.4 min | 13,375,230 | 13,375,231 | 13,375,231 | exact |
| 0.48 µs @208 kHz | 4.7 min | (124 more counted, not played at stop) | 56,842,916 | 56,842,916 | 3.6 % slots skipped (before fix) |
| 5 µs @20 kHz, with filter | 5.4 min | 6,293,180 | 6,293,181 | 6,293,181 | 0 skipped |
| 0.32 µs @312.5 kHz, after skip fix | 5 min | 93,674,630 | 93,674,632 | 93,674,631 | **0 skipped**, min queue 37 ms |
| 0.32 µs @312.5 kHz, GUI | 47 min | 887,451,604 | 887,443,324 | 887,442,986 | 72,087 skipped (0.008 %) in ~50 stalls; 338 short blips filtered (late-dropped bursts) |
| stable_v2 2 µs @5 kHz | 165 s | — | 816,976 | 816,977 | 0 skipped |

Skipped slots and dropped bursts carry **no RF and no gate** (consistent by design).

---

## 11. Problems found and how they were solved (gotchas)

1. **RP1 firmware lock-up:** a blocking PIO FIFO get/put that can never complete (e.g.
   TX FIFO removed by "join RX") hangs every later PIO ioctl (ETIMEDOUT) until reboot.
   Fix: never block; check FIFO level, use timeouts.
2. **Pins on RIO, not PIO:** `GPIO_INIT` alone leaves pins on RIO (`pinctrl` `a6`); the
   function must be set to PIO = 7 (`a7`), for the **input too** (with "none" the PIO
   reads nothing).
3. **Jump relocation:** the kernel driver relocates JMP targets; write programs as if at
   address 0 and load with ORIGIN_ANY.
4. **`pinctrl lev` lies for PIO-owned inputs:** it read 0 while the trigger toggled. Use
   the scope or the Pi counters.
5. **USB speed:** the USRP enumerates as "WestBridge" at 480M until UHD loads firmware,
   then re-attaches at USB 3 (5000M). Check `lsusb -t` *while transmitting*.
6. **Trigger spikes:** up to ~970 extra edges in 5 min on the direct wire (likely while
   handling probes) → 100 ns PIO filter. Late-dropped USRP bursts also make short GPIO
   blips; the filter ignores them.
7. **Gate rise 20 ns late** in the first build → fixed overhead constant (8 cycles,
   now 29 with the filter).
8. **USRP skipped pulses at high PRF** (94,000 in the first minute at 312.5 kHz): the
   status-reader thread did one USB read per burst status message (hundreds of
   thousands/s), used ~33 % CPU and fought the send loop for the GIL and libusb's event
   lock. Fix: `--status-max 2000`, ~50 ms USB queue, 16000-byte transfers. Remaining:
   0.008 % over 47 min (OS stalls > 50 ms; no RT priority without sudo).
9. **Detector sawtooth / slow recovery:** the diode detector into a 10:1 probe/1 MΩ
   recovers in ~4–5 µs; at short periods it never recovers. Use coax + **50 Ω
   feed-through** on the detector line only. Read RF start where the trace starts to move.
10. **"100 MHz bandwidth" on the analyser** (23 Nov): a measurement-setup mistake on the
    user's side; the real signal is 20 MHz. The generated samples were verified identical
    to the daniel_1 version.
11. **Detector on the wrong side:** shift ±2 µs did not change the detector pulse because
    the detector was on the USRP output, not the PA output. Gate-vs-PA tests need the
    detector on the PA output.
12. **Old pi_gate left running** blocks a new one (`PermissionError` on SM claim).
    Make sure the previous run ended (`pgrep -af pi_gate`).
13. **GUI server code is loaded at start**; restart it after editing `tech_gui.py`.
14. **pkill pattern trap:** the GUI's stop runs `pkill -f` on `chirp_tx.py|gate_stream.py`
    and `pi_gate.py run`. A shell command line that contains those names *and* triggers
    the GUI stop in the same command can kill itself; keep them separate.

---

## 12. Quick start

```bash
lsusb | grep 2500                         # USRP present (2500:0023)
pgrep -af "gate_stream|chirp_tx|pi_gate"  # nothing else transmitting
cd ~/chirp_project && python3 tech_gui.py # open http://localhost:8800
```
On the page: carrier, LFM profile, bandwidth, **pulse width**, **duty**; tick **Gate from
the Pi**; set lead/tail/turn-on/turn-off/calibration/shift; set the **gain on purpose**
(ticking resets it to 0); **Flash & Transmit**; **Update & Re-flash** after changes;
**Stop** to end. Check on the scope: gate (pin 13) vs detector.

Bench test without the USRP: `python3 pi_gate.py test --internal --check --duration 2`.

---

## 13. Open items

1. Real PA turn-on/turn-off times not measured (datasheet 2 µs not seen; stable_v2 uses
   0/0 with 0.6 µs lead/tail). Measure with the detector on the PA output: lead 0, tail 0,
   turn-on 0, 5 µs pulse → gate rise to PA-output start = real turn-on.
2. Pin 13 must stay low through a Pi reboot and USRP firmware load — not scoped yet.
3. Watchdog (USRP stops if `pi_gate.py` dies) — not tested on hardware.
4. Pi gate below 5 kHz not scope-tested (20 Hz floor allowed).
5. 3.3 V gate accepted by this PA in practice; a 5 V buffer (e.g. 74AHCT1G125) and an
   external pull-down on the gate line are still recommended for robustness.
6. Ask Exodus: turn-off delay, max gate duty, hot switching, P5 polarity.
7. 1 µs and 0.5 µs not re-scoped after the spike filter (bench says unchanged).
8. Calibration fine trim (~2.0–2.1 µs possible) with the zero-offset check (§5.3).
9. Second USRP serial number not recorded.
10. Push to GitHub: `git push origin pa-gating daniel_1 stable_v1 stable_v2` from a machine
    whose SSH key is authorised (the Pi's is not).
11. Old `RF_EXIT_DELAY = 1.48 µs` constants remain in the USRP-gate path and printouts.

---

## 14. Git

Branch `pa-gating` (do not merge to `main` without the owner). Commits since `daniel_1`:

```
af7b8e4 Preset stable_v2: first working run with the PA gated by the Pi
6612b7f Gate shift knob: move the whole Pi gate later/earlier against the RF
13d3327 Pi gate lowest PRF 20 Hz
c8f3148 Pi gate down to 1 Hz PRF; size the USB queue by time at low PRF
e9bebfe Preset stable_v1: Pi gate with filter, cal 2.15 us, scope-confirmed 0.3-5 us
ed1c67c GUI: in Pi gate mode label the GPIO_0 line as the USRP trigger burst
30f065b gate_stream: stop skipping pulses at high PRF
8db6303 Session notes: 0.3 us tight gate and 5 us with the trigger filter
e3de79f Pi gate: ignore trigger spikes shorter than ~100 ns
15e9770 Session notes: gate vs RF on the detector at 5, 1 and 0.5 us
b7d31a3 Pi gate calibration 2.15 us, measured against the power detector
f7bd416 PA gate from the Pi 5; GUI pulse width + duty, LFM profile, hard limits
```
Tags: `daniel_1`, `stable_v1`, `stable_v2`. Commits were made as
`-c user.name=Claude -c user.email=noreply@anthropic.com`.

## 15. Glossary

* **ATR_TX / GPIO_0:** USRP front-panel pin driven high by the FPGA while a TX burst runs.
* **Burst:** one timed USRP packet = leading zeros + pulse + 1.32 µs flush; one trigger.
* **CAL:** USRP pin rise → RF at the detector with no zeros (2.15 µs).
* **Lead / tail:** PA on-time before / after the RF, as % of the pulse.
* **PA turn-on / turn-off:** how much earlier the gate opens / closes to cover the PA's
  own delays.
* **Shift:** moves the whole gate in time.
* **Zeros:** silence at the start of each burst so the gate can open before the RF.
* **PIO / SM:** RP1 programmable I/O block / state machine on the Pi 5.
* **Skipped slots / resync:** pulses the host could not queue in time; no RF, no gate.
* **Gap:** a missing trigger counted by the Pi.

---

## 16. Photo gallery

Each photo with its settings and readings (same as the table in §10.2). CH1 yellow = Pi gate (pin 13), CH2 green = RF power detector.

### Photo 1: `01_5us_20kHz_cal1.48_10usdiv_gate_vs_rf_first.jpg`

![Photo 1](photos/01_5us_20kHz_cal1.48_10usdiv_gate_vs_rf_first.jpg)

**Settings:** 5 µs @20 kHz, gain 80, CAL 1.48, zeros 2.12, turn-on 2; 10 µs/div

**Readings:** First gate-vs-RF with the detector. Gate 9.996 µs (cursors). RF starts ≈4.0–4.2 µs after gate rise (expected 3.5) and ends ≈0.7 µs before gate fall (expected 1.5): RF ~0.6 µs late.

### Photo 2: `02_5us_20kHz_cal1.48_2usdiv_rf_0.67us_late.jpg`

![Photo 2](photos/02_5us_20kHz_cal1.48_2usdiv_rf_0.67us_late.jpg)

**Settings:** same as photo 1, 2 µs/div

**Readings:** Cursors 4.94 µs = RF width. Gate rise→RF ≈4.16 µs, RF end→gate fall ≈0.83 µs.

### Photo 3: `03_5us_20kHz_cal1.48_2usdiv_detector_recovery.jpg`

![Photo 3](photos/03_5us_20kHz_cal1.48_2usdiv_detector_recovery.jpg)

**Settings:** same as photo 2

**Readings:** Gate rise→RF ≈4.2 µs, tail ≈0.87 µs. Cursors 4.4 µs = detector **recovery** after the RF (not RF). → RF 0.67 µs later than CAL 1.48 on both edges ⇒ **CAL = 2.15**.

### Photo 4: `04_5us_20kHz_cal2.15_2usdiv_lead3.5_tail1.5.jpg`

![Photo 4](photos/04_5us_20kHz_cal2.15_2usdiv_lead3.5_tail1.5.jpg)

**Settings:** CAL 2.15, zeros 1.44

**Readings:** Gate rise→RF ≈3.56 µs (target 3.5), RF end→gate fall ≈1.6 µs (1.5).

### Photo 5: `05_5us_20kHz_cal2.15_2usdiv_rf_width_4.96us.jpg`

![Photo 5](photos/05_5us_20kHz_cal2.15_2usdiv_rf_width_4.96us.jpg)

**Settings:** same as photo 4

**Readings:** Cursors 4.96 µs RF width. Lead ≈3.53, tail ≈1.49. **Calibration confirmed.**

### Photo 6: `06_1us_100kHz_cal2.15_2usdiv_lead2.3_tail0.3.jpg`

![Photo 6](photos/06_1us_100kHz_cal2.15_2usdiv_lead2.3_tail0.3.jpg)

**Settings:** 1 µs @100 kHz, zeros 0.24

**Readings:** Gate 3.64 µs (3.6), lead 2.25–2.32 (2.3), tail 0.27–0.4 (0.3). Cursors 6.42 µs = gate low time. V-shaped detector (short pulse).

### Photo 7: `07_0.48us_208kHz_cal2.15_1usdiv_lead2.1_tail0.18.jpg`

![Photo 7](photos/07_0.48us_208kHz_cal2.15_1usdiv_lead2.1_tail0.18.jpg)

**Settings:** 0.48 µs @208.3 kHz, zeros 0.08

**Readings:** Gate 2.74 µs (cursors; 2.77). Lead ≈2.07–2.11 (2.14), tail ≈0.18 (0.14).

### Photo 8: `08_5us_filter_10usdiv_gate9.8us.jpg`

![Photo 8](photos/08_5us_filter_10usdiv_gate9.8us.jpg)

**Settings:** 5 µs, **spike filter**, zeros 1.52

**Readings:** Cursors 9.8 µs (gate). Lead ≈3.4, tail ≈1.4 at 10 µs/div.

### Photo 9: `09_5us_filter_10usdiv_rf_end_to_recovery.jpg`

![Photo 9](photos/09_5us_filter_10usdiv_rf_end_to_recovery.jpg)

**Settings:** same as photo 8

**Readings:** Lead ≈3.7, tail ≈1.4; cursors 5.6 µs = RF end → detector recovered.

### Photo 10: `10_5us_filter_2usdiv_lead3.6_tail1.5.jpg`

![Photo 10](photos/10_5us_filter_2usdiv_lead3.6_tail1.5.jpg)

**Settings:** same as photo 9, 2 µs/div

**Readings:** Lead ≈3.6 (3.5), tail ≈1.5 (1.5), cursors 10.2 µs gate. **Filter does not move the gate.**

### Photo 11: `11_0.32us_312kHz_tight_gate_500nsdiv.jpg`

![Photo 11](photos/11_0.32us_312kHz_tight_gate_500nsdiv.jpg)

**Settings:** 0.32 µs @312.5 kHz, turn-on 2, **turn-off 2**, zeros 0.12, gain 80

**Readings:** Tight gate: 0.50 µs (0.51) every 3.19 µs; gate rise→RF 2.07 µs (2.10); gate ends 1.57 µs before RF starts; RF end→next gate 0.82 µs. Whole gate precedes its RF, by design.

### Photo 12: `12_0.32us_312kHz_tight_gate_from_GUI_1usdiv.jpg`

![Photo 12](photos/12_0.32us_312kHz_tight_gate_from_GUI_1usdiv.jpg)

**Settings:** same as photo 11, started **from the GUI**

**Readings:** Gate ≈0.52 µs, gate→RF ≈2.1 µs. GUI = command line.

### Photo 13: `13_0.32us_312kHz_from_GUI_500nsdiv_detector_sawtooth.jpg`

![Photo 13](photos/13_0.32us_312kHz_from_GUI_500nsdiv_detector_sawtooth.jpg)

**Settings:** same as photo 12

**Readings:** Detector sawtooth: fast drop on RF, slow recovery into 1 MΩ never completes in 3.2 µs (§11.9). Not an RF problem.

### Photo 14: `14_2us_5kHz_shift0_lead2.6_tail0.6.jpg`

![Photo 14](photos/14_2us_5kHz_shift0_lead2.6_tail0.6.jpg)

**Settings:** 2 µs @1 % (5 kHz), turn-on 2, turn-off 0, **shift 0**, gain 80, CH2 inverted

**Readings:** Gate ≈5.1 µs (5.2), gate→RF ≈2.56 µs (2.6), tail ≈0.55 µs (0.6).

### Photo 15: `15_2us_5kHz_shift+2_lead0.6.jpg`

![Photo 15](photos/15_2us_5kHz_shift+2_lead0.6.jpg)

**Settings:** same as photo 14, **shift +2**

**Readings:** Gate→RF ≈0.45 µs (0.6), gate falls ≈2.6 µs after RF end (2.6). **Shift knob works.**

### Photo 16: `16_2us_5kHz_shift-2_lead4.6.jpg`

![Photo 16](photos/16_2us_5kHz_shift-2_lead4.6.jpg)

**Settings:** same as photo 15, **shift −2**

**Readings:** Gate→RF ≈4.5 µs (4.6), gate falls ≈1.3 µs before RF end (1.4).

### Photo 17: `17_2us_5kHz_pa_on2_off0_before_pa_tuning.jpg`

![Photo 17](photos/17_2us_5kHz_pa_on2_off0_before_pa_tuning.jpg)

**Settings:** 2 µs @5 kHz, turn-on 2, turn-off 0, shift 0

**Readings:** Gate opens 2.6 µs before RF, closes 0.6 µs after. The user then asked for the gate to be only 30 % each side of the RF.

### Photo 18: `18_spectrum_PA_output_10GHz_20MHz_stable_v2.jpg`

![Photo 18](photos/18_spectrum_PA_output_10GHz_20MHz_stable_v2.jpg)

**Settings:** stable_v2 with the PA

**Readings:** HP analyser: centre 10.000 GHz, span 100 MHz, RBW/VBW 3 MHz, ref 19 dBm, att 30 dB, peak detector. ~20 MHz wide chirp spectrum (fine lines = pulsed signal), top ≈ −5 dBm on the display.

### Photo 19: `19_GUI_pi_gate_section_stable_v2.jpg`

![Photo 19](photos/19_GUI_pi_gate_section_stable_v2.jpg)

**Settings:** stable_v2

**Readings:** Page: lead 30, tail 30, turn-on 0, turn-off 0, CAL 2.15, shift 0 → zeros 0.00, USRP burst 3.32 µs, period 200 µs, Pi gate 3.200 µs from 1.550 to 4.750 µs after GPIO_0, RF expected 2.150 µs, "PA on 0.600 µs before to 0.600 µs after".

### Photo 20: `20_GUI_top_stable_v2_transmitting.jpg`

![Photo 20](photos/20_GUI_top_stable_v2_transmitting.jpg)

**Settings:** stable_v2

**Readings:** Page top: TRANSMITTING, 2000 MHz, up-chirp, 20 MHz, pulse 2 µs, duty 1 %, PRF 5000 Hz, gain 70, amp 0.7, Pi gate ticked, USRP gate unticked.
