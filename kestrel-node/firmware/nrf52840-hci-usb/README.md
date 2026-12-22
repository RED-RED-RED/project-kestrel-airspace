# nRF52840 dongle firmware for KESTREL nodes

Zephyr `hci_usb` controller firmware for the Nordic nRF52840 USB dongle (PCA10059),
built with **extended advertising** so the node can scan Bluetooth 5 Long Range
(Coded PHY) Remote ID as well as Bluetooth 4.

Out of the box the dongle runs Nordic's demo firmware, and Linux doesn't see it as
a Bluetooth adapter at all. Flashing `hci_usb` turns it into a standard USB HCI
controller. The common prebuilt `hci_usb.zip` reports Coded PHY but rejects the
extended scan commands (LE Set Extended Scan Parameters returns 0x01, Unknown HCI
Command), so KESTREL falls back to BT4-only scanning with it. This build fixes that.

| File | Purpose |
| --- | --- |
| `kestrel-hci-usb-ext.hex` | Ready-to-flash image (loads at 0x1000, above the dongle's bootloader) |
| `kestrel-rid.conf` | Kconfig overlay applied on top of the stock `hci_usb` sample |

SHA-256 of the hex (LF line endings, as checked out): `b70b8b94932ba85e6a1ac9e03fdbd05694ab48c7719acb08551827b499064b6a`

**You can't brick it this way.** The dongle's USB bootloader lives below 0x1000 and
DFU never overwrites it. Press RESET and you can always flash again, including
going back to Nordic's firmware.

## Flash it (Windows, nrfutil with nrf5sdk-tools)

Do this on a PC, then move the dongle to the node. Run the commands from this folder.

**Once per PC:** install [nrfutil](https://www.nordicsemi.com/Products/Development-tools/nRF-Util)
(a single `nrfutil.exe`; put it on your PATH), then its nRF5 SDK tools:

```
nrfutil install nrf5sdk-tools
```

**Each dongle:**

1. Check the hex is intact (PowerShell, from this folder). It should match the
   SHA-256 above (PowerShell prints it in capitals: `B70B8B94...`):

   ```
   Get-FileHash kestrel-hci-usb-ext.hex
   ```

   The repo checks files out with LF endings on every OS (`.gitattributes`). If the
   hash differs, Git or an editor changed the line endings. The hex still flashes,
   but re-checkout it to be sure: `git checkout -- kestrel-hci-usb-ext.hex`.

2. The DFU package `kestrel-hci-usb-ext.zip` is already in this folder. Only if you
   rebuilt the hex, make it again:

   ```
   nrfutil nrf5sdk-tools pkg generate --hw-version 52 --sd-req=0x00 --application kestrel-hci-usb-ext.hex --application-version 1 kestrel-hci-usb-ext.zip
   ```

3. Plug the dongle straight into the PC (not through a hub) and put it in
   bootloader mode: press the small **RESET** button on the side of the board, the
   one pointing sideways rather than the larger SW1 on top. The red LED pulses
   slowly while it's in the bootloader.

4. Find its COM port: Device Manager > Ports (COM & LPT). The bootloader shows up as
   **nRF52 SDFU USB** (or "USB Serial Device") and only while the red LED is pulsing.
   Or in PowerShell:

   ```
   Get-CimInstance Win32_PnPEntity | ? Name -match 'COM\d' | select Name
   ```

   Unplug and replug it if you're not sure which port is new.

5. Flash, replacing COM6 with that port:

   ```
   nrfutil nrf5sdk-tools dfu usb-serial -pkg kestrel-hci-usb-ext.zip -p COM6
   ```

   It takes a few seconds and ends with "Device programmed". The dongle restarts
   into the new firmware: the COM port disappears and the LED goes dark. That's
   normal, because it's now a Bluetooth controller, not a serial device.

6. Label the dongle (a dot of paint or a sticker) so you know it's flashed.

## Check it on the node

Plug it into the node and restart the agent, then:

```bash
ls /sys/class/bluetooth                  # hci0 = Pi onboard Bluetooth, hci1 = the dongle
lsusb | grep -i zephyr                   # the dongle now reports as a Zephyr device
sudo systemctl restart kestrel-node
sudo journalctl -u kestrel-node | grep -i hci
```

The log should show `hci1: extended scanning, 1M + Coded PHY (BT4 + BT5 Long Range)`,
and the node's LR chip on the dashboard turns green.

If the log says it fell back to BT4 only, the old firmware is still on the dongle:
redo steps 3 to 5. The LED must be pulsing when you flash, because the dongle only
takes new firmware while it's in bootloader mode.

**Which `hci` number.** The node config (`/etc/kestrel-node/config.yaml`) has
`bt.hci_index: 1`, because the Pi's onboard Bluetooth is `hci0` and the dongle comes
up as `hci1`. If the onboard Bluetooth is turned off (for example
`dtoverlay=disable-bt` on a Pi 3 or Pi 4 to free the UART for a GPS), the dongle
becomes `hci0`: set `hci_index: 0` and restart the agent, or Bluetooth detection goes
quiet.

## Troubleshooting

| Symptom | Fix |
| --- | --- |
| Red LED doesn't pulse after RESET | Press it once, briefly, with the dongle plugged straight into the PC. A hub or a charge-only cable can stop it enumerating |
| No COM port appears | Only shows while the LED pulses. Try another USB port or cable; Windows 10/11 needs no driver |
| `Unexpected Executed OP_CODE. Expected: 0x02 Received: 0x0D` (stops at 0%) | Wrong COM port: something else answered, and 0x0D is a carriage return, so it's a device sending text (a USB GPS such as the BU-353S4, an Arduino). Unplug other serial devices, press RESET, list ports with `powershell -c "Get-CimInstance Win32_PnPEntity \| ? Name -match 'COM\d' \| select Name"` and use the **nRF52 SDFU USB** one. Nothing was written to the dongle |
| `dfu usb-serial` times out or "no response" | Wrong COM port, or the dongle left bootloader mode: press RESET again and re-run straight away |
| Log says `Long Range (Coded PHY) unsupported by dongle firmware` | The dongle has the stock `hci_usb.zip` (or Nordic's demo): flash this build |
| No `hci1` on the node | `dmesg \| tail` after plugging in. Nothing new: the dongle isn't flashed (it isn't a Bluetooth device yet) or isn't getting power; try a powered hub |
| Bluetooth works but detections stop after a while | Usually USB power. `vcgencmd get_throttled` should be `0x0` |

## Rebuild it

Only needed to change the firmware. Run from this folder. Built from Zephyr
`v3.7-branch` (LTS) at commit `c3ef6f38`, hal_nordic `ab5cb2e`, tinycrypt `1012a3e`,
with the GNU Arm Embedded toolchain:

```bash
west init -m https://github.com/zephyrproject-rtos/zephyr --mr v3.7-branch zp && cd zp
west config manifest.project-filter -- '-.*,+cmsis,+hal_nordic,+tinycrypt'
west update --narrow -o=--depth=1
pip install -r zephyr/scripts/requirements-base.txt
export ZEPHYR_TOOLCHAIN_VARIANT=gnuarmemb GNUARMEMB_TOOLCHAIN_PATH=/usr   # or use the Zephyr SDK
west build -p always -b nrf52840dongle/nrf52840 zephyr/samples/bluetooth/hci_usb \
    -- -DEXTRA_CONF_FILE=$PWD/../kestrel-rid.conf
# output: build/zephyr/zephyr.hex
```

Firmware is Zephyr (Apache-2.0); see https://github.com/zephyrproject-rtos/zephyr.
