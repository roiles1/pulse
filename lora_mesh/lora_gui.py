#!/usr/bin/env python3
"""
LoRa611Pro link GUI: drive two NiceRF LoRa611Pro modules (each on its own
USB-serial adapter), configure them, and make them talk to each other.

    python3 lora_gui.py            # serves http://localhost:8810 and opens it
    python3 lora_gui.py --no-browser

Needs only pyserial.

Module protocol (datasheet V4.2, section 8):
  * SET pin LOW  -> config mode: binary commands "AA FA <cmd> [params]" at
    9600 8N1, replies end with "\\r\\n". Both LEDs on solid.
  * SET pin HIGH -> data mode: transparent; bytes written to the UART are sent
    over the air, received packets come out of the UART.

SET control per module:
  * "none" - SET is hardwired (jumper to GND = config, open = data). The GUI
             cannot switch modes; move the wire and power-cycle.
  * "dtr"/"rts" - SET is wired to that FTDI output. Asserted (pin low) means
             config mode, released (pin high) means data mode. Keep the FTDI
             I/O jumper on 3.3 V: SET/TXD/RXD are 3.3 V logic.

Safety: the GUI never changes the module UART settings (baud/bits/parity),
so a write can't cut the link to the module.
"""
import argparse
import collections
import glob
import json
import os
import threading
import time
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse

import serial

HERE = os.path.dirname(os.path.abspath(__file__))
PORT = 8810
HDR = b"\xAA\xFA"

BANDS = {1: (433, 414.92), 2: (470, 470.92), 3: (868, 849.92), 4: (915, 895.92)}
RATES = [91, 164, 296, 656, 830, 1557, 2932, 4750, 9501, 17353]
POWERS_DBM = [-1, 2, 5, 8, 11, 14, 17, 20]
BAUDS = [1200, 2400, 4800, 9600, 14400, 19200, 38400, 57600, 76800, 115200]
DATABITS = {1: 7, 2: 8, 3: 9}
PARITY = {1: "N", 2: "O", 3: "E"}
MAX_PAYLOAD = 200          # module internal buffer
RX_IDLE_S = 0.08           # gap that ends one received packet
# datasheet section 7b, non-MESH: serial-in -> serial-out time (ms) for 1 and
# 56 bytes per air-rate index; used to pace continuous TX without overflowing
LAT_1B = [2240, 1120, 561, 323, 284, 144, 75, 46, 25, 15]
LAT_56B = [5847, 3089, 1711, 941, 737, 392, 220, 139, 73, 45]


def packet_time_ms(nbytes, rate_idx):
    t1, t56 = LAT_1B[rate_idx], LAT_56B[rate_idx]
    return t1 + (t56 - t1) * (nbytes - 1) / 55.0

_seq_lock = threading.Lock()
_seq = 0


def next_seq():
    global _seq
    with _seq_lock:
        _seq += 1
        return _seq


# ---------------------------------------------------------------- parameters
def decode_params(b):
    """33-byte parameter block (reply to AA FA 01, payload of AA FA 03)."""
    if len(b) < 33:
        raise ValueError(f"parameter block too short ({len(b)} bytes)")
    ch, band, rate, pwr, baud, dbits, stop, par = b[:8]
    return {
        "channel": ch, "band": band, "rate": rate, "power": pwr,
        "baud": baud, "databits": dbits, "stopbits": stop, "parity": par,
        "net_id": b[8:12].hex().upper(), "node_id": b[12:14].hex().upper(),
        "mesh": b[14], "node_mode": b[15], "aes": b[16],
        "key": b[17:33].hex().upper(),
    }


def describe(p):
    base = BANDS.get(p["band"], (0, 0.0))
    return {
        "band_mhz": base[0],
        "freq_mhz": round(base[1] + (p["channel"] - 1), 2),
        "rate_bps": RATES[p["rate"]] if p["rate"] < len(RATES) else None,
        "power_dbm": POWERS_DBM[p["power"]] if p["power"] < len(POWERS_DBM) else None,
        "uart": "%s %s%s%s" % (
            BAUDS[p["baud"]] if p["baud"] < len(BAUDS) else "?",
            DATABITS.get(p["databits"], "?"), PARITY.get(p["parity"], "?"),
            p["stopbits"]),
    }


