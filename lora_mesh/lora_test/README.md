# LoRa611Pro bring-up, link & RF tests

Bench work on two NiceRF **LoRa611Pro** (433 MHz, TTL) UART LoRa modules, driven from a Mac
through FT232R USB-serial adapters. This covers wiring, the configuration protocol, the
control GUI, transmitter measurements, and a conducted sensitivity test in RF boxes.

Full TX report with analyzer photos: [LoRa611Pro_TX_Test_Report.pdf](LoRa611Pro_TX_Test_Report.pdf)

**Dates:** 2026-11-26 – 2026-11-30 · **Firmware:** `LORA611PRO_VER5.2_E` (both units)

| Unit | USB adapter | Notes |
|---|---|---|
| Module A | FT232R `BG03SA1C` | TX power measured |
| Module B | FT232R `BG03YHR6` | |

## 1. Results at a glance

| Test | Spec (datasheet V4.2) | Result | Verdict |
|---|---|---|---|
| Radio link A ↔ B (bench) | — | 5/5 each way, 627–707 ms (656 bps) | ✅ Pass |
| TX power, level 7, module A | +20 dBm (100 mW) | **+20.2 dBm (≈105 mW)** | ✅ Pass |
| Occupied bandwidth (656 bps) | not specified | ≈64 kHz → LoRa BW 62.5 kHz | ℹ️ |
| Carrier frequency, module A | 433.92 MHz | ≈433.915 MHz (≈ −5 kHz, −12 ppm) | ℹ️ |
| Out-of-channel noise ±500 kHz | not specified | ≈ −66 dBc (10 kHz RBW) | ℹ️ |
| RX sensitivity, 656 bps | ≈ −130 dBm (scaled from −139 @ 91 bps) | A ≈ −131.5 dBm, B ≈ −129…−130 dBm *(if chain = 152 dB, see §6)* | ✅ likely |
| RX sensitivity, 91 bps | −139 dBm | better than ≈ −132 dBm (limit not reached) | ⏳ open |

## 2. Hardware & wiring

```
Mac ── USB hub ─┬─ FT232R BG03SA1C (I/O jumper 3.3 V) ── Module A
                └─ FT232R BG03YHR6 (I/O jumper 3.3 V) ── Module B
```

| Module pin | Connect to | Note |
|---|---|---|
| 1 VCC | FTDI **5 V** | 3.3–6.5 V range; TX draws ≈130 mA. The FTDI 3.3 V pin (~50 mA) is too weak. |
| 2 GND | FTDI GND | must be common with the FTDI |
| 3 TXD | FTDI **RX** | crossed |
| 4 RXD | FTDI **TX** | crossed |
| 5 SET | FTDI **RTS** | low = config mode, high = data mode |
| 6 CS | open | internal pull-up = module enabled |

- **FTDI I/O jumper on 3.3 V.** SET, TXD and RXD are 3.3 V logic (datasheet §5).
- **SET on RTS** lets software switch modes: RTS asserted (pin low) = config, released (pin high) = data.
  Found by probing: both modules only answered config commands with RTS asserted.
- **LEDs:** red + blue blink 3× at power-up; both solid = config mode.

## 3. Configuration protocol (datasheet §8)

Only while SET is low. 9600 8N1, binary: `AA FA <cmd> [params]`, replies end in `\r\n`.
Ordinary `AT` commands get no reply.

| Command | Function | Reply seen |
|---|---|---|
| `AA FA AA` | model / version | `LORA611PRO_VER5.2_E` |
| `AA FA 01` | read 33-byte parameter block | `14 01 03 07 03 02 01 01 \| 00000000 \| 000A \| 00 00 00 \| 000102…0F` |
| `AA FA 02` | factory defaults | `OK` |
| `AA FA 03` + 33 B | write parameter block | `OK` / `ERROR` |
| `AA FA 04` | RSSI | e.g. `-124` (idle) |

Parameter block order: channel · band · air rate · power · baud · data bits · stop bits · parity ·
NET ID (4) · NODE ID (2) · MESH · node mode · AES · key (16).

Factory settings (both units): **channel 20 = 433.92 MHz, 656 bps, power 7, 9600 8N1,
NET ID 0, non-MESH, AES off.**

## 4. Control GUI: `lora_gui.py`

```bash
python3 lora_mesh/lora_gui.py   # http://localhost:8810, needs pyserial
```

On start-up and with **⟳ Reset** it rescans USB and connects A = `BG03SA1C`, B = `BG03YHR6`
(SET via RTS). Other adapters fill a free panel.

| Control | What it does |
|---|---|
| Config mode / Data mode | toggles SET through RTS |
| Read / Apply / RSSI | channel, air rate, power, NET ID (config mode only) |
| Match B to A | copies A's radio settings onto B |
| Send | sends a message (data mode, ≤200 bytes) |
| Link test A→B / B→A | numbered pings: delivery count and latency |
| Continuous TX | back-to-back 200-byte packets for analyzer measurements |

The GUI never changes UART settings, and refuses config commands in data mode (they would
be transmitted over the air).

## 5. Transmitter test (module A, level 7)

**Setup:** module A → cable → 30 dB pad → spectrum analyzer (30 Hz – 26.5 GHz). ATTEN 10 dB,
RL 0 dBm, RBW/VBW 10 kHz, span 1.01 MHz, sweep 50 ms. Stimulus: GUI Continuous TX
(200 B every 2.62 s, ≈85 % duty).

