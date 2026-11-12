# CLAUDE.md — pulse radar emulator, PA gating work

Read this before touching anything. The **Safety** section is not negotiable.

## Safety rules

- **No SSPA or amplifier is connected.** Do not suggest connecting one until the
  gate timing has been checked on a scope. The gate-vs-RF offset is unknown
  (see Open questions) — a PA gated at the wrong moment can be driven into
  saturation or hot-switched.
- **Use `--gain 0` for every test** unless the user explicitly asks otherwise.
  Transmit into a 50 Ω load, or with no antenna.
- **Never connect the gate wire to the HackRF.** The HackRF is the receive-side
  verifier and its pins are not 3.3 V-tolerant in the same way.
- **3.3 V logic only on the Pi header.** Never connect the USRP 3.3 V pins or
  anything 5 V to a Pi GPIO. The Pi's pins are not 5 V tolerant and there is no
  series protection on the header.
- **Never kill `chirp_tx.py` while UHD is loading firmware/FPGA.** Wait for the
  `[usrp]` line before interrupting, or the device can be left in a state that
  needs a power cycle.
- **The gate pin idles HIGH, and that is not fail-safe.** All 8 front-panel GPIO
  pins on the mini have an FPGA `PULLUP` and come up as *inputs*
  (`fpga/usrp3/top/b2xxmini/b205.ucf:150-157`). So from power-on until
  `chirp_tx.py --gate` configures `DDR`, GPIO_0 floats high — an SSPA wired
  directly to it would be **enabled** that whole time, including while the FPGA
  image loads. Do not wire a PA to this pin without an external pull-down that
  beats the FPGA pullup (a few kΩ to GND), an active-low gate input, or a
  separate hardware interlock. Size and measure it before trusting it.

## Hardware facts

Verified on this machine 2026-11-12:

| Thing | Value |
|---|---|
| Host | Raspberry Pi 5, Linux 6.18.34+rpt-rpi-2712, Debian 13 |
| UHD | **4.10.0.HEAD-0-g2af4ddb9**, built from source in `~/src/uhd` |
| python3-uhd | 4.10.0, same tree |
| libgpiod | python module 2.2.0, C API 2.2.1 (v2 API — `request_lines`, edge timestamps) |
| Pi GPIO chip | `/dev/gpiochip0`, label `pinctrl-rp1`, 54 lines; `GPIO17` = offset 17 |
| User groups | includes `gpio`, so no sudo needed for GPIO |
| USRP attached | **No** — `uhd_find_devices` finds nothing, `lsusb` shows no Ettus device |

Note: the UHD version here is 4.10, not 4.9. A previous handoff note claimed
4.9 was built because "Debian 13 ships 4.8" — whatever happened, the tree in
`~/src/uhd` is 4.10.0 and `README.md` already documents 4.10 as working.

## Gate wiring

```
USRP J5 GPIO_0 (pin 2) --[1 kOhm]--> Pi header pin 11 (GPIO17)
USRP J5 GND    (pin 6) ------------> Pi header pin 9  (GND)
```

The 1 kΩ is a series current limiter, so a direction mistake or a contention
between two drivers cannot source enough current to damage either side.

**The connector is J6, NOT J5.** Confirmed in UHD 4.10's own connector table
for the B200/205/206mini (`host/docs/devices/usrp_b200.dox:426-430`):
**J5 is the JTAG header**, J6 is the GPIO header. The earlier handoff note said
J5; wiring there would put the gate probe into JTAG. The 12-pin GPIO header is:

```
J6 GPIO: 1=3.3V  2=GPIO_0  3=GPIO_1  4=GPIO_2  5=GPIO_3   6=GND
         7=3.3V  8=GPIO_4  9=GPIO_5 10=GPIO_6 11=GPIO_7  12=GND
```

The 3.3 V rails on pins 1 and 7 must never reach the Pi.

### Probing the gate with a scope

- **Probe tip → J6 pin 2** (GPIO_0). **Ground clip → pin 6 or pin 12.**
- **No series resistor.** A 10× passive probe is ~1 MΩ and does not load the
  pin. The 1 kΩ in the Pi wiring above exists only to limit current between two
  pushpull logic outputs if the direction is ever wrong; a scope is passive.
- **Never put a 50 Ω input or a 50 Ω feedthrough on this pin.** 3.3 V into 50 Ω
  is 66 mA against a ≤5 mA/pin guideline for these unbuffered 3.3 V FPGA I/Os.
  Use the 1 MΩ setting. This is the one realistic way to damage the pin with a
  scope.
- Use the 10× setting for bandwidth, and keep the ground lead short if you care
  about edge rise time rather than just width and period.

## Verified UHD GPIO/ATR reference

