# ESP32-C5 sensor (2.4 / 5.8 GHz)

A cheap way to give a node ears on the drone video bands. An ESP32-C5 board on
USB sweeps 2400-2480 and 5725-5850 MHz and reports wide signals that weren't
there before. Receive-only: the node never asks the board to transmit (its
firmware can still emit briefly while calibrating itself, mostly at startup).

## What it can and can't tell you

It learns the normal background at each frequency step, then looks for a block
of neighbouring steps, at least 15 MHz wide, that stays at least 6 dB up over
several sweeps. That's how a DJI Avata 2's 5.8 GHz video looked on the bench.

- **It can't tell a drone from busy Wi-Fi yet.** A Wi-Fi speed test raises the
  same steps. Contacts appear on the dashboard as **Wideband RF** with low
  priority, and never raise an alert.
- **Range is unknown.** The Avata 2 showed at up to 15 m in one bench session;
  longer distances haven't been tested. 2.4 GHz is weaker than 5.8 GHz, because
  of the traffic there.
- It learns for 30 sweeps after every start and reports nothing until then. Keep
  drones off during that time, or they become part of the background.
- A signal that stays for more than 30 minutes is treated as background.

## Set up

1. **Flash the board** on a PC, in Chrome or Edge, from the
   [esp-sdr flash page](https://espargos.net/espsdr/app/flash.html). The firmware
   is ESPARGOS [esp-sdr](https://github.com/ESPARGOS/esp-sdr), GPL-3.0; KESTREL
   talks to it over USB and doesn't include it.
2. **Plug it into the node** with the board's native USB port (not the one marked
   UART), away from the Wi-Fi adapters' antennas. It should show up in
   `lsusb | grep 303a:1001`.
3. **Enable it** in `/etc/kestrel-node/config.yaml`, under `sdrs:`:

   ```yaml
     - enabled: true
       backend: esp32c5
       bands: ["2g4", "5g8"]
   ```

   Then `sudo systemctl restart kestrel-node`. (The installer can write this for you:
   answer `y` to its ESP32-C5 question, or pass `--enable-c5`.)
4. **Check it:** the dashboard's System view shows a **C5** chip, and
   `journalctl -u kestrel-node | grep -i c5` shows "background learned".

If the node's GPS is configured as `/dev/ttyACM0`, change it to `/dev/ttyGPS`
first. The C5 is also a `ttyACM` device, and the numbers can swap on a reboot.

### Two boards

One board hops between both bands. With two, give each its own band so neither
stops listening to the other. Tell them apart by serial, which the log lists when
it finds more than one:

```yaml
  - {enabled: true, backend: esp32c5, serial: "AA:BB:CC:DD:EE:01", bands: ["2g4"]}
  - {enabled: true, backend: esp32c5, serial: "AA:BB:CC:DD:EE:02", bands: ["5g8"]}
```

## Telling drones from Wi-Fi (next step)

Each contact's log line has an `ofdm15k` score. It looks for the symbol timing of
LTE-style signals, which DJI's DroneID bursts use
([Schiller et al., NDSS 2023](https://ndss-symposium.org/ndss-paper/drone-security-and-the-mysterious-case-of-djis-droneid))
and Wi-Fi doesn't. In simulation the drone-like signal scores 0.4-0.9 and Wi-Fi
under 0.3. Whether real DJI video scores high is untested, so nothing acts on it.

To test it, record raw captures on a PC from the `kestrel-node` folder:

```
py -m pip install numpy pyserial
py -m scanner.c5 --port COM9 --bands 5g8 --sweeps 5 --save drone_on.npz
```

Record one with everything off, one with the drone's video on, and one during a
Wi-Fi speed test, and compare the scores.
