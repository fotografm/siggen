#!/usr/bin/env python3
"""siggen - remote controlled HackRF RF signal generator (ct190).

One process: GNU Radio transmitter + web control page (:80 and :443 for the
browser mic) + XML-RPC for scripting (:8080).  Modes: carrier, NBFM 2.5/5 kHz,
USB, LSB.  Modulation audio = local 800 Hz tone and/or browser microphone.

PTT really stops the HackRF (flowgraph stop) so nothing leaks when idle.
HackRF via gr-soapy + SoapyHackRF (gr-osmosdr's hackrf sink could deadlock in
stop(); seen 2026-12-18).  A stop that still hangs > STOP_TIMEOUT_S kills the
process: systemd restarts it and process exit always releases the HackRF.
The HackRF LO is tuned LO_OFFSET above the wanted frequency and the signal is
shifted down in software, so the LO leakage spur lands away from the signal.
"""
import asyncio, json, os, ssl, threading, time, logging
from xmlrpc.server import SimpleXMLRPCServer, SimpleXMLRPCRequestHandler

import numpy as np
from aiohttp import web, WSMsgType
from gnuradio import gr, analog, blocks, filter as grfilter
from gnuradio.filter import firdes
from gnuradio import soapy

# ---------------------------------------------------------------- settings
HACKRF_SERIAL = os.environ.get("SIGGEN_SERIAL", "000000000000000066a062dc252c639f")
AUDIO_RATE = 40_000
INTERP = 200                      # 40 kHz * 200 = 8.0 Msps (gr-soapy wants whole MHz).
                                  # Latency: SoapyHackRF and libhackrf buffers are fixed in BYTES,
                                  # so 4x the rate = 1/4 of the delay (65 -> 16 ms per buffer)
TX_BUFFERS = 4                    # SoapyHackRF TX buffers (default 15 = ~1 s at 2 Msps)
TX_RATE = AUDIO_RATE * INTERP
LO_OFFSET = 200_000               # HackRF tuned this far ABOVE the wanted frequency
FREQ_MIN, FREQ_MAX = 1_000_000, 6_000_000_000
# Reference correction in ppm: positive raises the output.  This HackRF's own
# crystal runs low - measured 5 kHz low at 446.18 MHz = +11.2 ppm needed.
PPM_DEFAULT = 11.2
PPM_LIMIT = 100.0
TONE_HZ = 800
TX_TIMEOUT_S = int(os.environ.get("SIGGEN_TX_TIMEOUT", "600"))
STOP_TIMEOUT_S = 4
STATE_FILE = "/var/lib/siggen/state.json"
CERT, KEY = "/etc/siggen/cert.pem", "/etc/siggen/key.pem"
WEB_DIR = os.path.dirname(os.path.abspath(__file__))
HTTP_PORT, HTTPS_PORT, XMLRPC_PORT = 80, 443, 8080
PEAK = 0.7                        # baseband peak amplitude (headroom for the DAC)

MODES = ["CARRIER", "NBFM2.5", "NBFM5", "USB", "LSB"]
# Power steps, dB relative to maximum.  0 .. -47 use the HackRF TX VGA
# (1 dB steps in hardware); below that the VGA sits at 0 and the baseband
# is attenuated digitally.  Uncalibrated - a dBm table can be added later.
POWER_STEPS = list(range(0, -46, -3)) + [-47] + list(range(-50, -81, -5))
# Mic speech processing, like an analogue comms transmitter:
#   300 Hz HPF -> pre-emphasis (FM only) -> drive -> hard clip -> 3 kHz splatter LPF
# CLIP_STEPS = drive in dB into the clipper.  Tone bypasses it (known deviation).
CLIP_STEPS = [0, 6, 12, 18, 24, 30]
CLIP_DEFAULT = 12
PREEMPH_TAU = 750e-6              # 6 dB/octave from ~212 Hz, NBFM comms standard
PREEMPH_NORM = 1 / np.hypot(1, 1000 * 2 * np.pi * PREEMPH_TAU)   # unity at 1 kHz

