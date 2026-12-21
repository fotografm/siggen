# siggen — remote-controlled HackRF RF signal generator

A small, low-power, general-purpose RF signal generator built from a **HackRF One** and
**GNU Radio**, running headless on a Linux computer (bare metal, or a container or VM). You control it from a browser page or
script it over XML-RPC.

- **Modes:** plain carrier, NBFM ±2.5 kHz, NBFM ±5 kHz, USB, LSB
- **Frequency:** 1 MHz – 6 GHz, typed in MHz, with a **reference correction in ppm**
- **Power:** dB below maximum in steps from 0 to −80 dB, plus an **RF amp +14 dB** on/off button
  (uncalibrated)
- **Modulation:** an **800 Hz test tone**, the **browser microphone** (over HTTPS), or both
- **Mic speech processor:** high-pass, pre-emphasis, drive, hard clipper and splatter filter,
  like an analogue NBFM comms transmitter
- **PTT:** the top status bar is the PTT button: green when idle, red while transmitting. A
  **PTT LOCK** section sits at its right-hand end. Transmissions time out after 10 minutes.
- **XML-RPC** on port 8080 for scripting

> ⚠ A HackRF has **no output filter**: harmonics are only about 15–25 dB down, and output is
> poor below about 10 MHz. For clean test signals use a low-pass filter and/or an attenuator,
> and a dummy load whenever you aren't deliberately radiating. Transmit only where you are
> licensed to.
>
> ⚠ **There is no authentication.** Anyone who can reach ports 80/443/8080 can key the
> transmitter. Keep it on a trusted LAN.

![The siggen control page in dark mode, idle, in NBFM ±5 kHz on 446.00625 MHz](docs/screenshot-dark.png)