Read out of the 4.10.0 tree in `~/src/uhd` (commit `2af4ddb`). These are checked
against source, not remembered:

- **Bank is `"FP0"`.** B200 creates exactly one motherboard GPIO bank
  (`host/lib/usrp/b200/b200_impl.cpp:756-805`). `get_gpio_banks(0)` returns
  `["FP0", "RXA", "TXA"]`, but `RXA`/`TXA` are phantoms — B200 never creates a
  `dboard_iface`, so touching them throws. The mboard argument is **required**:
  `get_gpio_banks()` with no args raises `TypeError`, despite the docstring
  example showing it bare.
- **`GPIO_0` is bit 0, mask `0x1`.** The mini exposes 8 lines, mask `0xFF`
  (`b205.v:65`, `b205_core.v:222-225`). `fp_gpio<n>` maps straight to `GPIO_n`
  with no reordering. Bits 8-31 exist in the host registers but are unconnected.
- **`CTRL` bit 1 = ATR, 0 = manual. `DDR` bit 1 = output, 0 = input.**
  (`multi_usrp.hpp:1802-1803`, `gpio_atr_3000.cpp:203-213`.) Ignore
  `gpio_atr_mode_t` in `gpio_defs.hpp:15-18` — that enum is an argument to
  `set_atr_mode()`, not the CTRL bit value, and reads inverted.
- **`ATR_TX` asserts on `run_tx && !run_rx`** — the radio's actual TX run
  signal, not the mere existence of a streamer. The FPGA mux is
  `fpga/usrp3/lib/control/gpio_atr.v:67-77`, fed from
  `radio_legacy.v:277-286`. There is a ~2 `radio_clk` cycle pipeline delay.
- **Gotcha: `mask` does not protect other bits for `CTRL`/`DDR` on B200.**
  Those two go through a string-vector path
  (`multi_usrp.cpp:2310-2329` → `b200_impl.cpp:781-790`) that rebuilds the full
  32-bit word and calls the *maskless* setter, forcing every unlisted bit to ATR
  mode (CTRL) or input (DDR). **Write all 8 bits in one call with `mask=0xFF`**;
  never read-modify-write. `ATR_*` and `OUT` take the integer path and do honor
  the mask.
- **`"SRC"` always throws on B200**, and the `"SRC"` getter throws with a
  misleading "Can't set" message. `"READBACK"` is read-only. FP-GPIO ATR is
  hard-wired to radio 0 and cannot be re-sourced.
- **B206mini runs the B205mini bitstream** (`b200_iface.hpp:74`), so everything
  under `fpga/usrp3/top/b2xxmini/` applies.
- **Risk: UHD's own test suite skips this API on B2xx.**
  `host/tests/devtest/multi_usrp_test.py:758-776` puts `get_gpio_attr`,
  `set_gpio_attr` and `get_gpio_banks` in the skip list for B206mini/B205mini/
  B200mini/B200/B210. There is no B2xx front-panel GPIO section in
  `host/docs/gpio_api.dox` at all. So this path is not covered upstream —
  expect to verify it yourself on hardware.

Interactive check with the shipped example, which defaults to `FP0` on B200:

```bash
uhd_gpio --args type=b200 --bits 8 --bitbang --ddr 0x1 --out 0x1
```

## The scripts

| File | Runs on | Purpose |
|---|---|---|
| `chirp_tx.py` | Pi | The transmitter. `--gate` adds the PA gate (see below) |
| `gate_monitor.py` | Pi | Measures the gate with the Pi's own GPIO — no scope, no RF access |
| `gate_sim.py` | Pi | Drives a known pulse train on a Pi pin, to self-test `gate_monitor.py` with no USRP |

### gate_monitor.py

Uses libgpiod v2 kernel edge timestamps with a pull-down on the line. Once a
second it prints gate width, period, duty and a missed-edge count, and flags
**STUCK HIGH** or **no edges**. `--expect-width` / `--expect-period` / `--tol`
(default 5 µs) give PASS/FAIL and an exit code.

Accuracy is about **±5 µs** because of interrupt latency. It is good for:
is the gate switching at all, is it stuck high, and what are the width / period
/ duty. It says **nothing** about gate-vs-RF timing — that needs a scope.

The missed-edge counter is cumulative over the whole run, not per interval.

### gate_sim.py

Validates `gate_monitor.py` end-to-end without the USRP. Jumper pin 13
(GPIO27) to pin 11 (GPIO17), run `gate_sim.py` in one terminal and
`gate_monitor.py` in another, and check they agree.

Timing is userspace, so only good to a few hundred µs — use the 5 ms / 50 ms
default, not microsecond pulses. Without SCHED_FIFO (`sudo`) the occasional
pulse gets truncated by the scheduler; the median stays right.

