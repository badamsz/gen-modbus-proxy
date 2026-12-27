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

Cellular-side adapter: [PintSize.Me Molex to USB converter](https://pintsize.me/store/ols/products/molex-to-usb-converter/v/GENUMLX)
(FTDI FT230X). It's built to plug into the controller, so it needs a crossover cable to
talk to the monitor. See [Wiring](#wiring).

## Requirements

- genmon 2.0.4 or newer (tested with 2.0.7)
- Python 3.10 or newer. genmon itself still runs on 3.9, but this add-on doesn't. On
  Raspberry Pi OS bullseye (Python 3.9), upgrade to bookworm or newer first. On 3.9 the
  add-on exits with a message in `genmodbusproxy_console.log` in genmon's log folder.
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

The USB adapter and the cellular monitor are both designed to plug into the controller's
8-pin aux port, so both transmit on the same pin. Plugged straight into each other,
transmit meets transmit and the line is completely silent: no frames and no CRC errors,
at any baud rate. Put a crossover cable between them.

The connector is an 8-pin Molex Mini-Fit Jr, the same as a PC's 8-pin EPS (CPU power)
plug. On the Evolution and Nexus aux port, pin 8 is transmit from the controller, pin 7 is
receive to the controller, and pin 2 is ground
([genmon wiki](https://github.com/jgyates/genmon/wiki/3.1--Making-a-Cable)).

| Adapter end | Monitor end | Signal |
|---|---|---|
| Pin 7 | Pin 8 | Data, crossed |
| Pin 8 | Pin 7 | Data, crossed |
| Pin 2 | Pin 2 | Ground, straight through |

### Building the crossover

The easiest way is an 8-pin EPS extension cable (male to female, e.g.
[this one](https://www.amazon.com/gp/product/B000M802RG)), with the terminals in
positions 7 and 8 swapped at one end:

1. Use a Mini-Fit Jr pin extractor (Molex 11-03-0044, or any cheap ATX/EPS pin removal
   tool) to pop out the terminals in positions 7 and 8 at **one** end only.
2. Push each into the other's slot until it clicks, then tug the wire gently to check it's
   locked. A loose pin causes CRC errors once the generator is running and vibrating.
3. Check with a multimeter on continuity: pin 7 on the swapped end goes to pin 8 on the
   other end and vice versa, and pin 2 still goes to pin 2.
4. Label the cable "7/8 crossed" so it never ends up on the controller.

![Pins 7 and 8 on the 8-pin connector, from the mating face and from the wire side](docs/crossover-pins.svg)

Mixing up the two views is the easy mistake. With the latch on top, 7 and 8 are the
corner pins of the latch row: on the left looking into the socket, on the right looking
at the back where the wires go in. Most housings have tiny pin numbers molded on the back;
go by those if yours does. On an EPS extension, pins 1–4 are black and 5–8 are yellow, so
7 and 8 are the two yellow wires directly above black pins 3 and 4.

Notes:

- The other pins can stay straight through as long as neither device puts anything on
  them. Don't carry the controller's 12 V (pin 3) to the monitor if it has its own supply.
- If the Pi and the monitor are both powered from the generator battery, they already
  share a ground, but keep pin 2 connected anyway: a ground running beside the data pins
  holds up better against noise when the engine starts.
- This crossover is for monitors that use the RS-232 pins 7 and 8. If the monitor's plug only
  has wires in positions 5 and 6, it's the RS-485 type used on Evolution 2.0. A pin swap
  won't help, and you need an RS-485 adapter instead.
- If the monitor's plug and the adapter's plug are the same gender (they don't mate
  directly), use an EPS cable that's male on both ends and swap 7 and 8 at one end.

## Bring-up

Before enabling the add-on in genloader, stop genmon (so the controller port is free) and run
the add-on by hand with frame logging:

```bash
python3 addon/genmodbusproxy.py -c /etc/genmon -l /tmp -d
```

What to look for:

- `cellular -> proxy 9D 03 ...` lines mean the monitor is talking and framing is right.
- Nothing from the cellular side: almost always the wiring. Check you're using the
  [crossover](#wiring) and that the monitor is powered. To see whether any bytes arrive at
  all, listen to the raw line while genmon keeps running (it doesn't use the adapter):

  ```bash
  sudo ~/genmon/genenv/bin/python -c "import serial,time; s=serial.Serial('/dev/ttyUSB0',9600,timeout=1); t=time.time()+30; d=b''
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
- Controller traffic roughly doubles. If genmon starts logging timeouts, lower
  `turnaround_delay`.
- Both sides can write. The cellular app and genmon's **Sync Time** will both set the
  controller clock. Pick one, or set `cellular_allow_writes = False` to make the cellular
  side read-only (its writes get a Modbus "illegal function" reply).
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
