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

Tested hardware: [PintSize.Me Molex to USB converter](https://pintsize.me/store/ols/products/molex-to-usb-converter/v/GENUMLX)
on the cellular side.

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

## Bring-up

Before enabling the add-on in genloader, stop genmon (so the controller port is free) and run
the add-on by hand with frame logging:

```bash
python3 addon/genmodbusproxy.py -c /etc/genmon -l /tmp -d
```

What to look for:

- `cellular -> proxy 9D 03 ...` lines mean the monitor is talking and framing is right.
- Nothing from the cellular side: check the TX/RX pair wiring on the RS-422 adapter and
  the monitor's power.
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
