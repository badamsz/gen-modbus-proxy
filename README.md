<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/logo-dark.svg">
    <img src="docs/logo-light.svg" alt="gen-modbus-proxy" width="430">
  </picture>
</p>

# gen-modbus-proxy

A [genmon](https://github.com/jgyates/genmon) add-on that lets genmon and a Generac
cellular (Mobile Link) monitor share the generator controller's single Modbus RTU port.

```
genmon ──── Serial over TCP (127.0.0.1:8899) ───┐
                                                 ├──► genmodbusproxy ──► controller (/dev/serial0)
cellular monitor ── USB/RS-422 (/dev/ttyUSB0) ──┘
```

Both genmon and the cellular monitor are Modbus masters, so they can't share the
controller port directly. This add-on owns the port and runs their requests one at a time,
first come first served, sending each response back to whoever asked. Frames pass through
unchanged, so the cellular monitor sees the real controller. Status reads, log and
file-record reads (function 0x14), and writes from the app (remote start, exercise, time)
all work. Frames with bad CRCs are dropped and the stream resyncs.

Tested with a [Generac Connectivity Cellular Accessory](https://www.generacpowerproducts.com/Parts/Connectivity/Generac-Connectivity-Cellular-Accessory/p/G0072150) on a liquid-cooled Evolution
controller (Mobile Link app online while genmon keeps running), using a [PintSize.Me Molex to USB converter](https://pintsize.me/store/ols/products/molex-to-usb-converter/v/GENUMLX)
(FTDI FT230X) on the cellular side. The monitor needs a remapped cable and a ground
connection to talk to the adapter. See [Wiring](#wiring).

## Requirements

- genmon 2.0.4 or newer (tested with 2.0.7)
- Python 3.9 or newer, the same minimum as genmon 2.x, so it runs on Raspberry Pi OS
  bullseye. Support follows genmon: when genmon drops a Python version, this add-on can too.
- pyserial (genmon already installs it)

## Install

1. Copy `genmodbusproxy.py` into genmon's `addon/` folder, e.g.
   `/home/pi/genmon/addon/` or `/opt/genmon/addon/`. genloader looks in the genmon
   folder and in `addon/`.
2. Copy `conf/genmodbusproxy.conf` to your genmon config folder (normally `/etc/genmon/`)
   and edit it. Use the adapter's stable name: `ls -l /dev/serial/by-id/`
3. Add a section to `/etc/genmon/genloader.conf`:

   ```ini
   [genmodbusproxy]
   module = genmodbusproxy.py
   enable = True
   hardstop = False
   conffile = genmodbusproxy.conf
   args =
   priority = 1
   ```

   genloader starts modules in ascending `priority` (genmon is 0), so the proxy starts
   right after genmon. That's fine: genmon's Serial over TCP client retries every 10
   seconds, so expect a few seconds of communication errors in genmon.log at startup.
   genloader keeps sections it doesn't know about, and saving settings in the web UI
   doesn't remove them.
4. Point genmon at the proxy. On the web UI Settings page, turn on
   **Enable Serial over TCP/IP**, set the address to `127.0.0.1` and the port to `8899`,
   and leave **Use Modbus TCP protocol** off. In genmon.conf that's
   `use_serial_tcp = True`, `serial_tcp_address = 127.0.0.1`, `serial_tcp_port = 8899`,
   `modbus_tcp = False`.
5. Restart genmon: `sudo ./startgenmon.sh restart` from the genmon folder, or
   `sudo systemctl restart genmon@etc-genmon` if you use the systemd service.

### Running genmon as its own user

With `genmonmaint.sh -S user` (genmon 2.0.4+), everything runs as the `genmon` user. That
user is in the serial groups, so it can open both `/dev/serial0` and the USB adapter. The
add-on writes `genmodbusproxy.log` to genmon's `loglocation` (from genmon.conf, normally
`/var/log/genmon/`). Use `-l <folder>` to log somewhere else.

## Wiring

### Which Mobile Link do you have?

Mobile Link units come in two types, and you can tell them apart by which pins of the 8-pin
plug have wires
([PintSize](https://pintsize.me) documents this with its splitters):

- **RS-232 type: wires in pins 7 and 8.** It uses the same pins as genmon, so the two can't
  share the controller. This add-on is for this type.
- **RS-485 type: wires in pins 5 and 6** (the Wi-Fi module on Evolution 2.0, for
  example). It uses a separate port on the controller, so it can run alongside genmon with
  a simple splitter, and you don't need this add-on.

The connector is an 8-pin Molex Mini-Fit Jr, the same as a PC's 8-pin EPS (CPU power)
plug. On the Evolution and Nexus aux port, pin 7 is receive to the controller, pin 8 is
transmit from the controller, and pin 2 is ground
([genmon wiki](https://github.com/jgyates/genmon/wiki/3.1--Making-a-Cable)). The
monitor's plug is male and the controller's port is female.

### Two things the monitor needs

1. **Its transmit pin on the adapter's receive pin, and the other way round.** The
   adapter is built to stand in for the controller's partner, not the controller, so
   plugging the monitor straight in puts transmit on transmit. How to fix that depends on
   the adapter's pinout (below).
2. **A shared ground.** RS-232 signals are measured against ground, and a Mobile Link plug
   often carries only pins 7 and 8. Plugged into the controller, it relies on the
   controller's ground being the battery negative. On the adapter, connect the adapter's
   ground to the generator's chassis or battery negative. Without this, the line stays
   completely silent even when everything else is right, because the adapter can't see
   the monitor's signal.

A silent line (no bytes at all, at any baud rate) means a wiring or ground problem. A
wrong baud rate gives garbage bytes, not silence.

### PintSize Molex to USB converter (tested)

This adapter's socket is **mirrored left to right** (1↔4, 2↔3, 5↔8, 6↔7). The male-to-male
cable that comes with it (Molex 45135-0801) mirrors it back, so the adapter works normally
on the controller through that cable. But the monitor plugs into the adapter directly, so
its pins 7 and 8 would land on positions that aren't connected to anything. The adapter's
own socket is laid out like this:

| Adapter position | Function |
|---|---|
| 5 | Receive (from the monitor's transmit) |
| 6 | Transmit (to the monitor's receive) |
| 3 | Ground |

Build a remapped EPS extension (male to female, e.g.
[this one](https://www.amazon.com/gp/product/B000M802RG)). The male end goes into the
adapter, and the monitor plugs into the female end:

| Monitor (female end) | Adapter (male end) |
|---|---|
| Pin 7 (monitor transmit) | Position 5 |
| Pin 8 (monitor receive) | Position 6 |
| Ground (chassis or battery negative) | Position 3 |

On the male end, with a Mini-Fit Jr pin extractor (Molex 11-03-0044, or any cheap ATX/EPS
pin removal tool):

1. Pull the terminals in positions 5 and 6 and insulate them. They carry the monitor's
   unused pins 5 and 6.
2. Move the terminal from position 7 into 5, and the one from 8 into 6. Push each until it
   clicks, then tug the wire gently to check it's locked. A loose pin causes CRC errors
   once the generator is running and vibrating.
3. Connect the wire in position 3 to the generator's chassis or battery negative. On an
   EPS extension that's a black wire.
4. Label the cable so it never ends up on the controller.

Go by the pin numbers molded on the male housing. Its layout is a mirror image of the
female housing's, so it's easy to count from the wrong side.

To check the extension before connecting the monitor, plug its male end into the adapter,
jumper pins 7 and 8 on its female end, and send a few bytes: they should come straight
back.

### Adapters that aren't mirrored

With an adapter wired the standard way (its transmit on pin 7, receive on pin 8), use an
EPS extension with positions 7 and 8 swapped at one end, plus the ground connection
above.

![Pins 7 and 8 on the 8-pin connector, from the mating face and from the wire side](docs/crossover-pins.svg)

With the latch on top, 7 and 8 are the corner pins of the latch row: on the left looking
into the socket, on the right looking at the back where the wires go in. On an EPS
extension, pins 1–4 are black and 5–8 are yellow, so 7 and 8 are the two yellow wires
directly above black pins 3 and 4.

If you're not sure whether your adapter is mirrored, look at the cable it came with. Hold
each end so you're looking at the back where the wires go in, with the latch on top. A
straight cable has each wire color in the same spot at both ends; a mirrored cable has them
flipped left to right, which means the adapter is mirrored too.

Leave the other pins unconnected, and don't carry the controller's 12 V (pin 3) to the
monitor if it has its own supply.

## Bring-up

Before enabling the add-on in genloader, stop genmon (so the controller port is free) and run
the add-on by hand with frame logging:

```bash
python3 addon/genmodbusproxy.py -c /etc/genmon -l /tmp -d
```

What to look for:

- `cellular -> proxy 9D 03 ...` lines mean the monitor is talking and framing is right.
- Nothing from the cellular side: almost always the wiring or the ground. Check the
  [cable and the ground connection](#wiring) and that the monitor is powered. Until it gets
  answers, the monitor may only send a request every 30 seconds or so, so listen for at
  least a minute. To see whether any bytes arrive at all, listen to the raw line while
  genmon keeps running (it doesn't use the adapter):

  ```bash
  sudo ~/genmon/genenv/bin/python -c "import serial,time; s=serial.Serial('/dev/ttyUSB0',9600,timeout=1); t=time.time()+60; d=b''
  while time.time()<t: d+=s.read(256)
  print(len(d), d[:64].hex(' '))"
  ```

  Zero bytes means nothing is reaching the adapter's receive pin; garbage means data
  is arriving at the wrong speed or with the wrong framing.
- Rising `crc errors` in the stats line: a baud or parity mismatch, or +/− swapped on a pair.
- Requests for an address other than 9D are counted as `ignored`. If that's all you see,
  set `slave_address` to that value or leave it blank.
- If the monitor is really 2-wire RS-485, tie TX+ to RX+ and TX− to RX− on the adapter and
  set `cellular_discard_echo = True`.

## Notes and limitations

- On Evolution 2.0 the Mobile Link Wi-Fi module uses the separate RS-485 pins while genmon
  uses RS-232 pins 7 and 8, so you may not need this. It's for when both have to share one
  port.
- The controller's port is shared, so each side gets less of it. In testing, a cellular
  monitor polled about 10 times a second once it was answered, and genmon went from about
  40 to about 30 packets a second, with no timeouts on either side. If genmon starts
  logging timeouts, lower `turnaround_delay`.
- Both sides can write. The cellular app and genmon's **Sync Time** will both set the
  controller clock. Pick one, or set `cellular_allow_writes = False` to make the cellular
  side read-only (its writes get a Modbus "illegal function" reply).
- Logging is light: one stats line every `stats_interval` seconds (default 600), plus a
  line for each warning. The log rotates at 1 MB with 3 old copies, so it never uses more
  than about 4 MB. On an SD card, log2ram (or similar) keeps `/var/log` in RAM and writes
  it to the card once a day; with that, even `stats_interval = 60` adds only about 200 KB
  a day to the card. Leave `debug_frames` off except during bring-up: it logs every frame
  from both sides, many times a second.
- When working inside the generator for the wiring, set the controller to **Off** first,
  and check it's back in **Auto** when you're done. A disturbed lead on the E-stop circuit
  logs E-Stop alarms (code 2800) and leaves the controller in Off, so it won't start in an
  outage. genmon's status page and the Mobile Link app both show the switch position.
- The add-on doesn't show on genmon's web Add-Ons page. That list is built into genmon
  (`genmonlib/genservsettings.py`), so it would need an upstream change. Configure it
  with genloader.conf and genmodbusproxy.conf.

## Development

```bash
pip install -r requirements-dev.txt
python3 -m unittest discover -s tests -v
```

The end-to-end tests run the proxy against a fake controller and a fake cellular monitor
on pseudo-terminals and a fake genmon over TCP, all at once (Linux or macOS).
Dependencies are kept up to date by Renovate (`renovate.json`).

## License

GPL-2.0, the same as genmon.
