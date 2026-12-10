#!/usr/bin/env python3
"""AirPods Manager - pairing, settings and battery for AirPods-compatible earbuds
(including Airoha-based "rep" AirPods) on Linux.

Battery works like BatteryPods / OpenPods on Android: the case and buds broadcast
Apple "proximity pairing" BLE adverts (manufacturer 0x004C, type 0x07) carrying
left / right / case levels in 10 % steps. No connection is needed for that.

If the buds also speak Apple's AAP protocol (L2CAP PSM 0x1001), the app uses it
for 1 % battery, ear detection, noise-control and rename. Many reps refuse AAP;
the Settings tab then shows which features are unavailable.

Airoha RACE is only used read-only (SDK version query) from the Device tab.

Usage:  airpods_manager.py              normal
        airpods_manager.py --simulate   fake adverts, for testing the UI
        airpods_manager.py --minimized  start in the tray
"""
import argparse
import asyncio
import functools
import json
import os
import random
import socket
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path

from PyQt6.QtCore import QObject, QPoint, QRectF, QSize, Qt, QTimer, pyqtSignal
from PyQt6.QtGui import (QAction, QColor, QCursor, QFont, QGuiApplication, QIcon, QPainter,
                         QPen, QPixmap)
from PyQt6.QtWidgets import (QApplication, QCheckBox, QComboBox, QDoubleSpinBox, QFormLayout, QFrame,
                             QGridLayout, QGroupBox, QHBoxLayout, QLabel, QLineEdit,
                             QListWidget, QListWidgetItem, QMainWindow, QMenu,
                             QMessageBox, QProgressBar, QPushButton, QSlider, QSpinBox,
                             QSystemTrayIcon, QTabWidget, QTextEdit, QVBoxLayout,
                             QWidget)

APP_NAME = "AirPods Manager"
CONFIG_DIR = Path.home() / ".config" / "airpods-manager"
CONFIG_FILE = CONFIG_DIR / "config.json"
AUTOSTART_FILE = Path.home() / ".config" / "autostart" / "airpods-manager.desktop"
ASSETS = Path(__file__).resolve().parent / "assets"
# Last battery levels the buds reported over AAP. The broadcast levels on rep buds are often
# stuck at bogus values, so these are preferred, including across restarts.
LEVELS_FILE = Path.home() / ".cache" / "airpods-manager" / "levels.json"
# AIRPODS_DEBUG=1 records every raw AAP message here (for reverse-engineering new buds).
AAP_LOG = Path.home() / ".cache" / "airpods-manager" / "aap.log" if os.environ.get("AIRPODS_DEBUG") else None
AAP_WAIT = 8           # seconds to wait for AAP ear status after the lid opens before faking it
CASE_GAP = 12          # seconds without adverts => case closed (buds back in, lid shut)

DEFAULT_CONFIG = {
    "device_mac": "",          # classic BR/EDR address of the paired buds
    "rssi_threshold": -70,     # adverts weaker than this are ignored (neighbours' AirPods)
    "auto_connect": True,      # connect when the case opens near the laptop
    "case_open_popup": True,   # tray popup with animation + battery when the case opens
    "popup_position": "bottom-right",
    "popup_seconds": 10,
    "lid_hold": 1.5,           # seconds the animation pauses on the open lid before the buds come out
    "low_battery": 20,         # notify when a bud drops to this %
    "start_minimized": False,
    "use_aap": True,
    "aap_macs": [],            # buds that have answered over AAP before (never written off)
    "ca_duck": True,           # lower the volume while conversation awareness hears you talk
    "ca_level": 30,            # ... to this % of the current volume
}

APPLE_CID = 0x004C
MODELS = {
    0x0220: "AirPods (1st gen)", 0x0F20: "AirPods (2nd gen)", 0x1320: "AirPods (3rd gen)",
    0x1920: "AirPods 4", 0x1B20: "AirPods 4 (ANC)", 0x0E20: "AirPods Pro",
    0x1420: "AirPods Pro 2", 0x2420: "AirPods Pro 2 (USB-C)", 0x0A20: "AirPods Max",
    0x1F20: "AirPods Max (USB-C)", 0x2720: "AirPods Pro 3",
}

# Airoha RACE (read-only use).  Framing from auracast-research/race-toolkit.
AIROHA_SERVICE = "5052494d-2dab-0341-6972-6f6861424c45"
AIROHA_TX = "43484152-2dab-3241-6972-6f6861424c45"   # we write here
AIROHA_RX = "43484152-2dab-3141-6972-6f6861424c45"   # notifications
RACE_READ_SDK_VERSION = 0x0301
RACE_GET_BUILD_VERSION = 0x1E08

# AAP (Apple Accessory Protocol), community-documented by LibrePods.
AAP_PSM = 0x1001
AAP_HANDSHAKE = bytes.fromhex("00000400010002000000000000000000")
AAP_NOTIFY_ALL = bytes.fromhex("040004000F00FFFFFEFF")
NOISE_MODES = {1: "Off", 2: "Noise cancellation", 3: "Transparency", 4: "Adaptive"}
# Unlocks adaptive transparency and conversation awareness during playback on newer
# AirPods. Only sent to buds that report settings beyond noise control (reps don't).
AAP_FEATURES = bytes.fromhex("040004004D00FF00000000000000")

# AAP control settings (op 0x09 identifiers), per LibrePods' docs/control_commands.md.
# The Settings tab shows only those the connected buds report. Untested on real AirPods.
AAP_TOGGLES = [   # 1 = on, 2 = off
    (0x28, "Conversation awareness", "Lowers your audio and lets in sound when you start talking."),
    (0x26, "Personalized volume", "Adjusts the volume to your surroundings."),
    (0x1B, "Noise cancellation with one AirPod", ""),
    (0x34, 'Allow the "Off" noise control mode', ""),
    (0x0A, "Automatic ear detection", ""),
    (0x25, "Swipe to change volume", ""),
    (0x35, "Pause media when you fall asleep", ""),
    (0x31, "Case sounds", ""),
    (0x1C, "Reverse Digital Crown direction", ""),
]
AAP_LEVELS = [    # 0-100
    (0x2E, "Adaptive noise level", "How much outside noise Adaptive mode lets through: lower = more."),
    (0x1F, "Headphone tone volume", ""),
    (0x40, "Case sound volume", ""),
]
_SPEED = [(0, "Default"), (1, "Slower"), (2, "Slowest")]
_LENGTH = [(0, "Default"), (1, "Longer"), (2, "Longest")]
AAP_CHOICES = [
    (0x17, "Press speed", _SPEED),
    (0x18, "Press and hold duration", _LENGTH),
    (0x23, "Volume swipe length", _LENGTH),
    (0x01, "Microphone", [(0, "Automatic"), (1, "Always right"), (2, "Always left")]),
]
AAP_HOLD = [(1, "Noise control"), (5, "Siri")]                 # 0x16: [right, left]
AAP_CYCLE = [(0x01, "Off"), (0x02, "Noise cancellation"), (0x04, "Transparency"), (0x08, "Adaptive")]  # 0x1A bitmask


def load_config():
    cfg = dict(DEFAULT_CONFIG)
    try:
        cfg.update(json.loads(CONFIG_FILE.read_text()))
    except (OSError, ValueError):
        pass
    return cfg


def save_config(cfg):
    CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    CONFIG_FILE.write_text(json.dumps(cfg, indent=2))


# --------------------------------------------------------------------------- decoding
@dataclass
class PodState:
    left: int | None = None        # percent, None = unknown / not connected
    right: int | None = None
    case: int | None = None
    left_charging: bool = False
    right_charging: bool = False
    case_charging: bool = False
    left_in_ear: bool | None = None
    left_in_case: bool | None = None
    right_in_case: bool | None = None
    right_in_ear: bool | None = None
    model: str = ""
    rssi: int = -127
    source: str = ""               # "advert" | "AAP" | "headset"
    address: str = ""              # advertiser address (reps: same as the classic MAC)
    in_case: bool | None = None    # both buds in the case
    status: int = 0                # raw advert status byte (for debugging)
    stamp: float = field(default_factory=time.monotonic)


def _nibble_pct(n):
    return n * 10 if 0 <= n <= 10 else None


def decode_proximity(data: bytes, rssi: int) -> PodState | None:
    """Decode Apple proximity-pairing manufacturer data (company id already stripped).

    Layout as used by OpenPods/MaterialPods:
      [0]=0x07 [1]=len [2]=prefix [3:5]=model [5]=status [6]=pod levels
      [7]=charge flags (hi nibble) | case level (lo nibble) [8]=lid
    """
    if len(data) < 9 or data[0] != 0x07 or data[1] < 0x19 or data[2] != 0x01:
        # Only the full "paired" status message carries battery/status. Reps also send a
        # short 07 0F 00 ... message (with their address) when the lid closes - ignore it.
        return None
    model_id = int.from_bytes(data[3:5], "big")
    status, pods, flags_case = data[5], data[6], data[7]
    flipped = (status & 0x20) == 0          # which pod is reporting ("primary")
    hi, lo = pods >> 4, pods & 0x0F
    left, right = (hi, lo) if flipped else (lo, hi)
    flags, case = flags_case >> 4, flags_case & 0x0F
    # Status bits (as decoded by AirPodsDesktop): 0x02 broadcasting bud in ear,
    # 0x08 other bud in ear, 0x04 both buds in case, 0x20 broadcaster is the left bud.
    cur_ear, other_ear = bool(status & 0x02), bool(status & 0x08)
    left_ear, right_ear = (cur_ear, other_ear) if status & 0x20 else (other_ear, cur_ear)
    lch = bool(flags & (0b10 if flipped else 0b01))
    rch = bool(flags & (0b01 if flipped else 0b10))
    return PodState(
        in_case=bool(status & 0x04) or (lch and rch), status=status,
        left_in_ear=left_ear, right_in_ear=right_ear,
        left=_nibble_pct(left), right=_nibble_pct(right), case=_nibble_pct(case),
        left_charging=lch, right_charging=rch,
        case_charging=bool(flags & 0b100),
        model=MODELS.get(model_id, f"Unknown model 0x{model_id:04X}"),
        rssi=rssi, source="advert")


def race_packet(cmd_id: int, payload: bytes = b"", head=0x05, kind=0x5A) -> bytes:
    import struct
    return struct.pack("<BBHH", head, kind, len(payload) + 2, cmd_id) + payload


# --------------------------------------------------------------------------- BLE + BlueZ worker
class Bus(QObject):
    """Signals from the background threads to the GUI (queued across threads)."""
    advert = pyqtSignal(object)             # PodState
    lid_closed = pyqtSignal(str)            # address that sent the short "closing" message
    devices = pyqtSignal(list)              # list of dicts from BlueZ
    log = pyqtSignal(str)
    aap_verified = pyqtSignal(str)          # MAC answered over AAP (remember it)
    aap_state = pyqtSignal(str)             # "connected" / "unsupported: ..." / "disconnected"
    aap_battery = pyqtSignal(object)        # PodState
    aap_noise = pyqtSignal(int)
    aap_setting = pyqtSignal(int, int, int)  # identifier, data1, data2 (op 0x09)
    aap_info = pyqtSignal(list)             # name, model, manufacturer, serial, firmware... (op 0x1D)
    aap_speech = pyqtSignal(int)            # conversation awareness level (op 0x4B)
    race_info = pyqtSignal(str)
    pair_done = pyqtSignal(str, str)        # (paired MAC, "") or ("", error message)


