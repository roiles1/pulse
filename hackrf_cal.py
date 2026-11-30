#!/usr/bin/env python3
"""HackRF amplitude calibration against a signal generator.

Builds a per-frequency offset table so that   dBm = dBFS + offset_db
for one (LNA, VGA) gain setting, amp OFF. Run once per gain setting you use.

Setup: sig gen RF out -> (cable, optional fixed attenuator) -> HackRF RX.
For each frequency the script prompts you to set the sig gen to a CW tone,
captures, and measures tone power by integrating the FFT main lobe
(insensitive to bin scalloping). The HackRF is tuned 1 MHz below the tone
so the LO/DC spike at center never overlaps it.

    python3 hackrf_cal.py                      # defaults: LNA 24, VGA 26, -50 dBm
    python3 hackrf_cal.py --lna 16 --vga 20 --level -40 --loss 1.5
    python3 hackrf_cal.py --freqs 1900,2000,2100
"""
import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time

import numpy as np

RATE = 10e6
OFFSET_HZ = 1e6          # tone sits this far above HackRF center
NFFT = 8192
LOBE_BINS = 6            # +/- bins integrated around the peak (Hann main lobe = +/-2)

# 70 MHz-6 GHz, denser near 2 GHz (default carrier) and around the HackRF
# mixer band edges (~2170 MHz and ~2740 MHz) where the response steps.
DEFAULT_FREQS = [70, 100, 200, 300, 433, 500, 700, 900, 1000, 1200, 1400, 1600,
                 1800, 1900, 2000, 2100, 2150, 2200, 2300, 2450, 2600, 2700,
                 2800, 3000, 3500, 4000, 4500, 5000, 5500, 5800, 6000]


