# AirPods Manager

A Linux tray app for AirPods-compatible earbuds, including Airoha-based "rep" AirPods. It does three things:

- **Pairing.** Search, pair, connect, disconnect and forget, through BlueZ. It brings its own pairing agent, so pairing doesn't wait on a desktop prompt.
- **Pair from the popup.** Open an unpaired AirPods case near the computer and the popup offers **Pair** (also in the tray menu). It searches, pairs, trusts and connects in one go. If the buds aren't found, hold the button on the back of the case until the light flashes white and try again.
- **Battery.** It reads the Apple "proximity pairing" BLE broadcast (manufacturer `0x004C`, type `0x07`), the same way BatteryPods and OpenPods do on Android. Nothing needs to be connected.
- **Tray popup.** It's a frameless card next to the tray. When you open the case, it plays a rendered case animation: the lid opens, then each bud animates out when you take it out of the case. Battery rings and a Connect button sit below the animation. Closing the case plays the animation back to closed.

Settings also cover:

- the audio profile (A2DP or headset, through PipeWire/PulseAudio)
- auto-connect when the case opens
- the low-battery warning level
- where the popup appears and how long it stays
- how long the animation pauses on the open lid
- start on login

If the buds speak Apple's AAP protocol (L2CAP PSM `0x1001`), the app also uses it for noise control, renaming the buds, 1% battery steps and ear detection. The Device tab has a read-only Airoha RACE probe that asks the chip for its firmware version.

### Settings for real AirPods (experimental)

When the buds connect, they tell AAP which settings they support, and the Settings tab shows exactly those in an **AirPods settings** group. That can include conversation awareness, adaptive noise level, press-and-hold actions and the noise-control cycle, press speed and duration, one-bud noise cancellation, personalized volume, volume swipe, tone volumes, sleep detection, microphone side, and the model and firmware. With conversation awareness on, the app lowers the AirPods' volume to 30% while you talk. Rep AirPods only report noise control, so the group doesn't appear for them.

**This hasn't been tested on real AirPods yet.** It follows the protocol documented by [LibrePods](https://github.com/kavishdevar/librepods). If you have real AirPods, please [open an issue](https://github.com/smackanoodle/AirPodsManager/issues), even if everything works, with your model and the log lines that start with "Buds identify as" and "Buds report AAP settings".

## Install

You need Python 3.10+, BlueZ, and PipeWire or PulseAudio (`pactl`, for the audio profile switch).

```sh
git clone https://github.com/smackanoodle/AirPodsManager.git
cd AirPodsManager && ./install.sh
```

The installer uses your distro's PyQt6 if it has one (`python3-pyqt6` on Fedora, Debian and Ubuntu). Otherwise, on Arch for example, it installs PyQt6 into the app's own folder with pip, so no root is needed. It also warns you if your Python lacks Bluetooth socket support (needed for AAP) or `pactl` is missing.

Then start **AirPods Manager** from the app menu, or run `./airpods-manager`. Options:

- `--minimized` starts the app in the tray.
- `--simulate` uses fake data, for working on the UI.

On KDE Wayland the launcher runs the app through XWayland (`QT_QPA_PLATFORM=xcb`), because Wayland doesn't let apps place their own windows and the popup needs to sit by the tray.

## What rep AirPods actually report

These are recordings from one Airoha rep pair (model ID `0x0220`). The tool that made them is `tools/capture_states.py`.

- The battery, status and charging bytes in the broadcast can **get stuck**. During testing they read L 30%, R 60%, case 30%, charging for about 3 hours, through taking the buds out, wearing them and charging them. Only the trailing 16 bytes changed. This is a known quirk of off-brand buds: BatteryPods, MaterialPods and similar apps show the same stuck reading, and it usually sorts itself out later. The app reads the levels from every broadcast, so it shows the real numbers once they come back.
- The buds broadcast for about 2 seconds after the lid opens. Once they connect, they stop broadcasting.
- Closing the lid sends a short `07 0F 00 <model> <address>` message, and the buds disconnect about 5 seconds later.
- Once connected, they **do speak AAP**. It gives real battery levels in 1% steps for left, right and case, with charging state. It also gives ear status for each bud, but only in ear or out of ear. Unlike real AirPods, the reps never report "in the case" there. The ear message lists the *primary* bud first, not the left one. The app works out which side is primary from the order of the battery message, which also lists the primary bud first. While connected, the app shows the AAP levels instead of the broadcast ones.
- The reliable in-case signal is each bud's battery status: **charging** or **not connected** while it sits in the case, **discharging** once it's out. It updates about 2 seconds after a bud moves. (A bud's ear sensor can read "in ear" while it's in the case, so the app doesn't use it for this.)
- The popup animation follows that status. When a bud leaves the case, it plays that bud's pull-out, and each bud animates on its own. Without AAP, it falls back to a timed sequence: the lid opens, pauses, then both buds come out.
- They use the same public address for BLE and classic Bluetooth, and they expose the Airoha RACE RFCOMM service (`00000000-0000-0000-0099-aabbccddeeff`).

To record your own buds, run `venv/bin/python tools/capture_states.py` and follow the prompts. The results are saved to `captures/`, which git ignores.

## Customising the animation

The animation is a set of **poses** joined by rendered **clips**:

- `closed`: lid shut, buds in
- `in`: lid open, buds in
- `left` / `right`: only that bud out
- `both`: both buds out

`assets/animation.json` lists the clips. Each clip gives its frame folder, the frame numbers at each end (`from`, `to`), and the two poses it joins (`a`, `b`). To reach the pose that matches the buds, the app plays the shortest chain of clips, forwards or backwards. If a bud changes state mid-clip, it turns around.

The included clips are the lid opening, both buds coming out together, each bud coming out on its own, and each bud coming out while the other is already out. So every change of bud state has a direct clip.

The frames are RGBA PNGs named `NNNN.png`. You can also set the frame rate and an optional crop. To add a transition, render it, drop the frames in a new folder under `assets/`, and add a clip joining its two poses.

## Credits

- Code: written by **Claude** (Anthropic's AI model, via Claude Code), directed and tested by [smackanoodle](https://github.com/smackanoodle).
- Case opening animation made by smackanoodle, using ["Airpods II gen."](https://sketchfab.com/3d-models/airpods-ii-gen-b50a4b00ce514ba9a18b943683a34a93) by Satanmanjoke, licensed under [Creative Commons Attribution 4.0](https://creativecommons.org/licenses/by/4.0/). The model was animated and rendered in Blender. The frame folders in `assets/` are those renders, and the 3D model itself is not included.
- Protocol references:
  - Airoha RACE framing and UUIDs from [race-toolkit](https://github.com/auracast-research/race-toolkit) (ERNW / auracast-research).
  - AAP from [LibrePods](https://github.com/kavishdevar/librepods).
  - Proximity-pairing layout from OpenPods / MaterialPods / AirPodsDesktop.

Not affiliated with Apple or Airoha. AirPods is a trademark of Apple Inc.