class BluetoothWorker:
    """Runs an asyncio loop in a thread: BLE advert scanning + BlueZ D-Bus calls."""

    def __init__(self, bus: Bus, simulate=False):
        self.sig = bus
        self.simulate = simulate
        self.loop = asyncio.new_event_loop()
        self.dbus = None
        self.adapter = None
        self.discovering = False
        self.scan_paused = False   # set by the GUI: buds connected and AAP live
        self.thread = threading.Thread(target=self._run, daemon=True)

    def start(self):
        self.thread.start()

    def submit(self, coro):
        """Schedule a coroutine from the GUI thread; errors are logged."""
        fut = asyncio.run_coroutine_threadsafe(coro, self.loop)
        fut.add_done_callback(self._report)
        return fut

    def _report(self, fut):
        exc = fut.exception()
        if exc:
            self.sig.log.emit(f"Error: {exc}")

    def _run(self):
        asyncio.set_event_loop(self.loop)
        self.loop.run_until_complete(self._main())

    async def _main(self):
        if self.simulate:
            await self._simulate()
            return
        from bleak import BleakScanner
        from dbus_fast import BusType
        from dbus_fast.aio import MessageBus
        self.dbus = await MessageBus(bus_type=BusType.SYSTEM).connect()
        await self._find_adapter()

        def on_adv(dev, adv):
            data = adv.manufacturer_data.get(APPLE_CID)
            if data:
                raw = bytes(data)
                st = decode_proximity(raw, adv.rssi)
                if st:
                    st.address = dev.address.upper()
                    self.sig.advert.emit(st)
                elif len(raw) > 2 and raw[0] == 0x07 and raw[2] == 0x00:
                    # Reps send 07 0F 00 <model> <address> ... as the lid shuts.
                    self.sig.lid_closed.emit(dev.address.upper())

        async def devices_loop():
            # Separate from the scanner, so a scanner failure never hides the paired buds.
            fails = 0
            while True:
                try:
                    await self.refresh_devices()
                    fails = 0
                except Exception as e:
                    fails += 1
                    if fails in (1, 10) or fails % 60 == 0:
                        self.sig.log.emit(f"Can't read Bluetooth devices ({e}); retrying")
                await asyncio.sleep(2)

        asyncio.ensure_future(devices_loop())
        # The broadcast scan spots the case opening. Connected buds with AAP live stop
        # broadcasting anyway, so it pauses then: less radio time competing with audio.
        while True:
            if self.scan_paused:
                await asyncio.sleep(1)
                continue
            scanner = BleakScanner(on_adv)
            try:
                await scanner.start()
                while not self.scan_paused:
                    await asyncio.sleep(1)
            except Exception as e:  # adapter off, BlueZ restart, LE scan refused, ...
                self.sig.log.emit(f"Scanner stopped ({e}); retrying in 5 s")
                await asyncio.sleep(5)
                try:
                    await self._find_adapter()
                except Exception:
                    pass
            finally:
                try:
                    await scanner.stop()
                except Exception:
                    pass

    async def _simulate(self):
        # Mimics the real reps: adverts for ~2 s after the lid opens, then they connect and
        # go quiet; closing the lid sends the short packet and they disconnect.
        levels = [80, 60, 50]
        script = ["advert"] * 2 + ["connected"] * 12 + ["lid_closed"] + ["closed"] * 10
        for step in script * 100:
            if step == "advert":
                self.sig.advert.emit(PodState(left=levels[0], right=levels[1], case=levels[2],
                                              case_charging=True, model="AirPods (simulated)",
                                              rssi=-45, source="advert", address="AA:BB:CC:DD:EE:FF"))
            elif step == "lid_closed":
                self.sig.lid_closed.emit("AA:BB:CC:DD:EE:FF")
            self.sig.devices.emit([{"path": "/sim", "mac": "AA:BB:CC:DD:EE:FF", "name": "AirPods",
                                    "paired": True, "connected": step == "connected", "trusted": True,
                                    "icon": "audio-headphones", "battery": None, "uuids": []}])
            await asyncio.sleep(1)

    # ---- low-level D-Bus helpers
    async def _call(self, path, iface, member, signature="", body=None, dest="org.bluez"):
        from dbus_fast import Message, MessageType
        reply = await self.dbus.call(Message(destination=dest, path=path, interface=iface,
                                             member=member, signature=signature,
                                             body=body or []))
        if reply.message_type == MessageType.ERROR:
            raise RuntimeError(f"{member}: {reply.error_name} {reply.body[0] if reply.body else ''}")
        return reply.body

    async def _objects(self):
        (objs,) = await self._call("/", "org.freedesktop.DBus.ObjectManager", "GetManagedObjects")
        return objs

    async def _find_adapter(self):
        for path, ifaces in (await self._objects()).items():
            if "org.bluez.Adapter1" in ifaces:
                self.adapter = path
                return
        self.sig.log.emit("No Bluetooth adapter found")

    async def refresh_devices(self):
        out = []
        for path, ifaces in (await self._objects()).items():
            d = ifaces.get("org.bluez.Device1")
            if not d:
                continue
            v = {k: x.value for k, x in d.items()}
            name = v.get("Alias") or v.get("Name") or ""
            icon = v.get("Icon", "")
            uuids = v.get("UUIDs", [])
            audio = icon.startswith("audio") or "0000110b-0000-1000-8000-00805f9b34fb" in uuids
            if not (audio or "pod" in name.lower()):
                continue
            bat = ifaces.get("org.bluez.Battery1", {}).get("Percentage")
            out.append({"path": path, "mac": v.get("Address", ""), "name": name,
                        "paired": v.get("Paired", False), "connected": v.get("Connected", False),
                        "trusted": v.get("Trusted", False), "icon": icon, "uuids": uuids,
                        "rssi": v.get("RSSI"), "battery": bat.value if bat else None})
        self.sig.devices.emit(out)

    # ---- actions (called via submit())
    async def set_discovery(self, on: bool):
        from dbus_fast import Variant
        if on and not self.discovering:
            await self._call(self.adapter, "org.bluez.Adapter1", "SetDiscoveryFilter", "a{sv}",
                             [{"Transport": Variant("s", "auto")}])
            await self._call(self.adapter, "org.bluez.Adapter1", "StartDiscovery")
            self.discovering = True
            self.sig.log.emit("Searching for devices in pairing mode...")
        elif not on and self.discovering:
            self.discovering = False
            try:
                await self._call(self.adapter, "org.bluez.Adapter1", "StopDiscovery")
            except RuntimeError:
                pass
            self.sig.log.emit("Search stopped")

    async def pair(self, path):
        await self._ensure_agent()
        self.sig.log.emit("Pairing...")
        await self._call(path, "org.bluez.Device1", "Pair")
        await self.set_prop(path, "Trusted", True)
        self.sig.log.emit("Paired and trusted. Connecting...")
        await self.connect(path)

    async def pair_nearby(self, mac: str, timeout=60):
        """Pair the AirPods whose case just opened (seen in a broadcast from `mac`).
        Reps broadcast with their real address; real AirPods use a random one, so fall back
        to the only unpaired AirPods-like device a search finds."""
        started = not self.discovering
        try:
            if started:
                await self.set_discovery(True)
            t0 = time.monotonic()
            path = None
            while time.monotonic() - t0 < timeout and not path:
                cands = []
                for p, ifaces in (await self._objects()).items():
                    d = ifaces.get("org.bluez.Device1")
                    if not d:
                        continue
                    v = {k: x.value for k, x in d.items()}
                    if v.get("Paired"):
                        continue
                    classic = "Class" in v      # seen over BR/EDR (audio), not just BLE
                    if v.get("Address", "").upper() == mac and (classic or time.monotonic() - t0 > 15):
                        path = p
                        break
                    if classic and "pod" in (v.get("Alias") or v.get("Name") or "").lower():
                        cands.append((p, v.get("Address", "").upper()))
                if not path and len(cands) == 1:
                    path, mac = cands[0]
                if not path:
                    await asyncio.sleep(1)
            if not path:
                raise RuntimeError("AirPods not found. Hold the button on the back of the case "
                                   "until the light flashes white, then try again.")
            if started:
                await self.set_discovery(False)
                started = False
            await self.pair(path)
            self.sig.pair_done.emit(mac, "")
        except Exception as e:
            self.sig.pair_done.emit("", str(e))
        finally:
            if started:
                await self.set_discovery(False)

    async def connect(self, path):
        await self._call(path, "org.bluez.Device1", "Connect")
        self.sig.log.emit("Connected")
        await self.refresh_devices()

    async def disconnect(self, path):
        await self._call(path, "org.bluez.Device1", "Disconnect")
        self.sig.log.emit("Disconnected")
        await self.refresh_devices()

    async def forget(self, path):
        await self._call(self.adapter, "org.bluez.Adapter1", "RemoveDevice", "o", [path])
        self.sig.log.emit("Device removed")
        await self.refresh_devices()

    async def set_prop(self, path, prop, value):
        from dbus_fast import Variant
        sig = "b" if isinstance(value, bool) else "s"
        await self._call(path, "org.freedesktop.DBus.Properties", "Set", "ssv",
                         ["org.bluez.Device1", prop, Variant(sig, value)])

    async def _ensure_agent(self):
        """Register a Just-Works agent so pairing doesn't wait on a desktop prompt."""
        if getattr(self, "_agent", None):
            return
        from dbus_fast.service import ServiceInterface, method

        class Agent(ServiceInterface):
            def __init__(self):
                super().__init__("org.bluez.Agent1")

            @method()
            def Release(self): pass

            @method()
            def RequestConfirmation(self, device: "o", passkey: "u"): pass

            @method()
            def RequestAuthorization(self, device: "o"): pass

            @method()
            def AuthorizeService(self, device: "o", uuid: "s"): pass

            @method()
            def Cancel(self): pass

        self._agent = Agent()
        self.dbus.export("/airpods_manager/agent", self._agent)
        await self._call("/org/bluez", "org.bluez.AgentManager1", "RegisterAgent", "os",
                         ["/airpods_manager/agent", "NoInputNoOutput"])

    async def race_probe(self, mac_hint: str):
        """Read-only Airoha check: find an Airoha GATT service and ask for the SDK version."""
        from bleak import BleakClient, BleakScanner
        self.sig.race_info.emit("Scanning for an Airoha BLE service (10 s)...")
        found = await BleakScanner.discover(timeout=10, return_adv=True,
                                            service_uuids=[AIROHA_SERVICE])
        cands = [d for d, a in found.values()]
        if not cands:
            # Some firmwares don't advertise the UUID; try the classic address over LE.
            cands = [mac_hint] if mac_hint else []
        if not cands:
            self.sig.race_info.emit("No Airoha RACE service found (open the case, buds connected).")
            return
        for target in cands:
            try:
                async with BleakClient(target, timeout=10) as c:
                    if not c.services.get_service(AIROHA_SERVICE):
                        continue
                    replies = asyncio.Queue()
                    await c.start_notify(AIROHA_RX, lambda _h, d: replies.put_nowait(bytes(d)))
                    lines = [f"Airoha RACE service found on {getattr(target, 'address', target)}"]
                    for name, cid in (("SDK version", RACE_READ_SDK_VERSION),
                                      ("Build version", RACE_GET_BUILD_VERSION)):
                        await c.write_gatt_char(AIROHA_TX, race_packet(cid), response=True)
                        try:
                            r = await asyncio.wait_for(replies.get(), 3)
                            text = r[6:].decode("utf-8", "replace").strip("\x00 ")
                            lines.append(f"{name}: {text or r.hex(' ')}")
                        except asyncio.TimeoutError:
                            lines.append(f"{name}: no reply")
                    self.sig.race_info.emit("\n".join(lines))
                    return
            except Exception as e:
                self.sig.race_info.emit(f"{getattr(target, 'address', target)}: {e}")
        self.sig.race_info.emit("Airoha service not reachable over BLE on this device.")


