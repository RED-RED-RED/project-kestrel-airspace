"""
config/settings.py
==================
Loads node configuration from /etc/kestrel-node/config.yaml (or env vars).
All fields have sensible defaults for a Pi Zero 2W with standard hardware.
"""

import os
import socket
from dataclasses import dataclass, field
import logging
from pathlib import Path

import yaml


CONFIG_PATH = Path(os.environ.get("KESTREL_CONFIG", "/etc/kestrel-node/config.yaml"))

_cfg_log = logging.getLogger("config")


@dataclass
class NodeConfig:
    # ---- Identity ----
    node_id: str = ""                    # e.g. "KN-01" — auto-generated from hostname if empty
    site_name: str = "default"

    # ---- MQTT ----
    mqtt_host: str = "192.168.1.100"     # Primary server address — the LAN IP when the node is on-site
    mqtt_host_fallback: str = ""         # Secondary address tried when the primary is unreachable —
                                         # typically the server's Tailscale MagicDNS name (e.g. "kestrel-server")
                                         # so a remote node reconnects over the tailnet. Leave empty to disable.
    mqtt_port: int = 1883
    mqtt_connect_timeout_s: float = 10.0  # If a host doesn't connect within this, switch to the other host
    mqtt_user: str = ""
    mqtt_password: str = ""
    mqtt_tls: bool = False
    mqtt_topic_prefix: str = "kestrel"       # Topics: kestrel/<node_id>/detection, kestrel/<node_id>/heartbeat

    # ---- GPS ----
    gps_serial_port: str = "/dev/ttyACM0"
    gps_baud: int = 38400          # NEO-M9N USB default (legacy UART modules use 9600)
    gps_mode: str = "usb"          # "usb" or "uart"
    gps_auto_detect: bool = False  # False = use configured port directly; True = scan all candidates

    # ---- Wi-Fi NAN ----
    # Primary adapter — 2.4 GHz
    wifi_enabled_2g: bool = True
    wifi_interface_2g: str = "wlan1"
    wifi_channels_2g: list = field(default_factory=lambda: [1, 6, 11])
    wifi_dwell_ms_2g: int = 200

    # Secondary adapter — 5 GHz (disabled by default; opt-in when second adapter present)
    wifi_enabled_5g: bool = False
    wifi_interface_5g: str = "wlan2"
    wifi_channels_5g: list = field(default_factory=lambda: [36, 40, 44, 48, 149, 153, 157, 161])
    wifi_dwell_ms_5g: int = 200

    # Deprecated — kept for backward compatibility only; use interface_2g / enabled_2g
    wifi_enabled: bool = True
    wifi_iface: str = ""
    wifi_channel: int = 6

    # ---- Bluetooth ----
    bt_enabled: bool = True
    bt_hci_index: int = 1                # nRF52840 USB dongle (hci1); Pi onboard BT is hci0
    bt_coded_phy: bool = True            # BT5 Long Range — requires nRF52840
    bt_backend: str = "auto"             # auto | hci | bleak  (hci = direct controller access, see scanner/hci_le.py)

    # ---- SDR ----
    sdr_enabled: bool = False            # Optional; enable if an SDR is attached
    sdr_device_index: int = 0
    sdr_backend: str = "rtlsdr"          # rtlsdr | hackrf (hackrf reaches 2.4/5.8 GHz)
    sdr_sample_rate: int = 0             # 0 = backend default (20 MHz hackrf, 2.4 MHz rtlsdr)
    sdr_center_freq: int = 2_437_000_000  # legacy single-freq (unused by the sweep scanner)
    sdr_dwell_s: float = 0.04            # capture length per band step
    sdr_min_confidence: float = 0.6      # publish classified links at/above this confidence
    sdr_publish_interval_s: float = 3.0  # per (band, signal type) rate limit
    sdr_rssi_offset_dbm: float = -50.0   # uncalibrated: maps peak dBFS to a pseudo-dBm

    # Optional: run several SDR radios at once, e.g. an RTL-SDR on the sub-GHz
    # control bands plus a HackRF on 2.4/5.8 GHz, each on its own sweep so the
    # bands are covered in parallel instead of time-shared. Each entry:
    #   {enabled, backend, device_index, serial, port, bands, sample_rate}
    # serial (RTL-SDR) beats device_index: index order can change on reboot.
    # backend "esp32c5" (docs/esp32-c5.md) takes port or serial; both optional.
    # When this list is empty the single legacy sdr_* block above is used.
    sdrs: list = field(default_factory=list)

    # ---- ADS-B (crewed aircraft via dump1090) ----
    adsb_enabled: bool = False                 # needs dump1090-fa on a dedicated 1090 MHz dongle
    adsb_source_url: str = "http://127.0.0.1:8080/data/aircraft.json"
    adsb_publish_interval_s: float = 1.0       # aircraft.json refreshes ~1 Hz
    adsb_max_age_s: float = 30.0               # drop aircraft not heard within this

    # ---- Agent behaviour ----
    heartbeat_interval_s: int = 10
    # Full per-radio status rides on a heartbeat this often, and immediately
    # whenever a radio changes state; heartbeats in between stay small.
    radio_status_interval_s: int = 60
    dedup_window_s: float = 2.0          # Suppress duplicate detections within this window
    max_queue_size: int = 1000