def encode_params(p):
    rng = {"channel": (1, 40), "band": (1, 4), "rate": (0, 9), "power": (0, 7),
           "baud": (0, 9), "databits": (1, 3), "stopbits": (1, 2),
           "parity": (1, 3), "mesh": (0, 1), "node_mode": (0, 2), "aes": (0, 1)}
    for k, (lo, hi) in rng.items():
        v = int(p[k])
        if not lo <= v <= hi:
            raise ValueError(f"{k}={v} out of range {lo}..{hi}")
    hexf = {"net_id": 4, "node_id": 2, "key": 16}
    raw = {}
    for k, n in hexf.items():
        h = str(p[k]).replace(" ", "")
        raw[k] = bytes.fromhex(h)
        if len(raw[k]) != n:
            raise ValueError(f"{k} must be {n} bytes ({2 * n} hex digits)")
    out = bytes(int(p[k]) for k in ("channel", "band", "rate", "power", "baud",
                                    "databits", "stopbits", "parity"))
    out += raw["net_id"] + raw["node_id"]
    out += bytes([int(p["mesh"]), int(p["node_mode"]), int(p["aes"])])
    out += raw["key"]
    assert len(out) == 33
    return out


def printable(data):
    try:
        s = data.decode("utf-8")
        if all(c.isprintable() or c in "\r\n\t" for c in s):
            return s
    except UnicodeDecodeError:
        pass
    return None