# --------------------------------------------------------------------------- AAP client
class AapClient:
    """Apple Accessory Protocol over L2CAP. Works on real AirPods; on reps it may be refused."""

    def __init__(self, bus: Bus):
        self.sig = bus
        self.sock = None
        self.mac = None
        self.stop = threading.Event()
        self.thread = None
        self.unsupported = set()   # MACs that refused AAP on this connection
        self.known_good = set()    # MACs that have spoken AAP before: always retry these
        self.fails = {}            # MAC -> failed attempts in a row
        self.retry_at = 0.0
        # The ear message lists primary, secondary - not left, right. The battery message
        # lists the primary bud first, so its order tells us which side is primary.
        self._reset_session()

    def _reset_session(self):
        """Forget everything learned from the last connection. Called when a link opens and
        when it drops, so stale ear/in-case values never carry into the next session."""
        self.primary_left = False
        self.last_ear = None
        # In-case state per bud. Rep buds never send ear value 2 ("in case"); instead the
        # battery message marks a bud in the case as charging (01) or not connected (04),
        # and a bud out of the case as discharging (02).
        # Until the buds say otherwise, assume both are in the case: the case was just
        # opened with them inside, which is how a connection usually starts.
        self.in_case = {"left": True, "right": True}
        self.features_sent = False

    def running(self):
        return self.thread is not None and self.thread.is_alive()

    def start(self, mac):
        if self.running() or mac in self.unsupported or time.monotonic() < self.retry_at:
            return
        self.mac = mac
        self.stop.clear()
        self.thread = threading.Thread(target=self._run, daemon=True)
        self.thread.start()

    def close(self):
        self.stop.set()
        if self.sock:
            try:
                self.sock.close()
            except OSError:
                pass

    def send(self, data: bytes):
        if self.sock:
            try:
                self.sock.send(data)
            except OSError as e:
                self.sig.log.emit(f"AAP send failed: {e}")

    def set_noise(self, mode: int):
        self.set_control(0x0D, mode)

    def set_control(self, ident: int, d1: int, d2: int = 0):
        """Control command (op 0x09): [identifier, data1, data2, 0, 0]."""
        self.send(bytes([0x04, 0, 0x04, 0, 0x09, 0, ident & 0xFF, d1 & 0xFF, d2 & 0xFF, 0, 0]))

    def rename(self, name: str):
        n = name.encode()[:32]
        self.send(bytes([0x04, 0, 0x04, 0, 0x1A, 0, 0x01, len(n), 0]) + n)

    def _run(self):
        self._reset_session()
        try:
            s = socket.socket(socket.AF_BLUETOOTH, socket.SOCK_SEQPACKET, socket.BTPROTO_L2CAP)
            s.settimeout(6)
            s.connect((self.mac, AAP_PSM))
        except OSError as e:
            self._failed(e.strerror or str(e))
            return
        self.sock = s
        try:
            s.send(AAP_HANDSHAKE)
            s.send(AAP_NOTIFY_ALL)
            s.settimeout(1)
            got_any = False
            deadline = time.monotonic() + 8
            self.sig.aap_state.emit("connected")
            while not self.stop.is_set():
                try:
                    pkt = s.recv(1024)
                except socket.timeout:
                    if not got_any and time.monotonic() > deadline:
                        self._failed("channel opened but no AAP replies")
                        return
                    continue
                if not pkt:
                    break
                if not got_any:
                    self.fails.pop(self.mac, None)
                    if self.mac not in self.known_good:
                        self.known_good.add(self.mac)
                        self.sig.aap_verified.emit(self.mac)
                got_any = True
                if AAP_LOG:
                    AAP_LOG.parent.mkdir(parents=True, exist_ok=True)
                    with AAP_LOG.open("a") as f:
                        f.write(f"{time.strftime('%H:%M:%S')} {pkt.hex(' ')}\n")
                self._parse(pkt)
        except OSError as e:
            self.sig.log.emit(f"AAP link closed: {e}")
        finally:
            self.sock = None
            try:
                s.close()
            except OSError:
                pass
            self._reset_session()
            if self.mac not in self.unsupported:
                self.sig.aap_state.emit("disconnected")

    def forget_failures(self, mac):
        """Called on disconnect: the write-off only lasts for one connection."""
        self.unsupported.discard(mac)
        self.fails.pop(mac, None)
        self.retry_at = 0.0

    def _failed(self, reason):
        """A connect attempt failed. Buds that just woke up often refuse the first try, so
        retry; only write a MAC off after 3 failures on one connection, and never one
        that has answered before."""
        n = self.fails[self.mac] = self.fails.get(self.mac, 0) + 1
        self.retry_at = time.monotonic() + 3
        if self.mac not in self.known_good and n >= 3:
            self.unsupported.add(self.mac)
            self.sig.aap_state.emit(f"unsupported: {reason}")
        else:
            self.sig.log.emit(f"AAP attempt {n} failed ({reason}); retrying")

    def _parse(self, p: bytes):
        if len(p) < 7 or p[:4] != b"\x04\x00\x04\x00":
            return
        op = p[4]
        if op == 0x04:                       # battery
            st = PodState(source="AAP")
            count, i = p[6], 7
            pods = [p[j] for j in range(7, min(len(p), 7 + 5 * count), 5) if p[j] in (0x02, 0x04)]
            if pods and (pods[0] == 0x04) != self.primary_left:
                self.primary_left = pods[0] == 0x04
                if self.last_ear:
                    self._emit_ear(*self.last_ear)
            for _ in range(count):
                if i + 3 >= len(p):
                    break
                kind, level, status = p[i], p[i + 2], p[i + 3]
                i += 5
                ok = status != 0x04          # 0x04 = disconnected
                charging = status == 0x01
                if kind == 0x04:
                    st.left, st.left_charging = (level if ok else None), charging
                    self.in_case["left"] = status != 0x02
                elif kind == 0x02:
                    st.right, st.right_charging = (level if ok else None), charging
                    self.in_case["right"] = status != 0x02
                elif kind == 0x08:
                    st.case, st.case_charging = (level if ok else None), charging
            self.sig.aap_battery.emit(st)
            self._emit_ear(*(self.last_ear or (None, None)))
        elif op == 0x06 and len(p) >= 8:     # ear detection: 0 in ear, 1 out, 2 in case
            self.last_ear = (p[6], p[7])
            self._emit_ear(p[6], p[7])
        elif op == 0x09 and len(p) >= 8:     # control command / setting report
            ident, d1, d2 = p[6], p[7], (p[8] if len(p) > 8 else 0)
            if ident == 0x0D:
                self.sig.aap_noise.emit(d1)
            else:
                if not self.features_sent:
                    self.features_sent = True   # real AirPods: unlock adaptive / CA
                    self.send(AAP_FEATURES)
                self.sig.aap_setting.emit(ident, d1, d2)
        elif op == 0x1D:                     # device info: NUL-separated strings
            fields = [f.decode("utf-8", "replace") for f in p[6:].split(b"\x00")]
            fields = [f for f in fields if f and f.isprintable()]
            if len(fields) >= 3:
                self.sig.aap_info.emit(fields)
        elif op == 0x4B and len(p) >= 10:    # conversation awareness: wearer speaking
            self.sig.aap_speech.emit(p[9])

    def _emit_ear(self, primary, secondary):
        left, right = (primary, secondary) if self.primary_left else (secondary, primary)
        st = PodState(source="AAP-ear")
        # The battery status is the reliable in-case signal; the ear sensor can read "in ear"
        # while a bud sits in the case. Ear value 2 is what real AirPods send for "in case".
        st.left_in_case = bool(self.in_case["left"]) or left == 2
        st.right_in_case = bool(self.in_case["right"]) or right == 2
        # A bud in the case (charging) can't be in an ear, whatever its sensor says.
        st.left_in_ear = left == 0 and not st.left_in_case
        st.right_in_ear = right == 0 and not st.right_in_case
        self.sig.aap_battery.emit(st)


# --------------------------------------------------------------------------- GUI widgets
def battery_color(pct):
    if pct is None:
        return "#777"
    return "#d9534f" if pct <= 20 else "#f0ad4e" if pct <= 40 else "#5cb85c"


class BatteryCard(QFrame):
    def __init__(self, title):
        super().__init__()
        self.setFrameShape(QFrame.Shape.StyledPanel)
        lay = QVBoxLayout(self)
        self.title = QLabel(title)
        self.title.setAlignment(Qt.AlignmentFlag.AlignCenter)
        f = QFont()
        f.setPointSize(11)
        f.setBold(True)
        self.title.setFont(f)
        self.pct = QLabel("--")
        self.pct.setAlignment(Qt.AlignmentFlag.AlignCenter)
        f2 = QFont()
        f2.setPointSize(26)
        self.pct.setFont(f2)
        self.bar = QProgressBar()
        self.bar.setRange(0, 100)
        self.bar.setTextVisible(False)
        self.bar.setFixedHeight(10)
        self.extra = QLabel("")
        self.extra.setAlignment(Qt.AlignmentFlag.AlignCenter)
        for w in (self.title, self.pct, self.bar, self.extra):
            lay.addWidget(w)

    def set(self, pct, charging=False, extra=""):
        self.pct.setText("--" if pct is None else f"{pct}%")
        self.bar.setValue(pct or 0)
        self.bar.setStyleSheet(f"QProgressBar::chunk {{ background: {battery_color(pct)}; }}")
        bits = (["⚡ charging"] if charging else []) + ([extra] if extra else [])
        self.extra.setText("  ".join(bits))


def tray_icon(pct):
    pm = QPixmap(64, 64)
    pm.fill(Qt.GlobalColor.transparent)
    p = QPainter(pm)
    p.setRenderHint(QPainter.RenderHint.Antialiasing)
    p.setBrush(QColor(battery_color(pct)))
    p.setPen(Qt.PenStyle.NoPen)
    p.drawRoundedRect(4, 4, 56, 56, 14, 14)
    p.setPen(QColor("white"))
    f = QFont()
    f.setBold(True)
    f.setPixelSize(28 if pct is not None and pct < 100 else 22)
    p.setFont(f)
    p.drawText(pm.rect(), Qt.AlignmentFlag.AlignCenter, "?" if pct is None else str(pct))
    p.end()
    return QIcon(pm)


