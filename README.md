# LS Companion

LS Companion is a Windows tray app for [Lossless Scaling](https://store.steampowered.com/app/993090/Lossless_Scaling/). It matches the active window to a game or application profile and applies that profile's scaling, frame generation, GPU and display settings. You can start scaling with a hotkey or have it start automatically.

[Download the latest Windows installer](https://github.com/jpbrownfield/LosslessScaling-Companion/releases/latest/download/LosslessCompanion-Setup-x64.exe) · [Release notes](RELEASE_NOTES.md) · [Detailed guide](docs/reference.md)

## Getting started

1. Install Lossless Scaling and run it once to save your settings. You'll need your own copy.
2. Install LS Companion and open the dashboard from its tray icon. Select your Lossless Scaling executable if prompted.
3. Open **Profiles**. Companion imports your existing Lossless Scaling profiles on first launch. Use **Add Profile** to select another game or **Import from LS** to bring in missing profiles.
4. Start the game, then use your scaling hotkey or **Scale Now**. Enable **Automatically scale this application** in the profile if you want Companion to start scaling when the game gets focus.

Closing the dashboard leaves Companion running in the tray. Updates are available under **Settings**.

## Profiles and add-ons

Each profile can use a different capture method, scaling algorithm, frame generation setting, rendering GPU and output display. Automatic calibration is on by default. If Companion detects the wrong GPU or output display while you're using the PC, it stops scaling and starts calibration. You can also start calibration manually in Settings.

Companion uses private copies of Lossless Scaling under `%LOCALAPPDATA%\LSCompanion`. Profiles with the same program files share one installation. Switching profiles loads the saved settings, including ReShade presets and Addon Manager options. Companion saves overlay edits back to the active profile and leaves game folders alone.

Open **Add-ons** to install ReShade, Addon Manager or optional components. NVIDIA Neural Rendering requires WGC. You can download the model with Addon Manager or add it later. DXGI capture works with Neural Rendering off. Companion installs the AMD plug-in only if you download the AMD Neural Rendering runtime.

## Frame limiting and monitoring

- **RTSS** limits the game's frame rate. Set a fixed cap or use dynamic mode to leave GPU capacity for Lossless Scaling.
- **Debug** shows source and scaled FPS, RTSS adjustments, the rendering GPU and the output display. Only GPUs in use by the game or Lossless Scaling appear in the graphs. The graphs cover one minute and collect samples only while Debug is visible.
- **Benchmark** compares frame rates and pacing across configurations. Install PresentMon from the benchmark page to enable FPS measurements. GPU usage comes from Windows GPU engine counters.

If scaling fails, check the log in **Debug**. It shows the target window and the result of the last scaling request.

## Optional triggers

Companion can start scaling when Process Lasso enters Performance Mode. For fullscreen browser video, download the [source archive](https://github.com/jpbrownfield/LosslessScaling-Companion/archive/refs/heads/main.zip), extract it and load `extension/` as an unpacked extension in Chrome's developer mode.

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
