# LS Companion

LS Companion is a Windows tray app for [Lossless Scaling](https://store.steampowered.com/app/993090/Lossless_Scaling/). **Each game can have its own ReShade preset and Addon Manager settings.** Companion applies them when you start scaling and saves changes you make in the overlay back to that game's profile.

Two games can share a ReShade preset and use different sharpening strengths. You can also enable Neural Rendering or Special K for just one game. The add-ons run inside a private copy of Lossless Scaling. Companion leaves your game folders and original Lossless Scaling installation alone.

[Download the latest Windows installer](https://github.com/jpbrownfield/LosslessScaling-Companion/releases/latest/download/LosslessCompanion-Setup-x64.exe) · [Release notes](RELEASE_NOTES.md) · [Detailed guide](docs/reference.md)

## Getting started

1. Install Lossless Scaling and run it once. You'll need your own copy.
2. Install LS Companion and open the dashboard from the tray. Select your Lossless Scaling executable if prompted. Companion imports your existing profiles on first launch.
3. For add-ons, install **Companion Addon Host** under **Add-ons** and turn on **Available to profiles**. Install ReShade here too if you want to use shaders.
4. In **Profiles**, choose a game or use **Quick Add Profile** from the tray for a running game. Pick a ReShade preset and the add-ons you want for that game.
5. Use your scaling hotkey or **Scale Now**. Turn on **Automatically scale this application** to start scaling when the game gets focus.

While scaling, press **Ctrl+Home** to open the Companion overlay. Then press **End** for ReShade, **Insert** for Addon Manager, **Delete** to edit the active profile or **=** for the performance graph. You can change these shortcuts in **Settings**.

## Scaling and image quality

- **Upscaling and frame generation.** Choose a capture method, upscaler and frame generation settings per game. The DLSS, FSR and XeSS add-ons require the host. DLSS also requires an NVIDIA GPU. Lossless Scaling's built-in FSR works without the host.
- **Neural Rendering.** Use WGC capture. You can download the NVIDIA model with the host or install it later. The AMD runtime is a separate download. DXGI capture works with Neural Rendering off.
- **HDR.** Convert SDR to HDR with Special K or a built-in ReShade preset. Use one converter at a time. The optional Gloam integration requests Cinematic HDR when Companion detects HDR output.
- **GPUs and displays.** Choose a rendering GPU and output monitor by name. Companion can move the game to that monitor and minimize other windows on it. If it detects the wrong GPU or display while you're using the PC, automatic calibration stops scaling and checks the available combinations. You can turn this off in **Settings**.

## Performance and automation

- **RTSS.** Create a frame limit for the game. Use a fixed cap or let Companion adjust it to reserve GPU capacity for Lossless Scaling. The default reserve is 15%.
- **Monitoring and benchmarks.** **Debug** graphs source and scaled FPS, RTSS adjustments and GPU usage for the game and Lossless Scaling. Live profiling runs only while the tab is open. **Benchmark** compares frame rates and pacing across configurations. Install PresentMon from the benchmark page for FPS measurements.
- **Streaming.** During a Sunshine or Apollo session, Companion can use the encoder GPU for scaling and keep your selected output display. It restores your normal GPU choice after disconnect.
- **Other triggers.** Start scaling when Process Lasso enters Performance Mode. For fullscreen browser video, download the [source archive](https://github.com/jpbrownfield/LosslessScaling-Companion/archive/refs/heads/main.zip), extract it and load `extension/` as an unpacked extension in Chrome's developer mode.

Companion runs in the tray when you close the dashboard. It stores private copies of Lossless Scaling under `%LOCALAPPDATA%\LSCompanion`. Profiles that use the same program files share an installation. Check **Debug** for scaling errors and **Settings** for updates.

## Development

Use Python 3.12 on Windows with the [WebView2 Runtime](https://developer.microsoft.com/microsoft-edge/webview2/). From the repository root, run

```powershell
python -m pip install -r companion/requirements.txt pytest
python run_companion.py
```

Use `python run_simulation.py` to try the dashboard without Lossless Scaling. The [Windows build workflow](.github/workflows/build-windows.yml) includes the native build, packaging and signing steps.

```powershell
python -m pytest
node tests/check_javascript.js
node --test --test-isolation=none tests/test_*.js
```

See [AGENTS.md](AGENTS.md) for the release process, [SECURITY.md](SECURITY.md) for security reports and [third-party notices](THIRD_PARTY_NOTICES.md) for licenses. The bundled host is based on [FriedSnowman's Addon Manager](https://github.com/FriedSnowman/ls-addon-manager), a fork of Echo-Storm's manager and FrankBarretta's LosslessProxy.
