# Mini node (Raspberry Pi 3 B)

A cheaper KESTREL-NODE for extra coverage: Wi-Fi and Bluetooth Remote ID, GPS,
and ADS-B. No SDR band scan and no 5 GHz Wi-Fi.

## Parts

| Part | Example | Notes |
| --- | --- | --- |
| Board | Raspberry Pi 3 B (1 GB) | Any Pi 3, Pi 4 or 1 GB Pi 5 works the same way |
| Wi-Fi | AR9271 USB adapter (Deal4GO, TP-Link TL-WN722N **v1** only) | Reliable monitor mode with the in-kernel `ath9k_htc` driver. 2.4 GHz only |
| Bluetooth | Nordic nRF52840 dongle (PCA10059) | Must be flashed first: [firmware/nrf52840-hci-usb](../kestrel-node/firmware/nrf52840-hci-usb/README.md) |
| GPS | GlobalSat BU-353S4 (USB) | SiRF, NMEA at 4800 baud. Needs a config change, below |
| ADS-B | Nooelec NESDR Smart v5 (RTL2832U, R820T2) | For 1090 MHz ADS-B, not drone band scanning |
| ADS-B antenna | Any 1090 MHz antenna | The stock telescopic antenna is weak at 1090; height and a clear view matter most |
| Power | 5 V 2.5 A supply | The Pi 3 shares about 1.2 A across its USB ports |

**Why ADS-B and not the band scan.** An RTL-SDR tunes to about 1.75 GHz, so the
node's SDR band scan only hears sub-GHz control links (FPV and long-range gear on
900 MHz), not DJI's 2.4 / 5.8 GHz links; Wi-Fi and Bluetooth Remote ID cover those.
The band scan's FFTs are also heavy for a Pi 3, while dump1090 is light. ADS-B
gives the node crewed-aircraft awareness for the low-aircraft advisory instead.

## Install

1. **Flash the nRF52840** on a PC first ([instructions](../kestrel-node/firmware/nrf52840-hci-usb/README.md)).
2. **Flash the SD card:** Raspberry Pi OS Lite 64-bit (Trixie) with Raspberry Pi
   Imager. In its settings set the hostname (`kn-02`), your SSH key and the time
   zone. Use Ethernet for backhaul and leave Wi-Fi unset, so the onboard radio isn't
   mixed up with the detection adapter. Use a high-endurance card.
3. **Plug in all four USB devices** (Wi-Fi, nRF52840, GPS, RTL-SDR), then run the
   installer as usual:

   ```bash
   wget https://raw.githubusercontent.com/RED-RED-RED/project-kestrel/main/scripts/deploy-kestrel-node.sh
   sudo bash deploy-kestrel-node.sh
   ```

   Answers that differ from a full node:

   | Prompt | Answer |
   | --- | --- |
   | Primary Wi-Fi adapter | `wlan1` (the AR9271; onboard Wi-Fi is `wlan0`) |
   | Secondary Wi-Fi adapter (5 GHz) | blank |
   | Enable RTL-SDR scanner | `N` |
   | HackRF fitted | `N` |
   | ADS-B | `Y` (it says "second RTL-SDR"; with one dongle that's fine and no serial is needed) |
   | GPS mode | `usb` |

   Or unattended:

   ```bash
   sudo bash deploy-kestrel-node.sh --unattended \
     --node-id KN-02 --server-ip <server LAN IP> --mqtt-password '...' \
     --mqtt-fallback kestrel-server --enable-adsb
   ```

4. **Point the agent at the BU-353S4.** The installer sets up a u-blox GPS
   (`/dev/ttyGPS`, 38400 baud). The BU-353S4 is `/dev/ttyUSB0` at 4800 baud. In
   `/etc/kestrel-node/config.yaml`:

   ```yaml
   gps:
     serial_port: "/dev/ttyUSB0"
     baud: 4800
     mode: "usb"
     auto_detect: false
   ```

   then `sudo systemctl restart kestrel-node`. Re-running the installer regenerates
   the config, so make this edit again afterwards. Position and time work over NMEA;
   the u-blox-only extras (jamming and spoofing indicators, survey-in) don't apply.

5. **Tailscale**, as for any node, if it will be off-site (see the main README).

## Check it

```bash
iw dev                                  # wlan1 should be the AR9271
ethtool -i wlan1 | head -1              # driver: ath9k_htc
ls /sys/class/bluetooth                 # hci0 onboard, hci1 the nRF52840
ls /dev/ttyUSB0                         # the GPS
curl -s http://127.0.0.1:8080/data/aircraft.json | jq '.aircraft | length'   # ADS-B
vcgencmd get_throttled                  # 0x0 = power is fine
sudo journalctl -fu kestrel-node        # GPS fix, Wi-Fi, Bluetooth, ADS-B starting
```

Then the dashboard's System view. Scanners start up to 60 s after boot, once the
GPS has a fix; indoors the BU-353S4 may need a window.

## Notes

- **Bluetooth index.** With a USB GPS the Pi's onboard Bluetooth stays on as `hci0`,
  so the default `hci_index: 1` is right. A Pi 3 / Pi 4 with a UART GPS needs
  `dtoverlay=disable-bt` (on those boards `/dev/ttyAMA0` is the Bluetooth chip), and
  then the dongle is `hci0`: set `hci_index: 0`.
- **Power.** Random USB disconnects are almost always power. Use the 2.5 A supply,
  or a powered hub for a hungrier Wi-Fi adapter.
- **KESTREL LIVE video wall.** The wall's Air traffic slide can read this node's
  dump1090 directly, with no daily request limit: on the KESTREL LIVE server set
  `ADSB_URL=http://<node IP>:8080/data/aircraft.json` in `/etc/suas/suas.env` and
  restart `suas-app`. The wall server must be able to reach the node on port 8080.
  One receiver's range depends on its antenna, so check the slide looks as busy as
  it did on adsb.lol before relying on it.