**Disconnect the USRP gate wire from pin 11 before using this**, or two outputs
fight over one net.

## Status

- `gate_monitor.py` and `gate_sim.py`: run correctly on this Pi. The no-edge and
  level-read paths are verified. The edge-measurement path still needs the
  loopback jumper to be confirmed.
- `chirp_tx.py --gate`: see the task list below.
- Nothing has been tested against a real USRP in this session — none is attached.

## Resolved

1. **Does ATR de-assert between back-to-back timed bursts? — Yes, cleanly.**
   The ATR output mux is a pure combinational function of `run_tx`/`run_rx`
   with no latch, hold timer or one-shot (`gpio_atr.v:63-83`), and `run_tx`
   comes straight off the TX burst state machine (`new_tx_control.v:57`), which
   returns to `ST_IDLE` on `eop & eob` (`:138-141`, `:156-159`). So
   `end_of_burst` genuinely drops the pin to `ATR_0X`. The only ways it stays
   high are forgetting `end_of_burst`, or running full-duplex with `ATR_XX` set
   — which is why `chirp_tx.py` sets `ATR_XX = 0`.
2. **Is 333–2000 bursts/second feasible? — Yes.** Queued timed bursts sit in the
   device FIFO and each fires at its own timestamp (`new_tx_control.v:178` holds
   `sample_tready` low while idle), so this is *not* 2000 real-time USB
   round-trips a second. Bandwidth is a non-issue: 2000 small packets/s against
   a 53 MB/s USB 2 ceiling. Minimum burst length is 1 sample and no minimum gap
   is enforced anywhere.

## Open questions

1. **The gate-vs-RF offset. Still unknown, and nothing in UHD bounds it.**
   The ATR edge *leads* the RF by the AD9361's TX latency on **both** edges, and
   there is no compensation: `radio_legacy.v:358-359` forces the codec bus to
   idle the instant `run_tx` drops, and `duc_chain.v:64-72` gates the
   interpolators with `run`, so the DUC's group-delay tail is **truncated, not
   flushed**. There is no `atr_delay` register on B2xx — the only one in the tree
   is legacy USRP1. Host→pin latency itself is deterministic and tiny (4
   `radio_clk` cycles, ~65 ns at 61.44 MHz); it is the AD9361 analog chain that
   is unmodelled. **Measure it on a scope before connecting a PA.**
2. ~~Real UHD GPIO calls on this B206mini~~ — **VERIFIED on hardware
   2026-11-12**, serial 365C065, USB 3 at 5000 Mbps. `get_gpio_banks(0)` returns
   `['FP0', 'RXA', 'TXA']` as predicted; the full `CTRL`/`DDR`/`ATR_*` sequence
   in `setup_pa_gate` runs clean, as does `park_pa_gate`. Confirmed by
   `READBACK`:

   | State | READBACK | GPIO_0 |
   |---|---|---|
   | all 8 pins as inputs (`DDR=0`) | `0xff` | **HIGH** — pullup confirmed |
   | ATR mode, idle, not transmitting | `0xfe` | low |
   | parked, manual output driving low | `0xfe` | low |

   So the idles-high hazard is real and both mitigations work. **Unexplained:** a
   `READBACK` taken at the very start of a fresh session, before touching any
   GPIO register, returned `0x00` (everything low) rather than the `0xff` that
   forcing `DDR=0` produces. The exact power-on/FPGA-load pin state is therefore
   still unconfirmed from software — scope the pin through a power-cycle to
   settle it, and until then assume it can be high.
3. **The SSPA gate input level** — 3.3 V vs "TTL 5 V": unresolved. If the SSPA
   needs 5 V this needs a level shifter, not a direct wire. Also, do not drive a
   PA enable pin straight off the FPGA: the closest current spec in the UHD tree
   is ≤5 mA/pin, and these are bare 3.3 V FPGA I/O with no buffering.
4. **The GPIO connector designator** (see Gate wiring): J5 vs J6 unresolved
   against the actual board.
5. ~~Late/underrun behavior at 2 kHz in practice~~ — **MEASURED clean
   2026-11-12.** 20 s at PRF 2 kHz, 5 µs pulse, gate factor 10, `--gain 0` into
   a spectrum analyser: **39889 bursts, 0 underflows, 0 late, 0 dropped, 0 short
   sends, 0 resyncs** — and that was *without* RT priority (no sudo) and on the
   default governor. Flow control settles the queue about 135 ms ahead, which is
   a healthy margin against the 500 µs PRI.

   Late bursts are *dropped* (`new_tx_control.v:122-128`) — a missing gate
   pulse. Mid-burst underruns put the state machine in `ST_ERROR`, dropping
   `run_tx`, which **truncates the gate mid-pulse** — the hot-switching case
   that damages PAs. `chirp_tx.py` counts these separately and sets
   `underflow_policy=next_burst` so a glitch costs exactly one pulse.

   Bug found during that bring-up, now fixed: the resync check originally
   compared the queue lead against `GATE_START_LEAD` (200 ms) instead of a small
   margin, so it fired every second and silently skipped ~6 % of pulses
   (2413 of 42255) while every error counter still read zero. If you see
   `resync:` lines in a run, pulses are missing even though nothing reports an
   error.