**Path loss:** CW generator 0 dBm at 433.92 MHz through the pad + cable → −31.17 dBm →
**31.2 dB**.

**Power:** flat top of the LoRa chirp −11.00 dBm + 31.2 dB = **+20.2 dBm (≈105 mW)**.
A LoRa chirp is constant-envelope, so with a 10 kHz RBW and peak detection the flat top is
the full output power.

**Spectrum:** flat-top edges at 433.883 / 433.947 MHz → ≈64 kHz wide (BW 62.5 kHz);
centre ≈433.915 MHz; skirts ≈ −66 dBc at ±500 kHz.

**Uncertainty:** substitution measurement, about ±0.5–1 dB (generator accuracy, connectors).

| Level 7 spectrum | Path-loss calibration |
|---|---|
| ![TX level 7](img/tx_lvl7_a.jpg) | ![CW calibration](img/cal_cw_path_loss.jpg) |

More photos in [img/](img/).

## 6. Sensitivity test (conducted, two RF boxes)

**Setup:** module A ↔ attenuator chain (30 + 60 + 60 dB, plus ~1 dB added later) ↔ module B,
each module in its own RF box. USB to the Mac through a **JRE USB 2-2** dual filtered
feedthrough (passive, one channel per module). 20-ping link tests per point.

| Run | Rate | A → B | B → A |
|---|---|---|---|
| 1 (30+60+60) | 656 bps | 2/20 | 20/20 |
| 2 (+~1 dB) | 656 bps | 0/20 | 15/20 |
| 2 (+~1 dB) | 91 bps | 19/20 | 19/20 |

**Total loss: still to be confirmed.** Two values came up:

| Chain loss | A RX @ 656 bps | B RX @ 656 bps | Fits the physics? |
|---|---|---|---|
| **≈152 dB** (31.2 measured + 2 × 60 nominal + ~1) | ≈ −131.5 dBm | ≈ −129…−130 dBm | ✅ matches the expected ≈ −130 dBm |
| **157 dB** (measured value reported) | ≈ −137 dBm | ≈ −135 dBm | ⚠️ 5–6 dB better than expected at 656 bps |

656 bps needs about 7–8 dB more signal than 91 bps, so with the datasheet's −139 dBm at
91 bps the 656 bps limit should be about −131 dBm. A 157 dB total is only credible if each
pad was measured separately and summed. Measuring the whole chain end to end puts −157 dBm
below the analyzer's noise floor.

**Observations:**
- Module B's receiver is consistently about 2 dB weaker than A's (or B transmits more than A;
  B's TX power hasn't been measured).
- B → A worked where A → B failed, so the asymmetry is in the modules, not the (reciprocal)
  path.

**Still to do:**
1. Measure each 60 dB pad separately (0 dBm CW → expect ≈ −60 dBm each) and settle the total.
2. **Leakage check:** replace the chain with a 50 Ω load; the other module must receive 0/20.
   433 MHz may pass through the USB filter (a related JRE model only rejects above 700 MHz).
3. 91 bps limit: add about 8 dB and rerun.
4. Measure module B's TX power.

## 7. Packet timing

Datasheet delay, serial in → serial out (non-MESH). The 200-byte column is extrapolated.

| Air rate (bps) | 1 byte | 56 bytes | 200 bytes |
|---|---|---|---|
| 91 | 2240 ms | 5847 ms | ≈15.3 s |
| 164 | 1120 | 3089 | ≈8.2 s |
| 296 | 561 | 1711 | ≈4.7 s |
| **656** (default) | 323 | 941 | ≈2.6 s |
| 830 | 284 | 737 | ≈1.9 s |
| 1557 | 144 | 392 | ≈1.0 s |
| 2932 | 75 | 220 | ≈600 ms |
| 4750 | 46 | 139 | ≈380 ms |
| 9501 | 25 | 73 | ≈200 ms |
| 17353 | 15 | 45 | ≈125 ms |

Measured 12-byte ping latency: **627–724 ms at 656 bps**, **3.05–3.16 s at 91 bps**.
The exact time on air can be measured on the analyzer in zero span (433.92 MHz, RBW 1 MHz,
video trigger).

## 8. Troubleshooting notes

| Symptom | Cause / fix |
|---|---|
| No reply to `AT` commands | Wrong protocol. Use binary `AA FA …`, and SET must be low. |
| No reply at all | SET not low; TX/RX not crossed; module under-powered (FTDI 3.3 V pin). |
| Adapter not seen by the Mac | Bad cable or hub; through the RF box, outside and inside connectors must be on the **same filter channel**. Test by plugging the adapter straight into a known-good port. |
| No LED on the adapter through the filter | No VBUS on that path: wrong channel pairing or a loose connector (the JRE filter is passive and needs no power). |
| Garbled but repeatable replies from one module | Wiring disturbed inside the box (GND / TXD / RXD). Fixed by re-seating the wiring and power-cycling. |
| Bursts of junk right after power-up | Normal: the module resets for about 2 s at power-on. |

## 9. Current state

- Both modules are set to **91 bps** (left from the sensitivity run). Use *Match B to A* or
  Apply to go back to 656 bps.
- Module A is at power level 7.
- The level-0 power reading was excluded from these results by request; levels 0–6 are not
  yet characterised.