# --------------------------------------------------------------------------- case animation + popup
@functools.lru_cache(maxsize=256)
def _frame(path: str, crop: tuple | None, size: int, dpr: float) -> QPixmap:
    """Load, crop and scale one animation frame (shared between widgets, bounded memory)."""
    pm = QPixmap(path)
    if pm.isNull():
        return pm
    if crop:
        pm = pm.copy(*crop)
    pm = pm.scaled(int(size * dpr), int(size * dpr), Qt.AspectRatioMode.KeepAspectRatio,
                   Qt.TransformationMode.SmoothTransformation)
    pm.setDevicePixelRatio(dpr)
    return pm


class CaseAnimation(QLabel):
    """Plays the rendered case animation as a set of poses joined by clips.

    assets/animation.json lists clips; each joins pose "a" to pose "b". Poses:
    closed (lid shut, buds in), in (lid open, buds in), left / right (only that bud
    out) and both. To reach a target pose the widget plays the shortest chain of
    clips, forwards or backwards, and turns around mid-clip if the target changes.
    """
    arrived = pyqtSignal(str)
    ALIASES = {"open": "in", "out": "both"}

    def __init__(self, size=200):
        super().__init__()
        self.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.size_ = size
        self.dpr = QGuiApplication.primaryScreen().devicePixelRatio() if QGuiApplication.primaryScreen() else 1
        self.clips = {}                 # name -> (a, b, [paths in a->b order])
        interval, self.crop = 33, None
        try:
            meta = json.loads((ASSETS / "animation.json").read_text())
            interval = int(1000 / meta.get("fps", 30))
            self.crop = tuple(meta["crop"]) if meta.get("crop") else None
            for name, c in meta["clips"].items():
                step = -1 if c["from"] > c["to"] else 1
                paths = [str(ASSETS / c["dir"] / f"{n:04d}.png") for n in range(c["from"], c["to"] + step, step)]
                if all(os.path.exists(x) for x in paths):
                    self.clips[name] = (c["a"], c["b"], paths)
        except (OSError, ValueError, KeyError, TypeError):
            self.clips = {}
        self._distances()
        self.setVisible(bool(self.clips))
        if self.clips:
            r = self._pix(next(iter(self.clips.values()))[2][0]).deviceIndependentSize()
            self.setFixedSize(int(r.width()), int(r.height()))
        start = next((n for n, (a, b, _p) in self.clips.items() if a == "closed"), None)
        self.clip, self.idx = start, 0  # current clip and frame index within it
        self.target = "closed"
        self.goal = "closed"            # name reported by arrived()
        self.timer = QTimer(self, interval=interval, timeout=self._step)
        self.hold = QTimer(self, singleShot=True, timeout=lambda: self.set_sides(True, True, _auto=True))
        self._then_out = False
        self._dir = 1
        self._render()

    # ---- graph helpers
    def _distances(self):
        nodes = {x for a, b, _p in self.clips.values() for x in (a, b)}
        inf = float("inf")
        self.dist = {u: {v: (0 if u == v else inf) for v in nodes} for u in nodes}
        for a, b, paths in self.clips.values():
            w = len(paths) - 1
            self.dist[a][b] = min(self.dist[a][b], w)
            self.dist[b][a] = min(self.dist[b][a], w)
        for k in nodes:
            for u in nodes:
                for v in nodes:
                    if self.dist[u][k] + self.dist[k][v] < self.dist[u][v]:
                        self.dist[u][v] = self.dist[u][k] + self.dist[k][v]

    def _d(self, u, v):
        return self.dist.get(u, {}).get(v, float("inf"))

    def node(self):
        """The pose we're exactly at, or None when between poses."""
        if not self.clip:
            return None
        a, b, paths = self.clips[self.clip]
        return a if self.idx == 0 else b if self.idx == len(paths) - 1 else None

    def _pix(self, path):
        return _frame(path, self.crop, self.size_, self.dpr)

    # ---- public API
    def jump(self, pose):
        pose = self.ALIASES.get(pose, pose)
        self.timer.stop()
        self.hold.stop()
        self._then_out = False
        for name, (a, b, paths) in self.clips.items():
            if pose in (a, b):
                self.clip, self.idx = name, (0 if pose == a else len(paths) - 1)
                break
        self.target = self.goal = pose
        self._render()

    def open_lid(self):
        self.jump("closed")
        self._go("in", "open")

    def play_full(self, hold_s):
        """No ear detection: open the lid, pause hold_s seconds, then both buds come out."""
        self.open_lid()
        self.hold.setInterval(int(hold_s * 1000))
        self._then_out = True

    def set_sides(self, left_out, right_out, _auto=False):
        """Show the pose for which buds are out of the case."""
        if self.goal == "closed" and not _auto:
            return                      # lid is closing (or closed): ignore
        if not _auto:
            self.hold.stop()
            self._then_out = False
        pose = {(False, False): "in", (True, False): "left", (False, True): "right", (True, True): "both"}
        self._go(pose[(bool(left_out), bool(right_out))], "open")

    def play_to(self, pose):
        """Used for 'closed' when the lid shuts. Out-of-case poses already show a closed lid,
        so only the buds-in pose animates back to closed."""
        pose = self.ALIASES.get(pose, pose)
        self.hold.stop()
        self._then_out = False
        if pose == "closed" and self.target in ("left", "right", "both"):
            self._go(self.target, "closed")
        else:
            self._go(pose, pose)

    def busy(self):
        """True while frames are playing or the lid is pausing before a pull-out."""
        return self.timer.isActive() or self.hold.isActive()

    def pose(self):
        """The pose being shown or headed for."""
        return self.target

    def duration(self, hold_s=0.0):
        """Seconds for closed -> both buds out (plus a pause)."""
        frames = self._d("closed", "both")
        return (0 if frames == float("inf") else frames) * self.timer.interval() / 1000 + hold_s

    # ---- internals
    def _go(self, pose, goal):
        self.target, self.goal = pose, goal
        if not self._check_arrived() and not self.timer.isActive():
            self.timer.start()

    def _check_arrived(self):
        if self.clips and self.node() != self.target and self._reachable():
            return False
        self.timer.stop()
        if self.target == "in" and self._then_out:
            self._then_out = False
            self.hold.start()
        self.arrived.emit(self.goal)
        return True

    def _reachable(self):
        a, b, _p = self.clips[self.clip]
        return min(self._d(a, self.target), self._d(b, self.target)) < float("inf")

    def _step(self):
        a, b, paths = self.clips[self.clip]
        last = len(paths) - 1
        here = self.node()
        if here is not None and here != self.target:
            # At a pose: take the first clip of the shortest route to the target.
            best = None
            for name, (ca, cb, cp) in self.clips.items():
                if here not in (ca, cb):
                    continue
                other = cb if here == ca else ca
                cost = len(cp) - 1 + self._d(other, self.target)
                if best is None or cost < best[0]:
                    best = (cost, name, 0 if here == ca else len(cp) - 1)
            if best:
                self.clip, self.idx = best[1], best[2]
                a, b, paths = self.clips[self.clip]
                last = len(paths) - 1
            self._dir = 1 if self.idx == 0 else -1          # leave the pose along that clip
        else:
            # Between poses: head for whichever end of this clip is closer to the target
            # (ties keep the current direction).
            via_a = self.idx + self._d(a, self.target)
            via_b = (last - self.idx) + self._d(b, self.target)
            if via_a != via_b:
                self._dir = -1 if via_a < via_b else 1
        self.idx = max(0, min(self.idx + self._dir, last))
        self._render()
        self._check_arrived()

    def _render(self):
        if self.clip:
            self.setPixmap(self._pix(self.clips[self.clip][2][self.idx]))


class BatteryRing(QWidget):
    def __init__(self, title):
        super().__init__()
        self.title = title
        self.pct = None
        self.charging = False
        self.note = ""
        self.setFixedSize(84, 104)

    def set(self, pct, charging=False, note=""):
        self.pct, self.charging, self.note = pct, charging, note
        self.update()

    def paintEvent(self, _e):
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        r = QRectF(12, 4, 60, 60)
        p.setPen(QPen(QColor(255, 255, 255, 40), 6))
        p.drawEllipse(r)
        if self.pct is not None:
            p.setPen(QPen(QColor(battery_color(self.pct)), 6, cap=Qt.PenCapStyle.RoundCap))
            p.drawArc(r, 90 * 16, -int(360 * 16 * self.pct / 100))
        p.setPen(QColor("white"))
        f = QFont()
        f.setPixelSize(15)
        f.setBold(True)
        p.setFont(f)
        text = "--" if self.pct is None else f"{self.pct}%"
        p.drawText(r, Qt.AlignmentFlag.AlignCenter, text)
        if self.charging:
            f.setPixelSize(13)
            p.setFont(f)
            p.setPen(QColor("#f5d142"))
            p.drawText(QRectF(12, 42, 60, 18), Qt.AlignmentFlag.AlignCenter, "⚡")
        f.setPixelSize(12)
        f.setBold(False)
        p.setFont(f)
        p.setPen(QColor(220, 220, 220))
        p.drawText(QRectF(0, 68, 84, 16), Qt.AlignmentFlag.AlignCenter, self.title)
        if self.note:
            p.setPen(QColor(150, 200, 255))
            p.drawText(QRectF(0, 85, 84, 16), Qt.AlignmentFlag.AlignCenter, self.note)
        p.end()