log = logging.getLogger("siggen")


def power_split(rel_db):
    """relative dB -> (vga_db, digital linear scale)"""
    rel_db = max(-80, min(0, int(rel_db)))
    vga = 47 + rel_db
    if vga >= 0:
        return vga, 1.0
    return 0, 10 ** (vga / 20)


# ---------------------------------------------------------------- mic FIFO
class MicFifo:
    """Elastic buffer between the browser (any clock) and GNU Radio.
    Held near TARGET: the browser's sound card and the HackRF crystal never run at exactly
    the same rate, and a plain cap let the delay creep up to the cap and stay there. Over
    TARGET + SLACK one sample in DROP_EVERY is left out (0.5 % fast: inaudible) until back
    at TARGET; a backlog over MAX (a stalled browser tab) is cut at once."""
    TARGET = AUDIO_RATE * 60 // 1000       # 60 ms
    SLACK = AUDIO_RATE * 40 // 1000        # start catching up at 100 ms
    MAX = AUDIO_RATE * 300 // 1000         # 300 ms
    DROP_EVERY = 200

    def __init__(self):
        self.lock = threading.Lock()
        self.buf = np.zeros(0, dtype=np.float32)
        self.last_rx = 0.0
        self.catchup = False

    def push(self, samples):
        with self.lock:
            self.buf = np.concatenate((self.buf, samples))
            if len(self.buf) > self.MAX:
                self.buf = self.buf[-self.TARGET:]
            self.last_rx = time.monotonic()

    def pull(self, n):
        with self.lock:
            have = len(self.buf)
            if have > self.TARGET + self.SLACK:
                self.catchup = True
            elif have <= self.TARGET:
                self.catchup = False
            k = min(n // self.DROP_EVERY + 1, max(0, have - self.TARGET)) if self.catchup else 0
            out = self.buf[:n + k]
            self.buf = self.buf[len(out):]
        if k and len(out) > n:
            out = np.delete(out, np.linspace(0, len(out) - 1, len(out) - n).astype(int))
        if len(out) < n:
            out = np.concatenate((out, np.zeros(n - len(out), dtype=np.float32)))
        return out

    def clear(self):
        with self.lock:
            self.buf = np.zeros(0, dtype=np.float32)
            self.catchup = False


class MicSource(gr.sync_block):
    def __init__(self, fifo):
        gr.sync_block.__init__(self, name="mic_source", in_sig=None, out_sig=[np.float32])
        self.fifo = fifo

    def work(self, input_items, output_items):
        out = output_items[0]
        n = min(len(out), 960)      # 20 ms chunks keep latency low
        out[:n] = self.fifo.pull(n)
        return n


# ---------------------------------------------------------------- flowgraph
def lo_for(freq, ppm):
    """Commanded HackRF LO so the corrected output lands on freq.
    The sample clock shares the same crystal, so the software shift scales too:
    out = (lo - LO_OFFSET) * (1 + err),  err = -ppm/1e6."""
    return int(round(freq / (1 - ppm * 1e-6) + LO_OFFSET))


class Transmitter(gr.top_block):
    def __init__(self, fifo, sink=None):
        gr.top_block.__init__(self, "siggen")

        # --- audio.  Tone: flat, fixed level.  Mic: speech processor (see CLIP_STEPS).
        self.tone = analog.sig_source_f(AUDIO_RATE, analog.GR_COS_WAVE, TONE_HZ, 0.5, 0)
        self.tone_gain = blocks.multiply_const_ff(0.0)
        self.mic = MicSource(fifo)
        self.mic_hpf = grfilter.fir_filter_fff(1, firdes.high_pass(1.0, AUDIO_RATE, 300, 200))
        self.connect(self.tone, self.tone_gain)
        self.connect(self.mic, self.mic_hpf)
        self.preemph = analog.fm_preemph(AUDIO_RATE, tau=PREEMPH_TAU)
        self.preemph_norm = blocks.multiply_const_ff(PREEMPH_NORM)
        self.connect(self.mic_hpf, self.preemph, self.preemph_norm)
        self.drive = {}
        self.audio_out = {}
        audio_blocks = [self.tone, self.mic, self.tone_gain, self.mic_hpf, self.preemph_norm]
        for path, src in (("fm", self.preemph_norm), ("ssb", self.mic_hpf)):
            drive = blocks.multiply_const_ff(1.0)
            clipper = analog.rail_ff(-1.0, 1.0)          # the speech clipper
            add = blocks.add_ff()
            limit = analog.rail_ff(-1.0, 1.0)            # tone + mic never over-deviates
            splatter = grfilter.fir_filter_fff(1, firdes.low_pass(1.0, AUDIO_RATE, 2900, 500))
            self.connect(src, drive, clipper, (add, 0))
            self.connect(self.tone_gain, (add, 1))
            self.connect(add, limit, splatter)
            self.drive[path] = drive
            self.audio_out[path] = splatter
            audio_blocks += [drive, clipper, add, limit, splatter]

        # --- modulators (all run; a gain of 0/1 picks the active one)
        self.carrier = analog.sig_source_c(AUDIO_RATE, analog.GR_CONST_WAVE, 0, PEAK, 0)
        self.fm25 = analog.frequency_modulator_fc(2 * np.pi * 2500 / AUDIO_RATE)
        self.fm5 = analog.frequency_modulator_fc(2 * np.pi * 5000 / AUDIO_RATE)
        # real -> complex band pass keeps one sideband only = SSB.
        # A full-scale tone comes out at half amplitude, hence the 2x.
        self.usb = grfilter.fir_filter_fcc(1, firdes.complex_band_pass(
            2 * PEAK, AUDIO_RATE, 300, 2700, 200))
        self.lsb = grfilter.fir_filter_fcc(1, firdes.complex_band_pass(
            2 * PEAK, AUDIO_RATE, -2700, -300, 200))
        self.fm25_g = blocks.multiply_const_cc(PEAK)
        self.fm5_g = blocks.multiply_const_cc(PEAK)
        for b in (self.fm25, self.fm5):
            self.connect(self.audio_out["fm"], b)
        for b in (self.usb, self.lsb):
            self.connect(self.audio_out["ssb"], b)
        self.connect(self.fm25, self.fm25_g)
        self.connect(self.fm5, self.fm5_g)

        self.sel = {}
        self.mod_sum = blocks.add_cc()
        for i, (name, blk) in enumerate([("CARRIER", self.carrier), ("NBFM2.5", self.fm25_g),
                                         ("NBFM5", self.fm5_g), ("USB", self.usb),
                                         ("LSB", self.lsb)]):
            g = blocks.multiply_const_cc(0)
            self.sel[name] = g
            self.connect(blk, g, (self.mod_sum, i))

        # --- up to TX rate, shift down by LO_OFFSET, level, HackRF
        self.interp = grfilter.rational_resampler_ccc(INTERP, 1)
        self.shift = analog.sig_source_c(TX_RATE, analog.GR_COS_WAVE, -LO_OFFSET, 1.0, 0)
        self.mix = blocks.multiply_cc()
        self.level = blocks.multiply_const_cc(1.0)
        if sink is None:
            sink = soapy.sink(f"driver=hackrf,serial={HACKRF_SERIAL}", "fc32", 1,
                              "", f"buffers={TX_BUFFERS}", [""], [""])
            sink.set_sample_rate(0, TX_RATE)
            sink.set_bandwidth(0, 1_750_000)
        self.sink = sink
        self.connect(self.mod_sum, self.interp, (self.mix, 0))
        self.connect(self.shift, (self.mix, 1))
        self.connect(self.mix, self.level, self.sink)

        # keep the audio-rate buffers short so the mic is not delayed
        for b in audio_blocks + [self.carrier]:
            b.set_max_output_buffer(2048)

    # setters are safe while running
    def apply(self, st):
        for name, g in self.sel.items():
            g.set_k(1.0 if name == st["mode"] else 0.0)
        self.tone_gain.set_k(1.0 if st["tone"] else 0.0)
        for d in self.drive.values():
            d.set_k(10 ** (st["clip"] / 20))
        self.sink.set_frequency(0, lo_for(st["freq"], st["ppm"]))
        vga, scale = power_split(st["power"])
        self.sink.set_gain(0, "VGA", vga)                     # TX VGA 0..47 dB
        self.sink.set_gain(0, "AMP", 14 if st["amp"] else 0)  # TX amp on/off
        self.level.set_k(scale)


# ---------------------------------------------------------------- controller
class Controller:
    def __init__(self):
        self.lock = threading.RLock()       # settings only - held briefly
        self.ptt_lock = threading.Lock()    # serialises flowgraph start/stop
        self.fifo = MicFifo()
        self.st = {"freq": 145_500_000, "mode": "CARRIER", "power": -47,
                   "amp": False, "tone": False, "ppm": PPM_DEFAULT,
                   "clip": CLIP_DEFAULT}
        self._load()
        self.ptt = False
        self.ptt_since = None
        self.tx = Transmitter(self.fifo)
        self.tx.apply(self.st)
        self.listeners = []          # callables run after every change
        self.mic_clients = 0
        self.error = ""

    def _load(self):
        try:
            with open(STATE_FILE) as f:
                saved = json.load(f)
            for k in self.st:
                if k in saved:
                    self.st[k] = saved[k]
            self._validate()
        except FileNotFoundError:
            pass
        except Exception as e:
            log.warning("state file ignored: %s", e)

    def _save(self):
        os.makedirs(os.path.dirname(STATE_FILE), exist_ok=True)
        tmp = STATE_FILE + ".tmp"
        with open(tmp, "w") as f:
            json.dump(self.st, f)
        os.replace(tmp, STATE_FILE)

    def _validate(self):
        s = self.st
        s["freq"] = int(s["freq"])
        if not FREQ_MIN <= s["freq"] <= FREQ_MAX:
            raise ValueError(f"frequency must be {FREQ_MIN/1e6:g}-{FREQ_MAX/1e6:g} MHz")
        if s["mode"] not in MODES:
            raise ValueError(f"mode must be one of {MODES}")
        s["power"] = int(s["power"])
        if s["power"] not in POWER_STEPS:
            raise ValueError(f"power must be one of {POWER_STEPS}")
        s["amp"] = bool(s["amp"])
        s["tone"] = bool(s["tone"])
        s["clip"] = int(s["clip"])
        if s["clip"] not in CLIP_STEPS:
            raise ValueError(f"clip drive must be one of {CLIP_STEPS}")
        s["ppm"] = round(float(s["ppm"]), 2)
        if abs(s["ppm"]) > PPM_LIMIT:
            raise ValueError(f"correction must be within +/-{PPM_LIMIT:g} ppm")

    def status(self):
        # deliberately lock-free: the web loop must never wait on the radio
        d = dict(self.st)
        d["ptt"] = self.ptt
        since = self.ptt_since
        d["tx_seconds"] = int(time.monotonic() - since) if (self.ptt and since) else 0
        d["tx_timeout"] = TX_TIMEOUT_S
        d["mic_clients"] = self.mic_clients
        d["mic_live"] = time.monotonic() - self.fifo.last_rx < 1.0
        d["lo_hz"] = lo_for(self.st["freq"], self.st["ppm"])
        d["corr_hz"] = round(self.st["freq"] * self.st["ppm"] * 1e-6)
        d["modulated"] = self.st["mode"] != "CARRIER"
        d["vga_db"], _ = power_split(self.st["power"])
        try:                          # what the radio reports, not what we asked for
            d["hw_vga"] = self.tx.sink.get_gain(0, "VGA")
            d["hw_amp"] = self.tx.sink.get_gain(0, "AMP")
        except Exception:
            d["hw_vga"] = d["hw_amp"] = None
        d["error"] = self.error
        return d

    def _changed(self):
        for cb in list(self.listeners):
            try:
                cb()
            except Exception:
                pass

    def set(self, **kw):
        with self.lock:
            old = dict(self.st)
            self.st.update({k: v for k, v in kw.items() if k in self.st})
            try:
                self._validate()
            except Exception:
                self.st = old
                raise
            self.tx.apply(self.st)
            self._save()
            log.info("set %s", {k: self.st[k] for k in kw if k in self.st})
        self._changed()
        return self.status()

    def _stop_flowgraph(self):
        done = threading.Event()
        def run():
            self.tx.stop()
            self.tx.wait()
            done.set()
        threading.Thread(target=run, daemon=True, name="tx-stop").start()
        if not done.wait(STOP_TIMEOUT_S):
            log.critical("flowgraph stop hung > %d s - exiting so systemd restarts "
                         "and the HackRF is released", STOP_TIMEOUT_S)
            logging.shutdown()
            os._exit(3)

    def set_ptt(self, on):
        on = bool(on)
        with self.ptt_lock:
            if on == self.ptt:
                return self.status()
            if on:
                self.fifo.clear()
                with self.lock:
                    self.tx.apply(self.st)
                try:
                    self.tx.start()
                except Exception as e:
                    self.error = f"TX start failed: {e}"
                    log.error(self.error)
                    raise
                self.error = ""
                self.ptt, self.ptt_since = True, time.monotonic()
                log.info("PTT ON  %.6f MHz %s %d dB amp=%s tone=%s",
                         self.st["freq"] / 1e6, self.st["mode"], self.st["power"],
                         self.st["amp"], self.st["tone"])
            else:
                t0 = time.monotonic()
                self._stop_flowgraph()
                self.ptt, self.ptt_since = False, None
                log.info("PTT OFF (stop took %.2f s)", time.monotonic() - t0)
        self._changed()
        return self.status()

    def check_timeout(self):
        since = self.ptt_since
        expired = self.ptt and since is not None and time.monotonic() - since > TX_TIMEOUT_S
        if expired:
            log.warning("TX timeout (%d s) - PTT released", TX_TIMEOUT_S)
            self.set_ptt(False)
            self.error = f"TX timeout after {TX_TIMEOUT_S} s - PTT released"
            self._changed()


# ---------------------------------------------------------------- XML-RPC
class RpcApi:
    """Scripting interface.  Frequencies in Hz, power in dB relative to max."""
    def __init__(self, c):
        self.c = c
    def get_status(self): return self.c.status()
    def get_modes(self): return MODES
    def get_power_steps(self): return POWER_STEPS
    def set_freq(self, hz): return self.c.set(freq=int(hz))
    def set_mode(self, mode): return self.c.set(mode=str(mode).upper())
    def set_power(self, db): return self.c.set(power=int(db))
    def set_amp(self, on): return self.c.set(amp=bool(on))
    def set_tone(self, on): return self.c.set(tone=bool(on))
    def set_ptt(self, on): return self.c.set_ptt(bool(on))
    def set_ppm(self, ppm): return self.c.set(ppm=float(ppm))
    def set_clip(self, db): return self.c.set(clip=int(db))


def start_xmlrpc(c):
    class H(SimpleXMLRPCRequestHandler):
        rpc_paths = ("/", "/RPC2")
        def log_message(self, *a): pass
    srv = SimpleXMLRPCServer(("0.0.0.0", XMLRPC_PORT), requestHandler=H,
                             allow_none=True, logRequests=False)
    srv.register_introspection_functions()
    srv.register_instance(RpcApi(c))
    threading.Thread(target=srv.serve_forever, daemon=True, name="xmlrpc").start()


# ---------------------------------------------------------------- web
def make_app(c, loop):
    clients = set()

    def notify():
        loop.call_soon_threadsafe(lambda: asyncio.ensure_future(broadcast()))

    async def broadcast():
        msg = json.dumps({"type": "status", **c.status()})
        for ws in list(clients):
            try:
                await ws.send_str(msg)
            except Exception:
                clients.discard(ws)

    c.listeners.append(notify)

    async def index(req):
        return web.FileResponse(os.path.join(WEB_DIR, "index.html"),
                                headers={"Cache-Control": "no-cache"})

    async def api_status(req):
        return web.json_response(c.status())

    async def ws_ctl(req):
        ws = web.WebSocketResponse(heartbeat=10)
        await ws.prepare(req)
        clients.add(ws)
        held = False                 # momentary PTT held by this client
        await ws.send_str(json.dumps({"type": "config", "modes": MODES,
                                      "power_steps": POWER_STEPS,
                                      "clip_steps": CLIP_STEPS,
                                      "freq_min": FREQ_MIN, "freq_max": FREQ_MAX,
                                      "tone_hz": TONE_HZ}))
        await ws.send_str(json.dumps({"type": "status", **c.status()}))
        try:
            async for m in ws:
                if m.type != WSMsgType.TEXT:
                    continue
                try:
                    d = json.loads(m.data)
                    cmd = d.get("cmd")
                    if cmd == "set":
                        await loop.run_in_executor(None, lambda: c.set(**d.get("values", {})))
                    elif cmd == "ptt":
                        on = bool(d.get("on"))
                        held = on and d.get("momentary", False)
                        await loop.run_in_executor(None, c.set_ptt, on)
                except Exception as e:
                    await ws.send_str(json.dumps({"type": "error", "msg": str(e)}))
        finally:
            clients.discard(ws)
            if held:                  # page closed / network lost while holding PTT
                log.info("control client gone while holding PTT - releasing")
                await loop.run_in_executor(None, c.set_ptt, False)
        return ws

    async def ws_mic(req):
        ws = web.WebSocketResponse(heartbeat=10, max_msg_size=1 << 20)
        await ws.prepare(req)
        c.mic_clients += 1
        log.info("mic connected from %s", req.remote)
        c._changed()
        try:
            async for m in ws:
                if m.type == WSMsgType.BINARY:
                    pcm = np.frombuffer(m.data, dtype="<i2").astype(np.float32) / 32768.0
                    c.fifo.push(pcm)
        finally:
            c.mic_clients -= 1
            log.info("mic disconnected from %s", req.remote)
            c._changed()
        return ws

    app = web.Application()
    app.router.add_get("/", index)
    app.router.add_get("/api/status", api_status)
    app.router.add_get("/ws", ws_ctl)
    app.router.add_get("/mic", ws_mic)
    return app


async def main():
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    loop = asyncio.get_running_loop()
    c = Controller()
    start_xmlrpc(c)
    app = make_app(c, loop)
    runner = web.AppRunner(app, access_log=None)
    await runner.setup()
    await web.TCPSite(runner, "0.0.0.0", HTTP_PORT).start()
    if os.path.exists(CERT):
        sslctx = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
        sslctx.load_cert_chain(CERT, KEY)
        await web.TCPSite(runner, "0.0.0.0", HTTPS_PORT, ssl_context=sslctx).start()
    log.info("siggen up: http :%d, https :%d, xmlrpc :%d, HackRF %s",
             HTTP_PORT, HTTPS_PORT, XMLRPC_PORT, HACKRF_SERIAL)
    while True:
        await asyncio.sleep(1)
        await loop.run_in_executor(None, c.check_timeout)
        if c.ptt:                     # live TX seconds counter on the pages
            c._changed()


if __name__ == "__main__":
    asyncio.run(main())
