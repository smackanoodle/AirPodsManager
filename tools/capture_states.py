#!/usr/bin/env python3
"""Guided capture: records what the buds broadcast in each physical state.

Run:  ~/AirPodsManager/venv/bin/python ~/AirPodsManager/tools/capture_states.py
Follow the prompts. The result is written to ~/AirPodsManager/captures/.
Read-only: it only listens to BLE adverts and reads BlueZ properties.
"""
import asyncio
import json
import subprocess
import sys
import time
from pathlib import Path

from bleak import BleakScanner

CFG = Path.home() / ".config" / "airpods-manager" / "config.json"
MAC = json.loads(CFG.read_text()).get("device_mac", "") if CFG.exists() else ""
MAC = (sys.argv[1] if len(sys.argv) > 1 else MAC).upper()
SECONDS = 15
STEPS = [
    ("closed", "Case CLOSED, both buds inside"),
    ("open_both_in", "OPEN the lid, leave both buds inside"),
    ("left_out", "Take the LEFT bud out and hold it in your hand (right stays in case)"),
    ("both_out_hand", "Take the RIGHT bud out too, hold both in your hand"),
    ("both_in_ears", "Put BOTH buds in your ears"),
    ("left_case_right_ear", "Put the LEFT bud back in the case (lid open), keep the right one in your ear"),
    ("both_in_case_open", "Put the RIGHT bud back too, lid still OPEN"),
    ("closed_again", "CLOSE the lid"),
]


def bluez_props():
    path = "/org/bluez/hci0/dev_" + MAC.replace(":", "_")
    out = {}
    for iface, prop in (("org.bluez.Device1", "Connected"), ("org.bluez.Battery1", "Percentage")):
        r = subprocess.run(["busctl", "--system", "get-property", "org.bluez", path, iface, prop],
                           capture_output=True, text=True)
        out[prop] = r.stdout.strip() if r.returncode == 0 else None
    return out


async def main():
    if not MAC:
        sys.exit("No device address: pass it as an argument")
    print(f"Recording adverts from {MAC}. Each step records for {SECONDS} s.\n")
    current = {"step": None, "events": []}
    results = []

    def cb(dev, adv):
        if dev.address.upper() != MAC or current["step"] is None:
            return
        for cid, data in adv.manufacturer_data.items():
            current["events"].append({"t": round(time.monotonic(), 2), "rssi": adv.rssi,
                                      "cid": f"0x{cid:04x}", "data": bytes(data).hex()})

    async with BleakScanner(cb):
        for i, (key, text) in enumerate(STEPS, 1):
            await asyncio.get_running_loop().run_in_executor(
                None, input, f"[{i}/{len(STEPS)}] {text}.\n        Press Enter once done... ")
            current["events"] = []
            current["step"] = key
            props = []
            for s in range(SECONDS):
                print(f"\r        recording {SECONDS - s:2d}s ", end="", flush=True)
                props.append(bluez_props())
                await asyncio.sleep(1)
            current["step"] = None
            evs = current["events"]
            distinct = sorted({e["data"] for e in evs})
            print(f"\r        got {len(evs)} adverts, {len(distinct)} distinct payloads, "
                  f"connected={props[-1]['Connected']} battery={props[-1]['Percentage']}")
            results.append({"step": key, "description": text, "events": evs, "bluez": props})

    out_dir = Path(__file__).resolve().parent.parent / "captures"
    out_dir.mkdir(exist_ok=True)
    out = out_dir / time.strftime("states-%Y%m%d-%H%M%S.json")
    out.write_text(json.dumps({"mac": MAC, "steps": results}, indent=1))
    print(f"\nSaved {out}")


asyncio.run(main())