# YAML section name -> dataclass field prefix ("" = no prefix)
_SECTION_ALIASES = {"agent": "", "bluetooth": "bt"}


def load_config() -> NodeConfig:
    cfg = NodeConfig()

    # Auto-generate node_id from hostname if not set
    cfg.node_id = socket.gethostname().upper()

    if not CONFIG_PATH.exists():
        print(f"[config] No config file at {CONFIG_PATH} — using defaults")
        _apply_env(cfg)
        return cfg

    with open(CONFIG_PATH) as f:
        data = yaml.safe_load(f) or {}

    # Flatten nested yaml into dataclass fields
    for section, values in data.items():
        if isinstance(values, dict):
            for k, v in values.items():
                prefix = _SECTION_ALIASES.get(section, section)
                key = f"{prefix}_{k}" if prefix else k
                if hasattr(cfg, key):
                    setattr(cfg, key, v)
        elif hasattr(cfg, section):
            setattr(cfg, section, values)

    _apply_env(cfg)
    _apply_wifi_backward_compat(cfg, data)
    return cfg


def resolve_sdrs(cfg: NodeConfig) -> list[dict]:
    """Normalise SDR config into the list of radios to run.

    Prefers the new `sdrs:` list (one entry per physical SDR). Falls back to the
    legacy single `sdr:` block so existing configs keep working unchanged.
    Each returned dict has: backend, device_index, bands (or None = auto to the
    source's tunable range), sample_rate (or None = backend default).
    """
    radios: list[dict] = []
    if cfg.sdrs:
        for entry in cfg.sdrs:
            if not isinstance(entry, dict) or not entry.get("enabled", True):
                continue
            radios.append({
                "backend":      str(entry.get("backend", "rtlsdr")),
                "device_index": int(entry.get("device_index", 0)),
                "serial":       str(entry["serial"]) if entry.get("serial") else None,
                "port":         entry.get("port") or None,
                "bands":        entry.get("bands") or None,
                "sample_rate":  entry.get("sample_rate") or None,
            })
    elif cfg.sdr_enabled:
        radios.append({
            "backend":      cfg.sdr_backend,
            "device_index": cfg.sdr_device_index,
            "serial":       None,
            "bands":        None,
            "sample_rate":  cfg.sdr_sample_rate or None,
        })
    return radios



def _apply_wifi_backward_compat(cfg: NodeConfig, data: dict):
    """
    Map legacy wifi.iface / wifi.enabled keys to the new dual-adapter fields.
    Old configs continue to work without modification.
    """
    wifi = data.get("wifi", {})
    if not isinstance(wifi, dict):
        return

    # Detect old single-adapter config by presence of legacy keys
    has_legacy_iface   = "iface" in wifi
    has_legacy_enabled = "enabled" in wifi
    has_new_iface      = "interface_2g" in wifi

    if has_legacy_iface and not has_new_iface:
        _cfg_log.warning(
            "wifi.iface is deprecated — replace with wifi.interface_2g in your config"
        )
        cfg.wifi_interface_2g = wifi["iface"]

    if has_legacy_enabled and "enabled_2g" not in wifi:
        cfg.wifi_enabled_2g = wifi["enabled"]


def _apply_env(cfg: NodeConfig):
    """Environment variables override config file (useful for Docker/secrets)."""
    overrides = {
        "KESTREL_NODE_ID":       ("node_id",       str),
        "KESTREL_MQTT_HOST":     ("mqtt_host",      str),
        "KESTREL_MQTT_HOST_FALLBACK": ("mqtt_host_fallback", str),
        "KESTREL_MQTT_PORT":     ("mqtt_port",      int),
        "KESTREL_MQTT_USER":     ("mqtt_user",      str),
        "KESTREL_MQTT_PASSWORD": ("mqtt_password",  str),
    }
    for env_key, (attr, cast) in overrides.items():
        val = os.environ.get(env_key)
        if val is not None:
            try:
                setattr(cfg, attr, cast(val))
            except (ValueError, TypeError) as e:
                print(f"[config] Warning: invalid value for {env_key}={val!r}: {e} — using default")