**Note the "Ref. corr." field (11.2 ppm here).** A HackRF's internal crystal reference is not
exact, so its output is off frequency until you correct it. This unit transmitted **5 kHz low at
446.18 MHz**, which is **+11.2 ppm**. Entering that figure brings the output to within about
±0.5 Hz of the set frequency across the range; the page shows the equivalent correction in Hz
(+4995 Hz at 446 MHz). Measure your own HackRF against a trusted receiver and enter its ppm. See
[Reference correction (ppm)](#reference-correction-ppm).

## Files

| File | Purpose |
|---|---|
| `siggen.py` | Everything: GNU Radio flowgraph, controller, aiohttp web/WebSocket server, XML-RPC server |
| `index.html` | The control page (served by `siggen.py`) |
| `siggen.service` | systemd unit (runs as user `siggen` with `CAP_NET_BIND_SERVICE`) |
| `install.sh` | Installs the packages, user, self-signed certificate and service on Debian 13 |

## Where it runs

siggen is plain Python and GNU Radio, so it runs on any Linux computer that has those packages.
It doesn't need Proxmox or a container.

| System | Status |
|---|---|
| **Debian 13 (trixie)**, x86-64, in an unprivileged Proxmox LXC | **Tested**: this is what the author runs |
| Debian 13, bare-metal PC or laptop | Should work, the same packages. Not tested |
| Debian 12, Ubuntu 24.04 or newer, Linux Mint 22 or newer | Should work: all ship GNU Radio 3.10 with gr-soapy and the packages `install.sh` uses. Not tested |
| Raspberry Pi 4/5 with 64-bit Raspberry Pi OS (Debian-based) | Probably works, but not tested. At 2 Msps it used about 18 % of one x86 core; the 8 Msps used now for low latency needs more and hasn't been re-measured. If a Pi struggles, use 2 Msps (`INTERP = 50`) and accept more delay |
| Other Linux (Fedora, Arch …) | The program should run, but `install.sh` uses `apt`. Install GNU Radio 3.10, SoapySDR + its HackRF module, aiohttp and numpy yourself |
| Windows, macOS | **Not tested and not supported.** The author runs a Windows-free environment |

What it needs:

- **GNU Radio 3.10** with **gr-soapy**, which is included in the Debian/Ubuntu `gnuradio`
  package. Plus **SoapySDR's HackRF module**.
- **Python 3** with `aiohttp` and `numpy`.
- **systemd** to run it as a service. You can also run it by hand; see below.
- A **HackRF One**. Any computer with a free USB 2 or USB 3 port will do.
- **Ports 80, 443 and 8080 free.** On a desktop that already runs a web server, those ports
  will clash; change `HTTP_PORT`, `HTTPS_PORT` and `XMLRPC_PORT` at the top of `siggen.py`.

## Install

### A. Bare-metal Linux (Debian, Ubuntu, Mint, Raspberry Pi OS)

Plug in the HackRF, copy or clone this repository, and from inside it run:

```
sudo sh install.sh
```

This:

- runs `apt-get update`, then installs `gnuradio`, `soapysdr0.8-module-hackrf`, `python3-soapysdr`, `hackrf`,
  `python3-aiohttp`, `python3-numpy` and `openssl` (no recommends);
- creates a system user `siggen` and adds it to the `plugdev` group. The `hackrf` package's
  udev rule gives that group access to the HackRF;
- installs the program in `/opt/siggen`;
- makes a self-signed certificate in `/etc/siggen/` for the computer's first IP address
  (`hostname -I`);
- enables and starts `siggen.service`.

Running it again upgrades in place; the certificate is kept.

**After the first install, unplug and replug the HackRF**, so the new udev rule applies to it.
Then check with `hackrf_info` and `systemctl status siggen`.

**To try it without installing a service**, install the packages above and run
`sudo python3 siggen.py` from the repository folder. Root is needed for ports 80/443, and the
settings file goes to `/var/lib/siggen/`. Without the certificate in `/etc/siggen/` there is no HTTPS, so no mic;
the tone, XML-RPC and everything else still work.

### B. Proxmox LXC container (what the author uses)

An **unprivileged LXC** is enough. A VM would also work, but USB passthrough to a VM adds
latency, and a dedicated USB controller is overkill for a HackRF.

```
pct create 190 local:vztmpl/debian-13-standard_13.6-1_amd64.tar.zst --hostname siggen \
  --cores 2 --memory 2048 --swap 512 --rootfs local:8 --unprivileged 1 --features nesting=1 \
  --net0 name=eth0,bridge=vmbr0,ip=<ip>/24,gw=<gateway>,type=veth --onboot 1
```

Give the container the USB bus. Add to `/etc/pve/lxc/<id>.conf`:

```
lxc.cgroup2.devices.allow: c 189:* rwm
lxc.mount.entry: /dev/bus/usb dev/bus/usb none bind,optional,create=dir
```

Inside the container the device nodes keep the **host's** owner and group, which the
container's users can't use. So on the **host** add `/etc/udev/rules.d/99-hackrf-lxc.rules`:

```
SUBSYSTEM=="usb", ATTR{idVendor}=="1d50", ATTR{idProduct}=="6089", MODE="0666"
```

Then `udevadm control --reload && udevadm trigger` and replug the HackRF. Inside the container,
`hackrf_info` (from the `hackrf` package) should list it. Then run `sh install.sh` as root
inside the container, as in A.

**Gotcha:** the container sees the *whole* USB bus. If any other guest is also bound to the
HackRF (a USB passthrough line in a VM, or the same bind lines in another CT), the two will
fight over it. Remove the other binding first.

### Pick your HackRF by serial

`siggen.py` opens the HackRF whose serial is in `SIGGEN_SERIAL`; the default in the code is
the author's. Find yours with `hackrf_info` and set it with `sudo systemctl edit siggen`:

```
[Service]
Environment=SIGGEN_SERIAL=0000000000000000xxxxxxxxxxxxxxxx
```

Use the **full** serial: several HackRFs can share the same short form.

Other environment settings: `SIGGEN_TX_TIMEOUT` (seconds, default 600).

## Use

- **http://\<ip\>/**: control page.
- **https://\<ip\>/**: the same page; needed for the **microphone**. Browsers only allow mic
  access on a secure page. Accept the self-signed certificate warning once per device.
- **XML-RPC on :8080**:

```python
import xmlrpc.client
s = xmlrpc.client.ServerProxy("http://<ip>:8080")
s.set_freq(446_006_250); s.set_mode("NBFM2.5"); s.set_power(-30); s.set_amp(False)
s.set_tone(True); s.set_clip(12); s.set_ppm(11.2)
s.set_ptt(True); s.set_ptt(False)
print(s.get_status())
```

The other calls are `get_modes()` and `get_power_steps()`. Modes are `CARRIER`, `NBFM2.5`,
`NBFM5`, `USB` and `LSB`. Power must be one of the steps (0, −3 … −45, −47, −50, −55 … −80).
Clip drive must be one of 0, 6, 12, 18, 24 or 30. Invalid values raise a fault.

Settings are saved in `/var/lib/siggen/state.json` and survive a restart. **PTT always starts
off.**

**Carrier mode is unmodulated**: the tone and mic do nothing in it, and the page greys them
out with a note. To hear the tone or your voice, pick NBFM, USB or LSB.

## How it works

```
 tone 800 Hz ───────────────────────────────────────┐
                                                    + ─ limit ─ 2.9 kHz LPF ─┬─ NBFM ±2.5 ─┐
 mic ─ FIFO ─ 300 Hz HPF ─┬─ pre-emph ─ drive ─ clip ┘                        └─ NBFM ±5 ───┤
                          │                                                                 ├─ mode select ─ ×200 interp ─ −200 kHz shift ─ level ─ HackRF
                          └─ drive ─ clip ─ + tone ─ limit ─ 2.9 kHz LPF ──┬─ USB ──────────┤
                                                                           └─ LSB ──────────┤
 constant ──────────────────────────────────────────────────────────────── CARRIER ─────────┘
```

- Audio runs at **40 kHz**, is interpolated ×200 to **8.0 Msps**, and the HackRF baseband filter
  is 1.75 MHz. The high rate is for **latency**, not for bandwidth: see [Mic latency](#mic-latency-from-15-s-to-02-s).
- The SoapyHackRF TX stream is opened with **`buffers=4`** (its default is 15).
- **All modulators run all the time**; per-mode gains of 0 or 1 pick one. That way a mode change
  while transmitting is instant and glitch-free.
- **PTT starts and stops the flowgraph.** When idle the HackRF isn't transmitting at all, so
  there's no LO leakage.
- **NBFM:** `frequency_modulator_fc` at ±2.5 kHz or ±5 kHz peak deviation.
- **SSB:** a complex band-pass filter (`firdes.complex_band_pass`, 300–2700 Hz, or −2700 to
  −300 Hz for LSB) turns the real audio into a single sideband directly. No Hilbert/phasing
  network is needed.
- **Offset tuning:** the HackRF LO is set **200 kHz above** the wanted frequency and the signal
  is shifted down 200 kHz in software. The LO leakage spur (the HackRF's carrier feed-through)
  therefore sits 200 kHz away from your signal instead of on top of it. This matters most for
  SSB carrier suppression and for a "clean" carrier.

### Reference correction (ppm)

The HackRF's internal crystal is not exact. On the author's unit the output was **5 kHz low at
446.18 MHz = +11.2 ppm**. The correction is in **ppm, not Hz**, because the error scales with
frequency.

The sample clock comes from the same crystal, so the software shift is off by the same
fraction. The commanded LO is therefore

```
lo = f / (1 − ppm·1e-6) + 200 kHz
```

which puts the output within about ±0.5 Hz of the setting from 1 MHz to 1.5 GHz. Measure your
own unit against a trusted receiver and enter the ppm on the page ("Ref. corr.", which also
shows the equivalent Hz) or with `set_ppm()`. A crystal drifts with temperature, so re-check
after warm-up if it matters.

### Power

The dropdown is **dB below maximum, uncalibrated**:

- **0 to −47 dB** sets the HackRF TX VGA (47 to 0 dB, in 1 dB steps in hardware).
- **−50 to −80 dB** leaves the VGA at 0 and scales the baseband down digitally.
- **RF amp** adds the HackRF's +14 dB amplifier.

Every change applies **live, while transmitting**, in about 20 ms. The info line under the
controls shows the VGA and amp gain **read back from the HackRF**, so you can see that a change
really reached the radio. For real dBm, measure each step and make a table.

## Transmit mic audio processing

The first version sent the browser mic straight into the FM modulator. On air it sounded
**quiet, muffled and "rounded"** next to real PMR radios, which are toppy and compressed. Two
things were missing, and both are standard in an analogue NBFM comms transmitter:

1. **Pre-emphasis.** Every NBFM receiver applies **de-emphasis**, a treble cut of 6 dB per
   octave, because it expects the transmitter to have boosted the treble by the same amount.
   Without pre-emphasis at the transmitter, the receiver's de-emphasis leaves the audio dull and
   muffled.
2. **Deviation / compression.** Speech has a high peak-to-average ratio. Scaled so that the
   peaks don't over-deviate, the average deviation was only about 30 % of the maximum, which
   sounds quiet. Real comms transmitters drive a **speech clipper** hard. That limits the peaks
   and lifts the average level, and is where the "compressed" PMR sound comes from.

The mic chain is now:

| Stage | What | Why |
|---|---|---|
| **300 Hz high-pass** (FIR) | removes rumble, handling noise and boominess | comms audio is 300–3000 Hz; low frequencies waste deviation |
| **Pre-emphasis 750 µs** (`analog.fm_preemph`) | +6 dB/octave, normalised to unity gain at 1 kHz | matches the receiver's de-emphasis. **FM modes only**: SSB receivers don't de-emphasise |
| **Drive** ("Mic clip": 0/6/12/18/24/30 dB, default 12) | gain into the clipper | sets how hard the clipper works, i.e. how compressed and loud it sounds |
| **Hard clipper** (`analog.rail_ff` ±1) | clips the peaks flat | raises the average deviation; adds harmonics |
| **+ tone, limit** (`rail_ff` ±1) | adds the 800 Hz tone, then limits the sum | tone + mic together can never over-deviate |
| **2.9 kHz low-pass** (FIR) | removes the clipping harmonics above the speech band | without it, clipping **splatters** into the adjacent channel |

Design choices:

- **The tone bypasses the processor**, so its deviation stays known: half of full deviation,
  i.e. ±1.25 kHz in the ±2.5 kHz mode and ±2.5 kHz in the ±5 kHz mode. It is still handy as a
  calibration reference.
- **The splatter filter comes after the clipper**, not before. A low-pass in front of a clipper
  does nothing about the harmonics the clipper itself creates.
- **SSB gets HPF → drive → clip → LPF without pre-emphasis.** The SSB band-pass afterwards
  limits the bandwidth anyway.
- The browser mic is requested with `echoCancellation: false` and `noiseSuppression: false`.
  Both mangle speech in ways that sound bad on air. `autoGainControl` is left **on** to even out
  mic levels between devices; the clipper does the rest.

Offline measurements with synthetic speech-like noise, NBFM ±2.5 kHz, adjacent 12.5 kHz channel:

| Drive | Peak dev | RMS dev | Adjacent-channel power |
|---|---|---|---|
| 0 dB | 546 Hz | 140 Hz | −94 dB |
| +6 dB | 952 Hz | 241 Hz | −81 dB |
| +12 dB | 1330 Hz | 359 Hz | −70 dB |
| +18 dB | 1688 Hz | 453 Hz | −63 dB |
| +24 dB | 1851 Hz | 514 Hz | −60 dB |

The pre-emphasis measured −14.9 dB at 300 Hz, 0 dB at 1 kHz and +5.9 dB at 2 kHz, as intended.
On air the result compares well with commercial PMR446 radios at +12 to +18 dB drive. For PMR446
(12.5 kHz channels) use **NBFM ±2.5 kHz**: ±5 kHz sounds louder but over-deviates and distorts
on a PMR receiver.

### Mic latency: from 1.5 s to 0.2 s

The first working build had **1–1.5 s of delay from mic to RF**, far too much for talking
over a receiver. Oddly, the 800 Hz tone sounded instant. That was the clue:

- **The tone starts with the flowgraph** when you press PTT, so it goes out through empty
  buffers.
- **Mic audio arrives later** and queues behind whatever is already in the transmit buffers. So
  it gets the full buffer delay.

The network wasn't the problem: a 20 ms WebSocket chunk on a LAN takes a few milliseconds.

**Where the delay was, largest first:**

| Buffer | Before | Fix | After |
|---|---|---|---|
| **SoapyHackRF TX ring** | 15 × 256 KiB = **~1 s** at 2 Msps | open the stream with `buffers=4` (`TX_BUFFERS` in `siggen.py`) | 4 × 16 ms = **~65 ms** at 8 Msps |
| **libhackrf USB transfers** | 4 × 256 KiB = **~0.26 s** at 2 Msps (fixed in the library) | run at **8 Msps** instead of 2 Msps | 4 × 16 ms = **~65 ms** |
| **Mic FIFO** in `siggen.py` | capped at 0.5 s, and **crept up to the cap** | held near **60 ms** (below) | **~60 ms** |
| Browser chunking + GNU Radio blocks | 20 ms chunks; 2048-item block buffers | (unchanged) | a few tens of ms |

**Total now: about 0.15–0.2 s** mic to RF, about what a VoIP call has.

**Why a higher sample rate cuts the delay.** Both HackRF buffer stages are a fixed number of
**bytes**, not a fixed time. One 256 KiB buffer is 131 072 complex samples: 65 ms at 2 Msps,
but only 16 ms at 8 Msps. Running 4× faster makes each buffer 4× shorter in time. The
transmitted signal is the same: the extra rate is just a finer interpolation of the same 40 kHz
audio (`INTERP = 200`). The cost is more CPU and USB traffic: 8 Msps × 2 bytes = 16 MB/s,
well within USB 2. gr-soapy only accepts whole-MHz HackRF rates, so the choices are 2, 4, 8 …
Msps.

**Why the FIFO crept.** The browser's audio clock and the HackRF's sample clock are two
different crystals and never match exactly. A browser running 0.01 % fast adds 4 ms of backlog
per 40 s. With a plain "keep at most 0.5 s" cap, the FIFO slowly filled to the cap and stayed
there, so the delay grew over the first minutes of a transmission. Now `MicFifo`:

- aims for a **60 ms** backlog: enough cushion that network jitter never empties it;
- above **100 ms**, leaves out **one sample in 200** until it is back at 60 ms. That plays the
  audio 0.5 % fast, which is inaudible, and takes about 8 s to bring 100 ms back down to 60 ms;
- above **300 ms** (for example a browser tab that stalled and then sent a burst), drops the
  backlog to 60 ms at once;
- outputs silence if it runs empty, so a late chunk gives a short gap, never a stall.

**Trade-offs and tuning.** All of these are constants at the top of `siggen.py`:

- `TX_BUFFERS`: fewer buffers means less delay but less cushion against a busy CPU. A starved
  HackRF sends gaps, logged as `U` underruns. 4 works on the author's server; go up if you see
  underruns, down to 2–3 only on a quiet, fast machine.
- `INTERP`: 200 for 8 Msps (low delay), or 50 for 2 Msps (about 4× less CPU, but about 4× more
  HackRF buffer delay).
- `MicFifo.TARGET` / `SLACK` / `MAX`: a smaller target means less delay but more dropouts on a
  jittery network, such as Wi-Fi.

### Getting the mic audio there

- The page runs an **AudioWorklet** that resamples the browser's rate (usually 48 kHz) to 40 kHz
  by linear interpolation. It sends 800-sample chunks (20 ms) of Int16 over a WebSocket (`wss://…/mic`).
- The server puts them in an **elastic FIFO held near 60 ms**. A small Python `gr.sync_block`
  reads it, outputting silence when empty. The browser's clock and the HackRF's never match
  exactly. When the FIFO goes over 100 ms, one sample in 200 is left out (0.5 % fast, inaudible)
  until it is back at 60 ms. A backlog over 300 ms (a stalled browser tab) is cut to 60 ms at once.
- Audio blocks use `set_max_output_buffer(2048)` to keep the latency from mic to RF low.
- Linear-interpolation resampling has no anti-alias filter. That's fine for speech: the HPF/LPF
  chain removes anything out of band.

## Lessons learned, pitfalls and gotchas

**Use gr-soapy, not gr-osmosdr, for HackRF transmit.** With gr-osmosdr's hackrf sink, stopping
the flowgraph (`stop()` + `wait()`) **deadlocked** after a transmission. The web page stayed red,
then showed "connection lost", because the stop was holding the controller lock that the status
code needed. The cause was found with `py-spy dump`. With gr-soapy + SoapyHackRF, a stop takes
≤ 0.06 s over 40 test cycles.

**Never let the web loop wait on the radio.**
- `status()` is lock-free.
- Flowgraph start/stop has its own lock, separate from the settings lock.
- The 10-minute TX timeout doesn't depend on either.
- As a safety net, a stop that hangs for more than 4 s makes the process exit
  (`os._exit(3)`). systemd restarts it, and the restart releases the HackRF, so it stops
  transmitting.

**HackRF TX gain names depend on the driver.** In Soapy they are `VGA` (0–47) and `AMP` (0/14);
in osmosdr they are `IF` and `RF`. A wrong name is **silently ignored**. The first build used
`BB`, so the power dropdown did nothing above −47 dB, and it even poked the amp. Always read the
gain back from the device (`get_gain`) and show it.

**gr-soapy accepts only whole-MHz HackRF sample rates.** 2.4 Msps was refused, and the service
crash-looped. 8.0 Msps (40 kHz audio × 200) is used now; 2.0 Msps (× 50) also works.

**Mic latency comes from the buffers behind the mic, not the network.** The first build had
1–1.5 s of delay on the mic while the tone sounded instant. See
[Mic latency](#mic-latency-from-15-s-to-02-s) for the cause and the fix.

**Don't use `fft_filter_fff` with small output buffers.** Its block size needs more items than
a 2048-item max output buffer allows. The flowgraph then **silently stalls** at 0 % CPU: no
error, no output. Use `fir_filter_fff` (the taps here are short anyway).

**"The tone/mic doesn't work" in Carrier mode is by design.** Carrier is unmodulated. The page
now greys out the tone and mic in that mode and says so.

**A frequency error ruins SSB.** With the uncorrected 5 kHz error, an 800 Hz USB tone landed
at about 5.8 kHz audio, outside a receiver's filter, so it was inaudible. Fix the ppm first.

**Browsers need HTTPS for the mic.** `getUserMedia` is blocked on a plain-http page (except
localhost), so the server listens on 443 with a self-signed certificate as well as on 80.

**Momentary PTT is released if the browser disconnects**, so a closed tab or a dropped Wi-Fi
link can't leave the transmitter keyed. A *locked* PTT stays on, and the 10-minute timeout
catches it.

**PTT bar behaviour:**
- **Without lock:** hold the bar to transmit. The page uses `setPointerCapture`, so sliding off
  the bar doesn't leave the transmitter keyed.
- **With lock:** one press starts transmitting and the next stops it.
- **Switching lock off** also stops a locked transmission.
- **Instant feedback:** the bar turns amber ("starting…" / "stopping…") the moment you press,
  before the server confirms.

## Testing without RF

- **Offline modulation test:** `Transmitter(fifo, sink=…)` accepts a stand-in sink, which needs
  `set_frequency` and `set_gain` stubs. The generated baseband can be recorded and demodulated
  to check each mode.
  - NBFM: tone deviation and mic frequency.
  - USB / LSB: tone lands at +800 / −800 Hz.
  - ppm maths: the error is below 0.5 Hz across the range.
- **Browser test:** the page was driven by headless Chromium over the DevTools protocol, with
  `--use-fake-device-for-media-stream --use-fake-ui-for-media-stream --ignore-certificate-errors`.
  It covered hold, release, lock, unlock-stops-TX and mic connect.
- **Stress test:** 40 key-up/unkey cycles with power and amp changes during each transmission,
  checking the gain read back from the HackRF every time.

## Licence

MIT