# -------------------------------------------------------------------- module
class Module:
    def __init__(self, side, path, set_line="none"):
        if set_line not in ("none", "dtr", "rts"):
            raise ValueError("set_line must be none, dtr or rts")
        self.side, self.path, self.set_line = side, path, set_line
        ser = serial.Serial()
        ser.port, ser.baudrate, ser.timeout = path, 9600, 0.05
        ser.dtr = False     # released before open: no glitch into config mode
        ser.rts = False
        ser.open()
        self.ser = ser
        self.lock = threading.Lock()
        self.log = collections.deque(maxlen=400)
        self.rxbuf = bytearray()
        self.last_rx = 0.0
        self.mode = "data" if set_line != "none" else "unknown"
        self.version = None
        self.rate_idx = 3          # last known air rate (factory 656 bps)
        self.cw = None             # continuous-TX state dict while running
        self.cw_stop = threading.Event()
        self.alive = True
        self._add("sys", f"opened {path} (SET control: {set_line})")
        threading.Thread(target=self._reader, daemon=True).start()

    # log ------------------------------------------------------------------
    def _add(self, kind, text, data=None):
        e = {"id": next_seq(), "t": time.time(), "dir": kind, "text": text}
        if data is not None:
            e["hex"] = data.hex(" ")
        self.log.append(e)
        return e

    def _flush_rx(self, force=False):
        if self.rxbuf and (force or time.time() - self.last_rx > RX_IDLE_S):
            data = bytes(self.rxbuf)
            self.rxbuf.clear()
            txt = printable(data)
            self._add("rx", txt if txt is not None else "<binary>", data)

    def _reader(self):
        while self.alive:
            try:
                with self.lock:
                    chunk = self.ser.read(256)
                    if chunk:
                        self.rxbuf += chunk
                        self.last_rx = time.time()
                    self._flush_rx()
            except (serial.SerialException, OSError) as ex:
                self._add("sys", f"serial error: {ex}")
                self.alive = False
                break
            time.sleep(0.005)

    # config commands -------------------------------------------------------
    def _cmd(self, c, params=b"", expect=None, timeout=1.0):
        if self.mode == "data":
            raise RuntimeError("module is in data mode; switch to Config first "
                               "(a command now would be transmitted over the air)")
        with self.lock:
            self._flush_rx(force=True)
            self.ser.reset_input_buffer()
            self.ser.write(HDR + c + params)
            self.ser.flush()
            buf = bytearray()
            end = time.time() + timeout
            while time.time() < end:
                chunk = self.ser.read(64)
                if chunk:
                    buf += chunk
                    if expect is not None:
                        if len(buf) >= expect:
                            break
                    elif buf.endswith(b"\r\n"):
                        break
        if not buf:
            raise RuntimeError("no reply: is SET low (config mode) and the module powered?")
        if self.set_line == "none":
            self.mode = "config"
        return bytes(buf)

    def read_version(self):
        self.version = self._cmd(b"\xAA").decode(errors="replace").strip()
        return self.version

    def read_params(self):
        r = self._cmd(b"\x01", expect=35)
        p = decode_params(r)
        self.rate_idx = p["rate"] if p["rate"] < len(RATES) else self.rate_idx
        return p

    def write_params(self, new):
        cur = self.read_params()
        p = dict(cur)
        for k in ("channel", "band", "rate", "power", "net_id", "node_id",
                  "mesh", "node_mode", "aes", "key"):
            if k in new and new[k] is not None:
                p[k] = new[k]
        # UART settings are never changed from here (see module docstring)
        r = self._cmd(b"\x03", encode_params(p))
        if not r.startswith(b"OK"):
            raise RuntimeError(f"module rejected settings: {r!r}")
        back = self.read_params()
        self._add("sys", "settings written: %(freq_mhz)s MHz, %(rate_bps)s bps, "
                         "%(power_dbm)+d dBm" % describe(back))
        return back

    def with_config(self, fn):
        """Run fn in config mode; if the module was in data mode, go back after."""
        prev = self.mode
        if prev != "config":
            if self.set_line == "none":
                raise RuntimeError("SET is hardwired: put the module in config mode "
                                   "with the jumper first")
            self.set_mode("config")
        try:
            return fn()
        finally:
            if prev == "data":
                self.set_mode("data")

    def read_rssi(self):
        return self._cmd(b"\x04").decode(errors="replace").strip()

    # mode ------------------------------------------------------------------
    def set_mode(self, mode):
        if mode not in ("config", "data"):
            raise ValueError("mode must be config or data")
        if self.set_line == "none":
            raise RuntimeError("SET is hardwired: use the jumper (GND = config, "
                               "open = data) and power-cycle the module")
        if mode == "config":
            self.stop_cw()
        with self.lock:
            setattr(self.ser, self.set_line, mode == "config")  # asserted = low
        time.sleep(0.6)
        self.mode = mode
        self._add("sys", f"switched to {mode} mode")
        if mode == "config":
            try:
                self.read_version()
            except RuntimeError as ex:
                self.mode = "unknown"
                raise RuntimeError(f"SET pulled low but module silent ({ex})")

    # data ------------------------------------------------------------------
    def send(self, data):
        if not data:
            raise ValueError("nothing to send")
        if len(data) > MAX_PAYLOAD:
            raise ValueError(f"max {MAX_PAYLOAD} bytes per message")
        if self.mode == "config":
            raise RuntimeError("module is in config mode; switch to Data first")
        with self.lock:
            self.ser.write(data)
            self.ser.flush()
        txt = printable(data)
        self._add("tx", txt if txt is not None else "<binary>", data)

    # continuous TX (for power / spectrum measurements) -----------------------
    def start_cw(self, nbytes=MAX_PAYLOAD, gap_ms=60):
        """Send max-length packets back to back so the PA is keyed most of the
        time. Pacing comes from the datasheet latency table plus a small gap,
        so the module's 200-byte buffer never overflows."""
        if self.mode == "config":
            raise RuntimeError("module is in config mode; switch to Data first")
        self.stop_cw()
        nbytes = max(1, min(MAX_PAYLOAD, int(nbytes)))
        pattern = b"LoRa611Pro TX power test 0123456789 "
        payload = (pattern * (nbytes // len(pattern) + 1))[:nbytes]
        period = packet_time_ms(nbytes, self.rate_idx) + gap_ms
        self.cw_stop.clear()
        self.cw = {"on": True, "sent": 0, "bytes": nbytes,
                   "period_ms": round(period), "rate_bps": RATES[self.rate_idx]}
        self._add("sys", f"continuous TX on: {nbytes} B every {period:.0f} ms "
                         f"@ {RATES[self.rate_idx]} bps")

        def run():
            while not self.cw_stop.is_set() and self.alive:
                with self.lock:
                    self.ser.write(payload)
                    self.ser.flush()
                self.cw["sent"] += 1
                self.cw_stop.wait(period / 1000.0)
        threading.Thread(target=run, daemon=True).start()

    def stop_cw(self):
        if self.cw and self.cw.get("on"):
            self.cw_stop.set()
            self.cw["on"] = False
            self._add("sys", f"continuous TX off ({self.cw['sent']} packets sent)")

    def rx_since(self, seq):
        return b"".join(bytes.fromhex(e["hex"]) for e in list(self.log)
                        if e["dir"] == "rx" and e["id"] > seq and "hex" in e)

    def close(self):
        self.stop_cw()
        self.alive = False
        try:
            with self.lock:
                self.ser.close()
        except Exception:
            pass

    def state(self):
        return {"port": self.path, "set_line": self.set_line, "mode": self.mode,
                "version": self.version, "alive": self.alive, "cw": self.cw,
                "log": list(self.log)[-200:]}


MODULES = {"A": None, "B": None}
# adapter serial numbers pinned to each side by Reset (override with --a/--b)
PREFERRED = {"A": "BG03SA1C", "B": "BG03YHR6"}


def reset_all(set_line="rts"):
    """Close everything, rescan ports, reconnect: pinned adapters to their
    side first, any other adapter to a free side. Modules start in data mode."""
    for s, m in list(MODULES.items()):
        if m:
            m.close()
        MODULES[s] = None
    time.sleep(0.3)
    ports = list_ports()
    plan = {}
    for side, serial_no in PREFERRED.items():
        hit = next((p for p in ports if serial_no and serial_no in p), None)
        if hit:
            plan[side] = hit
    rest = [p for p in ports if p not in plan.values()]
    for side in MODULES:
        if side not in plan and rest:
            plan[side] = rest.pop(0)
    out = {}
    for side in MODULES:
        port = plan.get(side)
        if not port:
            out[side] = "no adapter found"
            continue
        try:
            MODULES[side] = Module(side, port, set_line)
            out[side] = port
        except Exception as ex:          # report per side, keep going
            out[side] = f"{port}: {ex}"
    return {"ports": ports, "result": out}


def mod(side):
    m = MODULES.get(side)
    if m is None:
        raise RuntimeError(f"module {side} is not connected")
    return m


def list_ports():
    return sorted(glob.glob("/dev/cu.usbserial*") + glob.glob("/dev/cu.usbmodem*")
                  + glob.glob("/dev/ttyUSB*") + glob.glob("/dev/ttyACM*"))


def link_test(src, dst, count):
    a, b = mod(src), mod(dst)
    results = []
    for i in range(count):
        token = f"PING{i + 1:02d}-{int(time.time() * 1000) % 100000:05d}"
        mark = _seq
        t0 = time.time()
        a.send(token.encode())
        got = None
        while time.time() - t0 < 6:
            if token.encode() in b.rx_since(mark):
                got = round((time.time() - t0) * 1000)
                break
            time.sleep(0.02)
        results.append({"token": token, "ok": got is not None, "latency_ms": got})
        time.sleep(0.3)
    ok = sum(r["ok"] for r in results)
    lat = [r["latency_ms"] for r in results if r["ok"]]
    summary = f"{src}->{dst}: {ok}/{count} received" + (
        f", latency {min(lat)}-{max(lat)} ms" if lat else "")
    a._add("sys", "link test " + summary)
    return {"results": results, "summary": summary}


def sync(src, dst):
    """Copy the RF settings (and network/key) of src onto dst."""
    a, b = mod(src), mod(dst)
    s = a.with_config(a.read_params)
    keys = ("channel", "band", "rate", "power", "net_id", "mesh", "aes", "key")
    return b.with_config(lambda: b.write_params({k: s[k] for k in keys}))


# ---------------------------------------------------------------------- http
class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _json(self, obj, code=200):
        body = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        path = urlparse(self.path).path
        if path in ("/", "/index.html"):
            with open(os.path.join(HERE, "lora_gui.html"), "rb") as f:
                body = f.read()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        elif path == "/api/state":
            self._json({"ports": list_ports(),
                        "modules": {s: (m.state() if m else None)
                                    for s, m in MODULES.items()}})
        else:
            self._json({"error": "not found"}, 404)

    def do_POST(self):
        path = urlparse(self.path).path
        n = int(self.headers.get("Content-Length") or 0)
        try:
            req = json.loads(self.rfile.read(n) or b"{}")
            self._json(self.route(path, req))
        except Exception as ex:          # report every failure to the UI
            self._json({"error": str(ex)}, 400)

    def route(self, path, r):
        side = r.get("side")
        if path == "/api/connect":
            if side not in MODULES:
                raise ValueError("side must be A or B")
            other = [m for s, m in MODULES.items() if s != side and m]
            if any(m.path == r["port"] for m in other):
                raise RuntimeError(f"{r['port']} is already used by the other side")
            if MODULES[side]:
                MODULES[side].close()
            MODULES[side] = Module(side, r["port"], r.get("set_line", "none"))
            return {"ok": True}
        if path == "/api/reset":
            return reset_all(r.get("set_line", "rts"))
        if path == "/api/disconnect":
            if MODULES.get(side):
                MODULES[side].close()
                MODULES[side] = None
            return {"ok": True}
        if path == "/api/mode":
            mod(side).set_mode(r["mode"])
            return {"ok": True, "version": mod(side).version}
        if path == "/api/read":
            m = mod(side)
            v, p = m.with_config(lambda: (m.read_version(), m.read_params()))
            return {"version": v, "params": p, "info": describe(p)}
        if path in ("/api/write", "/api/save"):
            m = mod(side)
            p = m.with_config(lambda: m.write_params(r["params"]))
            return {"params": p, "info": describe(p)}
        if path == "/api/rssi":
            m = mod(side)
            return {"rssi": m.with_config(m.read_rssi)}
        if path == "/api/send":
            data = (bytes.fromhex(r["text"].replace(" ", "")) if r.get("hex")
                    else r["text"].encode())
            mod(side).send(data)
            return {"ok": True}
        if path == "/api/cw":
            m = mod(side)
            if r.get("on"):
                m.start_cw(r.get("bytes", MAX_PAYLOAD))
            else:
                m.stop_cw()
            return {"cw": m.cw}
        if path == "/api/linktest":
            return link_test(r["src"], r["dst"], max(1, min(20, int(r.get("count", 5)))))
        if path == "/api/sync":
            p = sync(r["src"], r["dst"])
            return {"params": p, "info": describe(p)}
        raise ValueError(f"unknown endpoint {path}")


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[1])
    ap.add_argument("--port", type=int, default=PORT)
    ap.add_argument("--no-browser", action="store_true")
    ap.add_argument("--host", default="127.0.0.1",
                    help="bind address; 0.0.0.0 to open the GUI from another computer")
    ap.add_argument("--a", default=PREFERRED["A"], help="adapter serial for side A")
    ap.add_argument("--b", default=PREFERRED["B"], help="adapter serial for side B")
    ap.add_argument("--no-autoconnect", action="store_true",
                    help="don't connect adapters on start-up")
    a = ap.parse_args()
    PREFERRED.update(A=a.a, B=a.b)
    if not a.no_autoconnect:
        print("auto-connect:", reset_all()["result"])
    srv = ThreadingHTTPServer((a.host, a.port), Handler)
    url = f"http://localhost:{a.port}"
    print(f"LoRa611Pro GUI on {url}  (Ctrl+C to quit)")
    if a.host not in ("127.0.0.1", "localhost"):
        print(f"  listening on {a.host}:{a.port}: open http://<this-machine-ip>:{a.port} from the LAN")
    if not a.no_browser:
        threading.Timer(0.5, webbrowser.open, args=(url,)).start()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        for m in MODULES.values():
            if m:
                m.close()


if __name__ == "__main__":
    main()
