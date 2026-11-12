# Handoff: gate_monitor.py (PA gate check), for the next Claude

This note sums up a Claude Code session that ran on the Raspberry Pi 5 attached to
the USRP B206mini. It goes with the attached file `gate_monitor.py`.

## Project context
- Repo: `https://github.com/roiles1/pulse`, branch **`pa-gating`**. Do not merge to `main`.
- The project is a pulse radar emulator. `chirp_tx.py --gate` makes a per-pulse TTL gate
  for the client's SSPA on USRP GPIO_0 (J5 pin 2) using ATR. The gate goes high while a
  burst is transmitting and drops low when idle.
- `CLAUDE.md` in the repo holds the full brief: hardware facts, task list and **safety
  rules**. Read it first.

## What `gate_monitor.py` is
It measures the PA gate with the Pi's own GPIO, so it needs no scope and no RF access.

Wiring (3.3 V logic only):
```
USRP J5 GPIO_0 (pin 2) --[1 kOhm]--> Pi header pin 11 (GPIO17)
USRP J5 GND    (pin 6) ------------> Pi header pin 9  (GND)
```
Never connect the USRP 3.3 V pins (1/7) or anything at 5 V to the Pi.

- It uses libgpiod v2 kernel edge timestamps (`python3-libgpiod`), with a pull-down on the line.
- Once a second it prints the gate width, period and duty, plus a missed-edge count. It
  flags **STUCK HIGH** or **no edges** (gate not switching, or wrong wire).
- `--expect-width` / `--expect-period` / `--tol` (default 5 us) give a PASS/FAIL result
  and an exit code.
- Accuracy is about ±5 µs because of interrupt jitter. The script says **nothing** about
  gate-vs-RF timing; that still needs a scope.

Usage, with chirp_tx running the gate test in another terminal:
```
python3 chirp_tx.py --freq 2000e6 --prf 2000 --pulse-len 5e-6 \
    --gate --gate-factor 10 --gain 0 --duration 30
python3 gate_monitor.py --duration 30 --expect-width 50e-6 --expect-period 500e-6
```
Expected readings: factor 10 gives about 50 µs / 500 µs (10 % duty); factor 4 gives about
20 µs / 500 µs (4 %). This is the scripted version of CLAUDE.md task 3, the multimeter test.
If it reports STUCK HIGH, go to CLAUDE.md task 5 (the timed-command fallback).

## What happened in this session
1. Located the PA gating work: `chirp_tx.py --gate`, documented in `README.md` §"PA gate (SSPA)".
2. Committed `gate_monitor.py` on `pa-gating` as **9794ae7**. The Pi has no git identity,
   so the commit used `-c user.name=Claude -c user.email=noreply@anthropic.com`, matching
   earlier commits. Git config was not changed.
3. **Push NOT done yet.** The Pi has no GitHub credentials: no `gh`, no SSH key, and the
   remote uses HTTPS. The user was pushing by hand with a personal access token. At the
   time of writing, local `pa-gating` is **2 commits ahead** of `origin/pa-gating`:
   - `9794ae7` gate_monitor.py: measure the PA gate on the Pi's own GPIO (no scope)
   - `fba4c05` Pi setup: build UHD 4.9 for the B206mini (Debian 13 ships 4.8)
4. `gate_monitor.py` has **not been run on hardware yet** in this session, so there are
   no measured results.

## Still open (from CLAUDE.md)
- Real UHD GPIO calls on this B206mini: not verified on hardware.
- Whether ATR drops the pin low between back-to-back timed bursts (main risk): not verified.
- The fixed gate-vs-RF offset: needs a scope.
- The SSPA gate input level (3.3 V vs "TTL 5V"): still unresolved.

## Safety (copied from CLAUDE.md, do not break)
- No SSPA or amplifier is connected. Never suggest connecting one until the gate timing has
  been checked on a scope.
- Use `--gain 0` for every test unless the user explicitly asks otherwise. Output into a
  50-ohm load or no antenna.
- Never connect the gate wire to the HackRF.
- Never kill chirp_tx while UHD is loading firmware/FPGA.