def capture(freq_hz, lna, vga, path, sec=0.1):
    n = int(sec * RATE)
    cmd = ["hackrf_transfer", "-r", path, "-f", str(int(freq_hz)),
           "-s", str(int(RATE)), "-b", str(int(RATE * 0.75)), "-n", str(n),
           "-l", str(lna), "-g", str(vga), "-a", "0"]
    r = subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
    if r.returncode != 0 or not os.path.exists(path) or os.path.getsize(path) < 1000:
        raise RuntimeError("hackrf_transfer failed: " + r.stderr.strip()[-200:])
    raw = np.fromfile(path, dtype=np.int8)
    return raw[: 2 * (len(raw) // 2)]


def tone_dbfs(raw):
    """Return (tone power dBFS, tone freq offset Hz, noise floor dBFS/bin, clipped)."""
    clipped = int(np.abs(raw.astype(np.int16)).max()) >= 127
    x = (raw[0::2].astype(np.float32) + 1j * raw[1::2].astype(np.float32)) / 128.0
    x -= x.mean()
    x = x[int(0.01 * RATE):]                     # drop tuning transient
    win = np.hanning(NFFT).astype(np.float32)
    nseg = len(x) // NFFT
    acc = np.zeros(NFFT)
    for i in range(nseg):
        acc += np.abs(np.fft.fftshift(np.fft.fft(x[i * NFFT:(i + 1) * NFFT] * win))) ** 2
    acc /= nseg
    # Parseval: tone amplitude^2 = sum(|X|^2 over lobe) / (N * sum(w^2)); full scale = 1
    norm = NFFT * float(np.sum(win ** 2))
    freqs = (np.arange(NFFT) - NFFT // 2) * RATE / NFFT
    search = np.abs(freqs - OFFSET_HZ) < 300e3
    k = int(np.flatnonzero(search)[np.argmax(acc[search])])
    lobe = acc[k - LOBE_BINS:k + LOBE_BINS + 1]
    noise_bin = float(np.median(acc)) / norm
    p_tone = float(lobe.sum()) / norm - noise_bin * len(lobe)
    return (10 * np.log10(max(p_tone, 1e-15)), float(freqs[k]),
            10 * np.log10(noise_bin + 1e-15), clipped)


def main():
    p = argparse.ArgumentParser(description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--lna", type=int, default=24, help="0..40 step 8 (default 24)")
    p.add_argument("--vga", type=int, default=26, help="0..62 step 2 (default 26)")
    p.add_argument("--level", type=float, default=-50.0,
                   help="sig gen output dBm (default -50). Never exceed -10.")
    p.add_argument("--loss", type=float, default=0.0,
                   help="cable + attenuator loss in dB between sig gen and HackRF")
    p.add_argument("--freqs", help="comma-separated MHz list (default: 70-6000 sweep)")
    p.add_argument("--out", help="output JSON (default hackrf_cal_L<lna>_G<vga>.json)")
    a = p.parse_args()

    if shutil.which("hackrf_transfer") is None:
        sys.exit("hackrf_transfer not found (brew install hackrf)")
    if a.level > -10:
        sys.exit("refusing: > -10 dBm risks the HackRF front end. Use an attenuator.")
    a.lna -= a.lna % 8
    a.vga -= a.vga % 2
    freqs = [float(f) for f in a.freqs.split(",")] if a.freqs else DEFAULT_FREQS
    out = a.out or f"hackrf_cal_L{a.lna}_G{a.vga}.json"
    p_in = a.level - a.loss

    print(f"\nHackRF cal  LNA {a.lna}  VGA {a.vga}  amp OFF   "
          f"sig gen {a.level:.1f} dBm, loss {a.loss:.1f} dB -> {p_in:.1f} dBm at HackRF")
    print("Sig gen: CW (no modulation), RF ON. Press Enter after each change, "
          "'s' to skip, 'q' to quit and save.\n")

    rows = []
    tmp = os.path.join(tempfile.gettempdir(), "hackrf_cal.iq")
    for f in freqs:
        while True:
            ans = input(f"  set sig gen -> {f:8.1f} MHz  {a.level:.1f} dBm  [Enter] ").strip().lower()
            if ans in ("s", "q"):
                break
            try:
                raw = capture(f * 1e6 - OFFSET_HZ, a.lna, a.vga, tmp)
            except RuntimeError as e:
                print("    ", e)
                continue
            dbfs, foff, nf, clipped = tone_dbfs(raw)
            snr = dbfs - nf
            if clipped:
                print(f"    ADC CLIP — lower sig gen level (or gains) and press Enter again")
                continue
            if snr < 25:
                print(f"    weak tone (SNR {snr:.0f} dB) — check cable/frequency, Enter to retry")
                continue
            off = p_in - dbfs
            ferr = (foff - OFFSET_HZ) / 1e3
            print(f"    tone {dbfs:7.2f} dBFS  SNR {snr:5.1f} dB  freq err {ferr:+.1f} kHz"
                  f"  ->  offset {off:+.2f} dB")
            rows.append({"freq_mhz": f, "dbfs": round(dbfs, 2),
                         "offset_db": round(off, 2), "snr_db": round(snr, 1),
                         "siggen_dbm": a.level, "loss_db": a.loss})
            time.sleep(0.2)
            break
        if ans == "q":
            break

    # merge into an existing table for the same gains (new points replace same freq)
    if os.path.exists(out):
        with open(out) as fh:
            old = json.load(fh)
        if (old.get("lna"), old.get("vga")) == (a.lna, a.vga):
            new_f = {r["freq_mhz"] for r in rows}
            rows = [r for r in old.get("points", []) if r["freq_mhz"] not in new_f] + rows
    rows.sort(key=lambda r: r["freq_mhz"])
    cal = {"lna": a.lna, "vga": a.vga, "amp": 0, "rate": RATE,
           "siggen_dbm": a.level, "loss_db": a.loss,
           "note": "dBm_at_input = dBFS (tone power, full scale=1) + offset_db; "
                   "interpolate linearly in frequency",
           "created": time.strftime("%Y-%m-%d %H:%M"), "points": rows}
    with open(out, "w") as fh:
        json.dump(cal, fh, indent=2)
    print(f"\n{len(rows)} points in table -> {out}")
    print(f"  {'MHz':>8}  {'offset dB':>9}")
    for r in rows:
        print(f"  {r['freq_mhz']:8.1f}  {r['offset_db']:+9.2f}")


if __name__ == "__main__":
    main()