## Gating modes and their measured limits

Three ways to gate, because the host — not the FPGA — is the bottleneck. Every
gate edge costs one timed `send()`, and this Pi tops out near **8200 sends/s**
(clean to 9 kHz, breaks at 10 kHz).

| Mode | What the gate does | Limit |
|---|---|---|
| `--gate` | one gate per pulse, continuous | PRF ≤ 9 kHz |
| `--gate-group N` + `--group-period T` | N pulses, **N separate gates**, group repeats | avg `N/T` ≤ 9000/s |
| `--gate-batch N` + `--batch-period T` | **one** gate spanning N pulses | batch rate ≤ 9000/s |

**Group mode is what makes per-pulse gating possible above 9 kHz.** The whole
group is pre-queued into the device FIFO and the FPGA fires each burst off its
own timestamp, so the host only has to sustain the *average* rate `N/T`, never
the pulse rate. Measured 2026-11-12 at 200 kHz PRF, 0.48 µs pulse, 0.48 µs gate:

| N | Group period | Span | On-time | Result |
|---|---|---|---|---|
| 100 | 20 ms | 0.5 ms | 2.5 % | 40134 bursts, all counters 0 |
| 100 | 12.5 ms | 0.5 ms | **4.00 %** | 79534 bursts, all counters 0 |
| 500 | 62.5 ms | 2.5 ms | **4.00 %** | 79634 bursts, all counters 0 |
| 1000 | 125 ms | 5.0 ms | **4.00 %** | 79653 bursts, all counters 0 |

**On-time is pinned at 4 % and a bigger group does not help.** The algebra:

```
on-time = (N x PRI) / (N / host_rate) = PRI x host_rate
        = 5 us x 8000/s = 4 %          <- N cancels
```

So gated pulses at 200 kHz can occupy at most ~4 % of the timeline, in any
group size. **Back-to-back groups are impossible** — that is just sustained
200 kHz per-pulse gating, which needs 200000 sends/s against a 8200/s host.

If you need *continuous* gated output, the options are: drop the pulse rate to
≤ 9 kHz, use `--gate-batch` (continuous, but one gate covers many pulses), or
build a custom bitfile using the `FAB_CTRL_EN` path already present in
`gpio_atr.v` and derive the gate from `run_tx` in fabric.

## Scope bring-up order

Do these in order. Do not skip to step 3.

1. **Gate alone, no RF, no PA.** `--gate --setup-check` to prove the GPIO calls
   work, then a real gated run at `--gain 0` with no antenna. Scope the gate pin
   (probe ground to header pin 6 or 12 — *not* pins 1/7, those are 3.3 V).
   Confirm width, period and clean edges.

   Run `gate_monitor.py` at the same time, on the same signal. The point is not
   to measure the gate — the scope is doing that, far better — it is to
   **calibrate the monitor against the scope** on the real waveform, so its
   numbers can be trusted later for unattended soak runs. Do not bother with
   `gate_sim.py` if a scope is available; it validates the monitor against a
   jittery userspace pulse train, which is strictly worse than validating it
   against the scope on the actual gate.
2. **Gate vs RF, still no PA.** Power detector on the **USRP TX output
   directly**, through enough attenuation for the detector. Scope ch1 = gate,
   ch2 = detector. This is the measurement that answers open question 1, and it
   does not need an amplifier in circuit. Record the offset on both edges and
   confirm the `--gate-factor` padding covers it with margin.
3. **Only then, the PA.** By this point you know the offset, you know the gate
   never truncates under load, and you have dealt with the idles-high problem
   and the drive-level question.

## Git

- Remote `origin` is **SSH** (`git@github.com:roiles1/pulse.git`), and SSH auth
  currently fails on this Pi (`Permission denied (publickey)`). `~/key` /
  `~/key.pub` exist but are not loaded or not authorized. There is no `gh`.
  So pushing from here needs the key set up first — ask the user, do not push
  without being asked.
- Work branch: **`pa-gating`**. Do not merge to `main`.
- The Pi has no git identity. Earlier commits used
  `-c user.name=Claude -c user.email=noreply@anthropic.com`. Match that; do not
  change the git config.