class TrayPopup(QWidget):
    """Frameless, always-on-top card shown next to the tray (like the iPhone pop-up)."""

    def __init__(self, owner):
        # Bypass the window manager (like a tooltip / notification bubble): KWin then never
        # lists it in the taskbar or flags the app as "demanding attention" when it appears.
        super().__init__(None, Qt.WindowType.Tool | Qt.WindowType.FramelessWindowHint
                         | Qt.WindowType.WindowStaysOnTopHint | Qt.WindowType.WindowDoesNotAcceptFocus
                         | Qt.WindowType.X11BypassWindowManagerHint)
        self.owner = owner
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)
        self.setWindowTitle(APP_NAME)
        self.setStyleSheet("QLabel { color: white; } QPushButton { color: white; background: rgba(255,255,255,30);"
                           " border: none; border-radius: 8px; padding: 5px 12px; }"
                           " QPushButton:hover { background: rgba(255,255,255,55); }"
                           " QPushButton#x { background: transparent; font-size: 15px; padding: 0 4px; }")
        v = QVBoxLayout(self)
        v.setContentsMargins(18, 12, 18, 16)
        top = QHBoxLayout()
        self.title = QLabel("AirPods")
        f = QFont()
        f.setPixelSize(17)
        f.setBold(True)
        self.title.setFont(f)
        x = QPushButton("✕", objectName="x")
        x.clicked.connect(self.hide)
        top.addWidget(self.title, 1)
        top.addWidget(x)
        v.addLayout(top)
        self.anim = CaseAnimation(250)
        self.anim.arrived.connect(self._arrived)
        v.addWidget(self.anim, 0, Qt.AlignmentFlag.AlignHCenter)
        rings = QHBoxLayout()
        self.ring_l, self.ring_c, self.ring_r = BatteryRing("Left"), BatteryRing("Case"), BatteryRing("Right")
        for r in (self.ring_l, self.ring_c, self.ring_r):
            rings.addWidget(r)
        v.addLayout(rings)
        self.warn = QLabel("")
        self.warn.setStyleSheet("color: #ff8a80; font-weight: bold;")
        self.warn.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.warn.hide()
        v.addWidget(self.warn)
        bottom = QHBoxLayout()
        self.status = QLabel("")
        self.status.setStyleSheet("color: #bbb;")
        self.btn_conn = QPushButton("Connect")
        self.btn_conn.clicked.connect(owner._toggle_connection)
        more = QPushButton("Settings")
        more.clicked.connect(lambda: (self.hide(), owner.showNormal(), owner.raise_(), owner.activateWindow()))
        bottom.addWidget(self.status, 1)
        bottom.addWidget(self.btn_conn)
        bottom.addWidget(more)
        v.addLayout(bottom)
        self.setFixedWidth(330)
        self.hide_timer = QTimer(self, singleShot=True, timeout=self._auto_hide)
        self.closing = False
        self.hide_pending = False    # auto-hide came due mid-animation; hide once it finishes

    def paintEvent(self, _e):
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        p.setPen(QPen(QColor(255, 255, 255, 35), 1))
        p.setBrush(QColor(28, 30, 36, 240))
        p.drawRoundedRect(QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5), 18, 18)
        p.end()

    # ---- content
    def refresh(self, st, device, ear=(None, None)):
        ear_note = lambda v: "in ear" if v else ""
        if st:
            self.title.setText((device or {}).get("name") or st.model or "AirPods")
            self.ring_l.set(st.left, st.left_charging, ear_note(ear[0]))
            self.ring_r.set(st.right, st.right_charging, ear_note(ear[1]))
            self.ring_c.set(st.case, st.case_charging)
        else:
            self.title.setText((device or {}).get("name") or "AirPods")
            for r in (self.ring_l, self.ring_c, self.ring_r):
                r.set(None)
        if not device or not device.get("paired"):
            if self.owner.pairing:
                self.status.setText("Pairing...")
                self.btn_conn.hide()
            elif self.owner.can_pair():
                self.status.setText("Not paired")
                self.btn_conn.setText("Pair")
                self.btn_conn.show()
            else:
                self.status.setText("Not paired")
                self.btn_conn.hide()
        else:
            self.status.setText("Connected" if device["connected"] else
                                "Open the case to see battery" if not st else "Not connected")
            self.btn_conn.setText("Disconnect" if device["connected"] else "Connect")
            self.btn_conn.show()

    def set_warning(self, text):
        self.warn.setText(text)
        self.warn.setVisible(bool(text))
        self.adjustSize()

    # ---- showing / hiding
    def present(self, case_open=True, auto_hide=True, pose=None):
        """Show the popup. With the case open, play lid-open -> pause -> buds-out.
        With pose given, show that pose still (the caller animates from it)."""
        self.closing = False
        self.hide_pending = False
        extra = 0
        if not self.isVisible():
            self.adjustSize()
            self._place()
            self.show()
            if pose:
                self.anim.jump(pose)
            elif case_open:
                extra = self.owner._start_anim(self.anim)
            else:
                self.anim.jump("closed")
        if auto_hide and not self.underMouse():
            self.hide_timer.start(int((self.owner.cfg["popup_seconds"] + extra) * 1000))
        else:
            self.hide_timer.stop()

    def case_closed(self):
        if self.isVisible():
            self.closing = True
            self.hide_timer.stop()
            self.anim.play_to("closed")

    def _auto_hide(self):
        # Never vanish mid-animation (or while the pointer is on it): wait until it's done.
        if self.anim.busy() or self.underMouse():
            self.hide_pending = True
            return
        self.hide()

    def _arrived(self, pose):
        if pose == "closed" and self.closing:
            QTimer.singleShot(600, self._finish_close)
        elif self.hide_pending and not self.closing and not self.underMouse():
            self.hide_pending = False
            self.hide_timer.start(2500)  # let the final pose sit for a moment

    def _finish_close(self):
        if self.closing:
            self.closing = False
            self.hide()

    def hideEvent(self, e):
        self.hide_timer.stop()
        self.hide_pending = False
        self.set_warning("")
        super().hideEvent(e)

    def enterEvent(self, e):
        self.hide_timer.stop()
        self.hide_pending = False
        super().enterEvent(e)

    def leaveEvent(self, e):
        if not self.closing:
            self.hide_timer.start(4000)
        super().leaveEvent(e)

    def _place(self):
        screen = QGuiApplication.screenAt(QCursor.pos()) or QGuiApplication.primaryScreen()
        g = screen.availableGeometry()
        m = 12
        w, h = self.width(), self.sizeHint().height()
        pos = self.owner.cfg.get("popup_position", "bottom-right")
        x = {"left": g.left() + m, "center": g.center().x() - w // 2}.get(pos.split("-")[1], g.right() - w - m)
        y = g.top() + m if pos.startswith("top") else g.bottom() - h - m
        self.move(QPoint(x, y))


# --------------------------------------------------------------------------- main window
class MainWindow(QMainWindow):
    def __init__(self, simulate=False):
        super().__init__()
        self.cfg = load_config()
        self.simulate = simulate
        self.setWindowTitle(APP_NAME)
        self.setWindowIcon(QIcon.fromTheme("audio-headphones"))
        self.resize(620, 520)

        self.sig = Bus()
        self.bt = BluetoothWorker(self.sig, simulate)
        self.aap = AapClient(self.sig)
        self.aap.known_good.update(m.upper() for m in self.cfg.get("aap_macs", []))
        if LEVELS_FILE.exists():   # levels saved from AAP: those buds have answered before
            try:
                self.aap.known_good.add(json.loads(LEVELS_FILE.read_text())["mac"].upper())
            except (OSError, ValueError, KeyError, AttributeError):
                pass
        self.devices = []
        self.state = None            # latest PodState (merged)
        self.last_advert = 0.0
        self.aap_live = False
        self.pairing = False
        self.ear = (None, None)
        self.known = self._load_levels()     # side -> last AAP level
        # Fresh start: assume the buds are charging in the case until they report.
        self.known_chg = {"left": True, "right": True, "case": None}
        self.notified_low = set()
        self.case_visible = False    # adverts are arriving (case open or buds out)
        self.buds_out = None         # (left out of case, right out of case) from AAP, if known
        self.popup = TrayPopup(self)

        tabs = QTabWidget()
        tabs.addTab(self._battery_tab(), "Battery")
        tabs.addTab(self._pairing_tab(), "Pairing")
        tabs.addTab(self._settings_tab(), "Settings")
        tabs.addTab(self._device_tab(), "Device")
        self.setCentralWidget(tabs)

        self._tray()
        self.sig.advert.connect(self.on_advert)
        self.sig.lid_closed.connect(self.on_lid_closed)
        self.sig.devices.connect(self.on_devices)
        self.sig.log.connect(self.log)
        self.sig.aap_state.connect(self.on_aap_state)
        self.sig.aap_verified.connect(self._aap_verified)
        self.sig.aap_battery.connect(self.on_aap_battery)
        self.sig.aap_noise.connect(self.on_aap_noise)
        self.sig.aap_setting.connect(self.on_aap_setting)
        self.sig.aap_info.connect(self.on_aap_info)
        self.sig.aap_speech.connect(self.on_aap_speech)
        self.sig.race_info.connect(lambda t: self.race_out.append(t))
        self.sig.pair_done.connect(self.on_pair_done)

        self.tick = QTimer(self, interval=1000, timeout=self.on_tick)
        self.tick.start()
        self.bt.start()

    # ---- tabs
    def _battery_tab(self):
        w = QWidget()
        v = QVBoxLayout(w)
        self.model_lbl = QLabel("Open the case near this computer...")
        self.model_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        f = QFont()
        f.setPointSize(13)
        self.model_lbl.setFont(f)
        v.addWidget(self.model_lbl)
        self.main_anim = CaseAnimation(180)
        v.addWidget(self.main_anim, 0, Qt.AlignmentFlag.AlignHCenter)
        row = QHBoxLayout()
        self.card_l, self.card_r, self.card_c = BatteryCard("Left"), BatteryCard("Right"), BatteryCard("Case")
        for c in (self.card_l, self.card_c, self.card_r):
            row.addWidget(c)
        v.addLayout(row)
        self.src_lbl = QLabel("")
        self.src_lbl.setStyleSheet("color: gray")
        self.src_lbl.setWordWrap(True)
        v.addWidget(self.src_lbl)
        self.conn_lbl = QLabel("")
        v.addWidget(self.conn_lbl)
        v.addStretch(1)
        return w

    def _pairing_tab(self):
        w = QWidget()
        v = QVBoxLayout(w)
        help_ = QLabel("To pair: put both buds in the case, open the lid, and hold the case button "
                       "until the light flashes white. Then press <b>Search</b> and pair the device "
                       "that appears.")
        help_.setWordWrap(True)
        v.addWidget(help_)
        self.dev_list = QListWidget()
        self.dev_list.currentRowChanged.connect(self._update_buttons)
        v.addWidget(self.dev_list, 1)
        row = QHBoxLayout()
        self.btn_search = QPushButton("Search", checkable=True)
        self.btn_search.toggled.connect(lambda on: self.bt.submit(self.bt.set_discovery(on)))
        self.btn_pair = QPushButton("Pair")
        self.btn_conn = QPushButton("Connect")
        self.btn_disc = QPushButton("Disconnect")
        self.btn_use = QPushButton("Use as my AirPods")
        self.btn_forget = QPushButton("Forget")
        self.btn_pair.clicked.connect(lambda: self._act("pair"))
        self.btn_conn.clicked.connect(lambda: self._act("connect"))
        self.btn_disc.clicked.connect(lambda: self._act("disconnect"))
        self.btn_forget.clicked.connect(lambda: self._act("forget"))
        self.btn_use.clicked.connect(self._use_device)
        for b in (self.btn_search, self.btn_pair, self.btn_conn, self.btn_disc, self.btn_use, self.btn_forget):
            row.addWidget(b)
        v.addLayout(row)
        self.log_box = QTextEdit(readOnly=True)
        self.log_box.setMaximumHeight(110)
        v.addWidget(self.log_box)
        self._update_buttons()
        return w

    def _settings_tab(self):
        w = QWidget()
        v = QVBoxLayout(w)

        g = QGroupBox("Earbud settings")
        f = QFormLayout(g)
        self.noise = QComboBox()
        for k, name in NOISE_MODES.items():
            self.noise.addItem(name, k)
        self.noise.activated.connect(lambda _i: self.aap.set_noise(self.noise.currentData()))
        f.addRow("Noise control:", self.noise)
        nrow = QHBoxLayout()
        self.name_edit = QLineEdit()
        self.name_edit.setPlaceholderText("New name")
        self.btn_rename = QPushButton("Rename")
        self.btn_rename.clicked.connect(self._rename)
        nrow.addWidget(self.name_edit)
        nrow.addWidget(self.btn_rename)
        f.addRow("Name:", nrow)
        self.profile = QComboBox()
        self.profile.activated.connect(self._set_profile)
        f.addRow("Audio profile:", self.profile)
        self.aap_lbl = QLabel("AAP: not connected")
        self.aap_lbl.setWordWrap(True)
        self.aap_lbl.setStyleSheet("color: gray")
        f.addRow(self.aap_lbl)
        v.addWidget(g)

        # Filled from the settings the connected buds report (real AirPods); hidden otherwise.
        self.aap_box = QGroupBox("AirPods settings (experimental)")
        self.aap_form = QFormLayout(self.aap_box)
        self.aap_box.hide()
        v.addWidget(self.aap_box)
        self.aap_settings = {}       # id -> [d1, d2], as reported by the buds
        self.aap_info_fields = None
        self._aap_ids_shown = None
        self._aap_updaters = []
        self._aap_logged = False
        self.ducked = None

        g2 = QGroupBox("App behaviour")
        f2 = QFormLayout(g2)
        self.cb_auto = QCheckBox("Connect automatically when the case is opened")
        self.cb_popup = QCheckBox("Show the popup when the case is opened")
        self.cb_aap = QCheckBox("Use AAP (Apple protocol) when the buds support it")
        self.cb_min = QCheckBox("Start minimized to tray")
        self.cb_autostart = QCheckBox("Start on login")
        self.cb_autostart.setChecked(AUTOSTART_FILE.exists())
        self.sp_low = QSpinBox(suffix=" %", minimum=0, maximum=50, singleStep=5)
        self.sp_rssi = QSpinBox(suffix=" dBm", minimum=-100, maximum=-30)
        self.sp_rssi.setToolTip("Adverts weaker than this are ignored, so other people's AirPods don't show up.")
        for cb, key in ((self.cb_auto, "auto_connect"), (self.cb_popup, "case_open_popup"),
                        (self.cb_aap, "use_aap"), (self.cb_min, "start_minimized")):
            cb.setChecked(self.cfg[key])
            cb.toggled.connect(lambda on, k=key: self._set_cfg(k, on))
            f2.addRow(cb)
        f2.addRow(self.cb_autostart)
        self.cb_autostart.toggled.connect(self._autostart)
        self.sp_low.setValue(self.cfg["low_battery"])
        self.sp_low.valueChanged.connect(lambda x: self._set_cfg("low_battery", x))
        f2.addRow("Low battery warning at:", self.sp_low)
        self.pos_combo = QComboBox()
        for key, label in (("bottom-right", "Bottom right"), ("bottom-center", "Bottom centre"),
                           ("bottom-left", "Bottom left"), ("top-right", "Top right"),
                           ("top-center", "Top centre"), ("top-left", "Top left")):
            self.pos_combo.addItem(label, key)
        self.pos_combo.setCurrentIndex(max(0, self.pos_combo.findData(self.cfg["popup_position"])))
        self.pos_combo.activated.connect(lambda _i: (self._set_cfg("popup_position", self.pos_combo.currentData()),
                                                     self.popup.hide(), self._show_popup()))
        f2.addRow("Popup position:", self.pos_combo)
        self.sp_hold = QDoubleSpinBox(suffix=" s", minimum=0, maximum=30, singleStep=0.5, decimals=1)
        self.sp_hold.setValue(self.cfg["lid_hold"])
        self.sp_hold.setToolTip("Only used when the buds don't report whether they're in the case (no AAP):\n"
                                "how long the animation pauses on the open lid before both buds come out.")
        self.sp_hold.valueChanged.connect(lambda x: self._set_cfg("lid_hold", x))
        f2.addRow("Pause on open lid (no ear detection):", self.sp_hold)
        self.sp_secs = QSpinBox(suffix=" s", minimum=3, maximum=60)
        self.sp_secs.setValue(self.cfg["popup_seconds"])
        self.sp_secs.valueChanged.connect(lambda x: self._set_cfg("popup_seconds", x))
        f2.addRow("Hide popup after:", self.sp_secs)
        self.sp_rssi.setValue(self.cfg["rssi_threshold"])
        self.sp_rssi.valueChanged.connect(lambda x: self._set_cfg("rssi_threshold", x))
        f2.addRow("Signal threshold:", self.sp_rssi)
        v.addWidget(g2)
        v.addStretch(1)
        self._update_settings_enabled()
        return w

    def _device_tab(self):
        w = QWidget()
        v = QVBoxLayout(w)
        self.info = QLabel("No device selected")
        self.info.setWordWrap(True)
        self.info.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        v.addWidget(self.info)
        b = QPushButton("Probe Airoha chip (read-only firmware query)")
        b.clicked.connect(lambda: self.bt.submit(self.bt.race_probe(self.cfg["device_mac"])))
        v.addWidget(b)
        self.race_out = QTextEdit(readOnly=True)
        v.addWidget(self.race_out, 1)
        return w

    def _tray(self):
        self.tray = QSystemTrayIcon(tray_icon(None), self)
        m = QMenu()
        self.tray_status = QAction("No AirPods seen", m, enabled=False)
        m.addAction(self.tray_status)
        m.addSeparator()
        m.addAction("Show popup", self._show_popup)
        m.addAction("Settings…", self.showNormal)
        self.tray_conn = m.addAction("Connect / Disconnect", self._toggle_connection)
        m.addSeparator()
        m.addAction("Quit", QApplication.quit)
        self.tray.setContextMenu(m)
        self.tray.activated.connect(self._tray_clicked)
        self.tray.show()

    def _tray_clicked(self, reason):
        if reason == QSystemTrayIcon.ActivationReason.Trigger:
            if self.popup.isVisible():
                self.popup.hide()
            else:
                self._show_popup()
        elif reason == QSystemTrayIcon.ActivationReason.MiddleClick:
            self.showNormal()

    def _show_popup(self, auto_hide=False):
        self.popup.refresh(self.state, self.my_device(), self.ear)
        self.popup.present(self.case_visible, auto_hide=auto_hide)

    # ---- helpers
    def log(self, text):
        self.log_box.append(time.strftime("%H:%M:%S ") + text)

    def _set_cfg(self, key, value):
        self.cfg[key] = value
        save_config(self.cfg)
        if key == "use_aap" and not value:
            self.aap.close()

    def _autostart(self, on):
        if on:
            AUTOSTART_FILE.parent.mkdir(parents=True, exist_ok=True)
            launcher = Path(__file__).resolve().parent / "airpods-manager"
            AUTOSTART_FILE.write_text(
                f"[Desktop Entry]\nType=Application\nName={APP_NAME}\n"
                f"Exec={launcher} --minimized\nIcon=audio-headphones\nX-GNOME-Autostart-enabled=true\n")
        elif AUTOSTART_FILE.exists():
            AUTOSTART_FILE.unlink()

    def my_device(self):
        for d in self.devices:
            if d["mac"] == self.cfg["device_mac"]:
                return d
        return None

    def selected_device(self):
        item = self.dev_list.currentItem()
        if not item:
            return None
        path = item.data(Qt.ItemDataRole.UserRole)
        return next((d for d in self.devices if d["path"] == path), None)

    def _act(self, what):
        d = self.selected_device()
        if not d:
            return
        if what == "forget" and QMessageBox.question(self, APP_NAME, f"Forget {d['name']}?") != QMessageBox.StandardButton.Yes:
            return
        if what == "pair":
            self.btn_search.setChecked(False)
            self._set_cfg("device_mac", d["mac"])
        self.bt.submit(getattr(self.bt, what)(d["path"]))

    def _use_device(self):
        d = self.selected_device()
        if d:
            self._set_cfg("device_mac", d["mac"])
            self.aap.close()
            self.log(f"Using {d['name']} ({d['mac']})")
            self.on_devices(self.devices)

    def _toggle_connection(self):
        if self.can_pair():
            return self._pair_nearby()
        d = self.my_device()
        if d:
            self.bt.submit(self.bt.disconnect(d["path"]) if d["connected"] else self.bt.connect(d["path"]))

    def can_pair(self):
        """An unpaired AirPods case is open nearby (and we know its broadcast address)."""
        mine = self.my_device()
        return bool(self.case_visible and self.state and self.state.address
                    and not (mine and mine["paired"]) and not self.pairing and not self.simulate)

    def _pair_nearby(self):
        self.pairing = True
        self.popup.hide_timer.stop()          # stay up until pairing finishes
        self.log("Pairing the AirPods case that just opened...")
        self.bt.submit(self.bt.pair_nearby(self.state.address))
        self._render()

    def on_pair_done(self, mac, err):
        self.pairing = False
        if mac:
            self._set_cfg("device_mac", mac)
            self.log(f"Paired {mac}")
            self.tray.showMessage(APP_NAME, "AirPods paired and connected.",
                                  QSystemTrayIcon.MessageIcon.Information, 4000)
        else:
            self.log(f"Pairing failed: {err}")
            self.tray.showMessage(APP_NAME, f"Couldn't pair: {err}",
                                  QSystemTrayIcon.MessageIcon.Warning, 8000)
        if self.popup.isVisible():
            self.popup.present(True)          # restart the auto-hide
        self._render()

    def _update_buttons(self, *_):
        d = self.selected_device()
        self.btn_pair.setEnabled(bool(d and not d["paired"]))
        self.btn_conn.setEnabled(bool(d and d["paired"] and not d["connected"]))
        self.btn_disc.setEnabled(bool(d and d["connected"]))
        self.btn_forget.setEnabled(bool(d and d["paired"]))
        self.btn_use.setEnabled(bool(d and d["paired"] and d["mac"] != self.cfg["device_mac"]))

    def _update_settings_enabled(self):
        self.noise.setEnabled(self.aap_live)
        d = self.my_device()
        self.name_edit.setEnabled(bool(d))
        self.btn_rename.setEnabled(bool(d))
        self.profile.setEnabled(bool(d and d["connected"]))

    def _rename(self):
        d = self.my_device()
        name = self.name_edit.text().strip()
        if not (d and name):
            return
        if self.aap_live:
            self.aap.rename(name)
            self.log(f"Sent rename to the buds over AAP: {name}")
        self.bt.submit(self.bt.set_prop(d["path"], "Alias", name))
        if not self.aap_live:
            self.log("Renamed on this computer only (the buds don't accept AAP rename)")

    # ---- PipeWire profiles
    def _card(self, mac):
        try:
            cards = json.loads(subprocess.run(["pactl", "-f", "json", "list", "cards"],
                                              capture_output=True, text=True, timeout=5).stdout)
        except (OSError, ValueError, subprocess.TimeoutExpired):
            return None
        tag = mac.replace(":", "_")
        return next((c for c in cards if tag in c.get("name", "")), None)

    def _refresh_profiles(self):
        d = self.my_device()
        card = self._card(d["mac"]) if d and d["connected"] else None
        self.profile.blockSignals(True)
        self.profile.clear()
        if card:
            for name, p in card.get("profiles", {}).items():
                if p.get("available", True) and name != "off":
                    self.profile.addItem(p.get("description", name), name)
            i = self.profile.findData(card.get("active_profile"))
            self.profile.setCurrentIndex(max(i, 0))
            self._card_name = card["name"]
        self.profile.blockSignals(False)

    def _set_profile(self, _i):
        prof = self.profile.currentData()
        if prof and getattr(self, "_card_name", None):
            subprocess.run(["pactl", "set-card-profile", self._card_name, prof])
            self.log(f"Audio profile -> {self.profile.currentText()}")

    # ---- events
    def on_devices(self, devs):
        self.devices = devs
        sel = self.selected_device()
        sel_path = sel["path"] if sel else None
        self.dev_list.blockSignals(True)
        self.dev_list.clear()
        for d in sorted(devs, key=lambda d: (not d["paired"], d["name"])):
            mine = " ★" if d["mac"] == self.cfg["device_mac"] else ""
            status = "connected" if d["connected"] else "paired" if d["paired"] else "found - not paired"
            it = QListWidgetItem(QIcon.fromTheme(d["icon"] or "audio-headphones"),
                                 f"{d['name'] or d['mac']}{mine}   ({d['mac']}, {status})")
            it.setData(Qt.ItemDataRole.UserRole, d["path"])
            self.dev_list.addItem(it)
            if d["path"] == sel_path:
                self.dev_list.setCurrentItem(it)
        self.dev_list.blockSignals(False)
        self._update_buttons()

        mine = self.my_device()
        if not (mine and mine["paired"]):
            # First run, or the saved buds were forgotten (re-paired buds can show up under
            # a new address): adopt a paired AirPods-like device, or the only paired headphones.
            paired = [d for d in devs if d["paired"]]
            cand = next((d for d in paired if "pod" in d["name"].lower()), None)
            if not cand and len(paired) == 1:
                cand = paired[0]
            if cand and cand["mac"] != self.cfg["device_mac"]:
                if self.cfg["device_mac"]:
                    self.log(f"Saved device {self.cfg['device_mac']} isn't paired any more; using {cand['name']}")
                self._set_cfg("device_mac", cand["mac"])
                mine = cand
        if mine:
            self.conn_lbl.setText(f"<b>{mine['name']}</b> — " + ("connected" if mine["connected"] else "not connected"))
            self.tray_conn.setText("Disconnect" if mine["connected"] else "Connect")
            self.info.setText(f"<b>{mine['name']}</b><br>Address: {mine['mac']}<br>"
                              f"Paired: {mine['paired']}  Trusted: {mine['trusted']}  Connected: {mine['connected']}<br>"
                              f"Headset-reported battery: {mine['battery'] if mine['battery'] is not None else 'n/a'}<br>"
                              f"Services:<br>" + "<br>".join(mine["uuids"]))
            if mine["connected"] and self.cfg["use_aap"] and not self.simulate:
                self.aap.start(mine["mac"])
            self._update_scan()
            was = getattr(self, "_was_connected", None)
            if mine["connected"] != was:
                self._was_connected = mine["connected"]
                self._refresh_profiles()
                if not mine["connected"]:
                    # Every connection gets a fresh 3 tries at AAP.
                    self.aap.forget_failures(mine["mac"])
                if was is not None:
                    # Reps stop advertising once connected, so the connection itself is the
                    # "lid open" signal, and a disconnect follows the lid closing.
                    if mine["connected"] and not self.case_visible:
                        self.case_visible = True
                        self.last_advert = time.monotonic()
                        self._on_case_opened()
                    elif not mine["connected"] and self.case_visible:
                        self._case_closed()
            if not mine["connected"] and self.aap_live:
                self.aap.close()
        else:
            self.conn_lbl.setText("No AirPods paired yet — see the Pairing tab.")
        self._update_settings_enabled()
        self.popup.refresh(self.state, mine, self.ear)

    def on_advert(self, st: PodState):
        now = time.monotonic()
        mine = self.cfg["device_mac"].upper()
        if mine and st.address == mine:
            pass                      # our own buds (reps advertise with their real address)
        elif st.rssi < self.cfg["rssi_threshold"]:
            return
        elif self.state and self.state.address == mine and now - self.state.stamp < 10:
            return                    # don't let a stranger's AirPods replace ours
        # With several sets nearby, stick to the strongest recent one.
        if self.state and self.state.source == "advert" and now - self.state.stamp < 5 \
                and st.rssi < self.state.rssi - 15:
            return
        case_opened = not self.case_visible
        self.case_visible = True
        self.last_advert = now
        if not self.aap_live:
            self.ear = (st.left_in_ear, st.right_in_ear)
        if self.aap_live and self.state and self.state.source == "AAP":
            # AAP gives finer levels; keep it, but take the model name from the advert.
            self.state.model = st.model
        else:
            self._apply_known(st)
            self.state = st
        self._render()
        if case_opened:
            self._on_case_opened()

    def _start_anim(self, anim):
        """Open the lid; then each bud follows its in-case status from AAP.
        Without AAP, fall back to: pause on the open lid, then both buds out.
        Returns the expected play time in seconds (for the popup's auto-hide)."""
        if self.buds_out is not None:
            anim.open_lid()
            anim.set_sides(*self.buds_out)
            return anim.duration()
        mine = self.my_device()
        expect_aap = bool(mine and mine["paired"] and self.cfg["use_aap"]
                          and mine["mac"] not in self.aap.unsupported)
        if expect_aap or not (mine and mine["paired"]):
            # AAP connects a few seconds after the lid opens; each bud then comes out
            # when it reports leaving the case. Don't fake a pull-out meanwhile. Unpaired
            # buds nearby can't report anything, so they stay in too.
            anim.open_lid()
            return anim.duration(AAP_WAIT)
        anim.play_full(self.cfg["lid_hold"])
        return anim.duration(self.cfg["lid_hold"])

    def _on_case_opened(self):
        self._start_anim(self.main_anim)
        if self.cfg["case_open_popup"]:
            self.popup.refresh(self.state, self.my_device(), self.ear)
            self.popup.present(True)
        mine = self.my_device()
        if self.cfg["auto_connect"] and mine and mine["paired"] and not mine["connected"]:
            self.log("Case opened - connecting")
            self.bt.submit(self.bt.connect(mine["path"]))

    def _update_scan(self):
        mine = self.my_device()
        self.bt.scan_paused = bool(mine and mine["connected"] and self.aap_live)

    def on_aap_state(self, s):
        self.aap_live = s == "connected"
        self._update_scan()
        if not self.aap_live:
            # The buds' ear and in-case values are only valid while the link is up.
            self.buds_out = None
            self.ear = (None, None)
            self._clear_aap_box()
            self._render()
        self.aap_lbl.setText({"connected": "AAP: connected — noise control and rename go to the buds.",
                              "disconnected": "AAP: not connected"}.get(
            s, f"AAP not supported by these buds ({s.split(': ', 1)[-1]}). Battery comes from "
               f"BLE adverts (10 % steps); noise control is unavailable; rename is local only."))
        self._update_settings_enabled()

    def on_aap_battery(self, st: PodState):
        if st.source == "AAP-ear":
            self.ear = (st.left_in_ear, st.right_in_ear)
            out = (not st.left_in_case, not st.right_in_case)
            if out != self.buds_out:
                self.buds_out = out
                if self.case_visible:
                    self._popup_before_anim()
                    for anim in (self.main_anim, self.popup.anim):
                        anim.set_sides(*out)
        else:
            if self.state:
                st.model = self.state.model
            changed = False
            for side in ("left", "right", "case"):
                level = getattr(st, side)
                if level is not None:
                    changed |= self.known.get(side) != level
                    self.known[side] = level
                    self.known_chg[side] = getattr(st, side + "_charging")
            # A part AAP lists as "not connected" (a bud in the case) has no level: use the
            # last real AAP level for it, never the (often stuck) broadcast value.
            self._apply_known(st)
            if changed:
                self._save_levels()
            self.state = st
        self._render()

    def _apply_known(self, st: PodState):
        for side in ("left", "right", "case"):
            if self.known.get(side) is not None and (st.source != "AAP" or getattr(st, side) is None):
                setattr(st, side, self.known[side])
                if self.known_chg.get(side) is not None:
                    setattr(st, side + "_charging", self.known_chg[side])

    def _load_levels(self):
        try:
            d = json.loads(LEVELS_FILE.read_text())
            if d.get("mac") == self.cfg["device_mac"].upper():
                return {k: d[k] for k in ("left", "right", "case") if isinstance(d.get(k), int)}
        except (OSError, ValueError, AttributeError):
            pass
        return {}

    def _save_levels(self):
        try:
            LEVELS_FILE.parent.mkdir(parents=True, exist_ok=True)
            LEVELS_FILE.write_text(json.dumps({"mac": self.cfg["device_mac"].upper(), **self.known}))
        except OSError:
            pass

    def on_aap_noise(self, mode):
        i = self.noise.findData(mode)
        if i >= 0:
            self.noise.setCurrentIndex(i)
        self._log_aap_settings_soon()

    # ---- AAP settings reported by real AirPods
    def on_aap_setting(self, ident, d1, d2):
        self.aap_settings[ident] = [d1, d2]
        self._log_aap_settings_soon()
        self._build_aap_box()

    def on_aap_info(self, fields):
        info = dict(zip(("name", "model", "manufacturer", "serial", "firmware"), fields))
        if info != self.aap_info_fields:
            self.aap_info_fields = info
            self.log(f"Buds identify as {info.get('name')!r} model {info.get('model')} firmware {info.get('firmware')}")
            self._aap_ids_shown = None
            self._build_aap_box()

    def _log_aap_settings_soon(self):
        """One log line for bug reports: which settings these buds report (after the dump)."""
        if self._aap_logged:
            return
        self._aap_logged = True

        def write():
            if self.aap_live:
                extra = " ".join(f"{k:02x}={v[0]:02x}{v[1]:02x}" for k, v in sorted(self.aap_settings.items()))
                self.log(f"Buds report AAP settings: noise control={self.noise.currentData()}"
                         + (f", {extra}" if extra else " only"))
        QTimer.singleShot(3000, write)

    def _send_setting(self, ident, d1, d2=0):
        if not self.aap_live or ident not in self.aap_settings:
            return
        self.aap.set_control(ident, d1, d2)
        self.aap_settings[ident] = [d1, d2]      # the buds echo it back to confirm
        self.log(f"Set AAP setting {ident:02x} to {d1:02x}{d2:02x}")
        self._build_aap_box()

    def _clear_aap_box(self):
        self.aap_settings, self.aap_info_fields, self._aap_logged = {}, None, False
        self._aap_ids_shown = None
        self._restore_volume()
        self._build_aap_box()

    def _build_aap_box(self):
        """Rebuild the rows when the set of reported settings changes; otherwise just
        refresh the values (so a slider being dragged isn't torn down)."""
        st = self.aap_settings
        ids = (tuple(sorted(st)), bool(self.aap_info_fields))
        if ids == self._aap_ids_shown:
            for upd in self._aap_updaters:
                upd()
            return
        self._aap_ids_shown = ids
        self._aap_updaters = []
        while self.aap_form.rowCount():
            self.aap_form.removeRow(0)
        if not st and not self.aap_info_fields:
            self.aap_box.hide()
            return
        val = lambda i, k=0: st.get(i, [0, 0])[k]
        info = self.aap_info_fields
        if info:
            self.aap_form.addRow(QLabel(f"<b>{info.get('name', 'AirPods')}</b> — model {info.get('model', '?')}, "
                                        f"firmware {info.get('firmware', '?')}"))

        def check(text, get, put, tip=""):
            cb = QCheckBox(text, toolTip=tip)
            cb.toggled.connect(put)
            self._aap_updaters.append(lambda: (cb.blockSignals(True), cb.setChecked(get()), cb.blockSignals(False)))
            self.aap_form.addRow(cb)
            return cb

        def combo(label, opts, get, put):
            c = QComboBox()
            for data, text in opts:
                c.addItem(text, data)
            c.activated.connect(lambda _i: put(c.currentData()))
            self._aap_updaters.append(lambda: c.setCurrentIndex(max(0, c.findData(get()))))
            self.aap_form.addRow(label + ":", c)

        for ident, text, tip in AAP_TOGGLES:
            if ident in st:
                check(text, lambda i=ident: val(i) == 1, lambda on, i=ident: self._send_setting(i, 1 if on else 2), tip)
                if ident == 0x28:
                    check(f"Lower my volume to {self.cfg['ca_level']}% while I talk",
                          lambda: val(0x28) == 1 and self.cfg["ca_duck"],
                          lambda on: self._set_cfg("ca_duck", on))
        for ident, text, tip in AAP_LEVELS:
            if ident in st:
                row = QHBoxLayout()
                sl = QSlider(Qt.Orientation.Horizontal, minimum=0, maximum=100, singleStep=5, pageStep=10, toolTip=tip)
                num = QLabel()
                num.setMinimumWidth(32)
                sl.valueChanged.connect(lambda v, n=num: n.setText(str(v)))
                # Send on release (or keyboard steps), not on every pixel of a drag.
                sl.sliderReleased.connect(lambda i=ident, s_=sl: self._send_setting(i, s_.value()))
                sl.valueChanged.connect(lambda v, i=ident, s_=sl: None if s_.isSliderDown() else self._send_setting(i, v))

                def upd(s_=sl, n=num, i=ident):
                    if not s_.isSliderDown():
                        s_.blockSignals(True)
                        s_.setValue(val(i))
                        s_.blockSignals(False)
                        n.setText(str(val(i)))
                self._aap_updaters.append(upd)
                row.addWidget(sl, 1)
                row.addWidget(num)
                self.aap_form.addRow(text + ":", row)
        if 0x1A in st:
            self.aap_form.addRow(QLabel("Press and hold cycles through:"))
            boxes = []
            for bit, text in AAP_CYCLE:
                cb = QCheckBox(text)
                cb.toggled.connect(lambda on, b=bit: self._send_setting(0x1A, val(0x1A) | b if on else val(0x1A) & ~b))

                def upd(cb=cb, b=bit):
                    mask = val(0x1A)
                    cb.blockSignals(True)
                    cb.setChecked(bool(mask & b))
                    # Apple needs at least two modes in the cycle.
                    cb.setEnabled(not (mask & b) or sum(1 for x, _ in AAP_CYCLE if mask & x) > 2)
                    cb.blockSignals(False)
                self._aap_updaters.append(upd)
                boxes.append(cb)
                self.aap_form.addRow(cb)
        if 0x16 in st:
            combo("Left press and hold", AAP_HOLD, lambda: val(0x16, 1), lambda d: self._send_setting(0x16, val(0x16, 0), d))
            combo("Right press and hold", AAP_HOLD, lambda: val(0x16, 0), lambda d: self._send_setting(0x16, d, val(0x16, 1)))
        for ident, text, opts in AAP_CHOICES:
            if ident in st:
                combo(text, opts, lambda i=ident: val(i), lambda d, i=ident: self._send_setting(i, d))
        known = {0x16, 0x1A} | {t[0] for t in AAP_TOGGLES + AAP_LEVELS} | {t[0] for t in AAP_CHOICES}
        other = [k for k in sorted(st) if k not in known]
        if other:
            lbl = QLabel("Other reported settings: " + " ".join(f"{k:02x}={st[k][0]:02x}{st[k][1]:02x}" for k in other))
            lbl.setStyleSheet("color: gray")
            lbl.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
            self.aap_form.addRow(lbl)
        hint = QLabel('Untested on real AirPods. Please report how it went (with the "Buds report AAP settings" '
                      'log line) at github.com/smackanoodle/AirPodsManager/issues.')
        hint.setWordWrap(True)
        hint.setStyleSheet("color: gray")
        self.aap_form.addRow(hint)
        for upd in self._aap_updaters:
            upd()
        self.aap_box.show()

    # ---- conversation awareness: lower the volume while the wearer talks
    def on_aap_speech(self, level):
        if not self.cfg["ca_duck"] or self.aap_settings.get(0x28, [2])[0] != 1:
            return
        if level <= 2 and not self.ducked:
            self._duck()
        elif level >= 3 and self.ducked:
            self._restore_volume()

    def _bluez_sink(self):
        d = self.my_device()
        if not d:
            return None
        try:
            out = subprocess.run(["pactl", "-f", "json", "list", "sinks"], capture_output=True, text=True, timeout=3).stdout
            for k in json.loads(out or "[]"):
                if k.get("properties", {}).get("api.bluez5.address", "").upper() == d["mac"]:
                    return k
        except (OSError, ValueError, subprocess.TimeoutExpired):
            pass
        return None

    def _duck(self):
        sink = self._bluez_sink()
        vols = [int(str(c.get("value_percent", "0")).rstrip("%")) for c in (sink or {}).get("volume", {}).values()]
        vol = max(vols, default=0)
        if not sink or vol <= 0:
            return
        self.ducked = (sink["name"], vol)
        subprocess.run(["pactl", "set-sink-volume", sink["name"], f"{max(1, vol * self.cfg['ca_level'] // 100)}%"])

    def _restore_volume(self):
        ducked, self.ducked = getattr(self, "ducked", None), None
        if ducked:
            subprocess.run(["pactl", "set-sink-volume", ducked[0], f"{ducked[1]}%"])

    def _connected(self):
        d = self.my_device()
        return bool(d and d["connected"])

    def on_lid_closed(self, addr):
        if addr == self.cfg["device_mac"].upper() and self.case_visible:
            self.log("Lid closed")
            self._case_closed()

    def _popup_before_anim(self):
        """Any animation shows in the popup: if it's hidden, bring it up on the pose the
        animation starts from, so the change plays in front of the user."""
        if self.cfg["case_open_popup"] and not self.popup.isVisible():
            self.popup.refresh(self.state, self.my_device(), self.ear)
            self.popup.present(True, pose=self.main_anim.pose())
        elif self.popup.isVisible() and not self.popup.closing:
            self.popup.present(True)     # visible: restart its auto-hide countdown

    def _case_closed(self):
        if self.case_visible and self.main_anim.pose() == "in":
            self._popup_before_anim()    # only "buds in" animates the lid shut
        self.case_visible = False
        self.buds_out = None
        self.main_anim.play_to("closed")
        self.popup.case_closed()

    def _aap_verified(self, mac):
        if mac not in self.cfg["aap_macs"]:
            self._set_cfg("aap_macs", self.cfg["aap_macs"] + [mac])

    def on_tick(self):
        mine = self.my_device()
        if mine and mine["connected"] and self.cfg["use_aap"] and not self.simulate:
            self.aap.start(mine["mac"])          # retries a failed attempt (rate-limited)
        if self.case_visible and not self._connected() and time.monotonic() - self.last_advert > CASE_GAP:
            # No adverts and not connected: case closed or out of range.
            self._case_closed()
        if self._connected():
            self.last_advert = max(self.last_advert, time.monotonic() - 1)   # keep the state alive
        if self.state and self.state.source == "advert" and time.monotonic() - self.last_advert > 60:
            # No adverts for a minute: the case is closed / out of range.
            self.state = None
            self._render()

    def _min_pct(self):
        st = self.state
        vals = [v for v in (st.left, st.right) if v is not None] if st else []
        return min(vals) if vals else None

    def _summary(self):
        st = self.state
        f = lambda v, c: "--" if v is None else f"{v}%{'⚡' if c else ''}"
        return (f"L {f(st.left, st.left_charging)}  R {f(st.right, st.right_charging)}  "
                f"Case {f(st.case, st.case_charging)}")

    def _render(self):
        st = self.state
        self.popup.refresh(st, self.my_device(), self.ear)
        mine = self.my_device()
        if self.pairing:
            self.tray_conn.setText("Pairing...")
        elif self.can_pair():
            self.tray_conn.setText("Pair the open AirPods case")
        elif mine:
            self.tray_conn.setText("Disconnect" if mine["connected"] else "Connect")
        if not st:
            for c in (self.card_l, self.card_r, self.card_c):
                c.set(None)
            self.model_lbl.setText("Open the case near this computer...")
            self.src_lbl.setText("")
            self.tray.setIcon(tray_icon(None))
            self.tray.setToolTip(APP_NAME)
            self.tray_status.setText("No AirPods seen")
            return
        ear = lambda v: "" if v is None else ("in ear" if v else "")
        self.card_l.set(st.left, st.left_charging, ear(self.ear[0]))
        self.card_r.set(st.right, st.right_charging, ear(self.ear[1]))
        self.card_c.set(st.case, st.case_charging)
        self.model_lbl.setText(st.model or "AirPods")
        src = ("AAP connection (1 % steps)" if st.source == "AAP"
               else f"BLE broadcast, 10 % steps, signal {st.rssi} dBm")
        self.src_lbl.setText(f"Source: {src}")
        self.tray.setIcon(tray_icon(self._min_pct()))
        self.tray.setToolTip(f"{st.model}\n{self._summary()}")
        self.tray_status.setText(self._summary())
        low = self.cfg["low_battery"]
        newly, lows = False, []
        for side, v, chg in (("Left", st.left, st.left_charging), ("Right", st.right, st.right_charging)):
            if v is not None and v <= low and not chg:
                lows.append(f"{side} {v}%")
                if side not in self.notified_low:
                    self.notified_low.add(side)
                    newly = True
            elif v is not None and (v > low + 5 or chg):
                self.notified_low.discard(side)
        if newly:
            self.popup.present(self.case_visible)
        if self.popup.isVisible() and self.popup.warn.isVisible() or newly:
            self.popup.set_warning(("Battery low: " + ", ".join(lows)) if lows else "")

    def closeEvent(self, e):
        # Closing the window yourself (spontaneous) hides it to the tray. When the app is
        # quitting, Qt closes every window first and any refusal cancels the quit, so accept.
        if e.spontaneous() and self.tray.isVisible():
            self.hide()
            e.ignore()
        else:
            e.accept()


def _log_errors():
    """Write uncaught errors to ~/.cache/airpods-manager/error.log and keep running.
    (PyQt6 otherwise aborts the whole app on an exception in a slot.)"""
    import traceback
    path = Path.home() / ".cache" / "airpods-manager" / "error.log"

    def hook(*exc):
        text = "".join(traceback.format_exception(*exc))
        sys.stderr.write(text)
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("a") as f:
                f.write(f"--- {time.strftime('%Y-%m-%d %H:%M:%S')}\n{text}")
        except OSError:
            pass
    sys.excepthook = hook
    threading.excepthook = lambda a: hook(a.exc_type, a.exc_value, a.exc_traceback)


def main():
    _log_errors()
    ap = argparse.ArgumentParser(description=APP_NAME)
    ap.add_argument("--simulate", action="store_true", help="fake data for UI testing")
    ap.add_argument("--minimized", action="store_true", help="start hidden in the tray")
    args = ap.parse_args()
    app = QApplication(sys.argv)
    app.setApplicationName(APP_NAME)
    app.setDesktopFileName("airpods-manager")
    app.setQuitOnLastWindowClosed(False)
    w = MainWindow(simulate=args.simulate)
    if not (args.minimized or w.cfg["start_minimized"]):
        w.show()
    sys.exit(app.exec())


if __name__ == "__main__":
    main()
