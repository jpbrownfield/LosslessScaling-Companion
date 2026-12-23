# LS Companion reference

[Back to the README](../README.md)

## Profiles and private installations

On first launch, Companion moves the previous %LOCALAPPDATA%\LosslessScalingHelper
directory to %LOCALAPPDATA%\LSCompanion if the new folder does not already exist.
Profiles that use the same DLLs and assets share a private LS installation.
Companion creates a folder the first time a different set is activated. Switching
back reuses its files. Changing LS settings, add-on options or ReShade preset
values updates the working configuration in place. Manual Trim can retire obsolete installations during
recovery and retries locked files after restarting private LS or Companion if needed.

The configuration is saved in `%LOCALAPPDATA%\LSCompanion\settings.json`.
On first run, an existing legacy `companion/config/settings.json` is migrated. You
can open the settings folder from the red debug action at the bottom of the
dashboard's Settings view.

Lossless Scaling's configuration is normally read from
`%LOCALAPPDATA%\Lossless Scaling\Settings.xml`. LS Companion reads its activation
hotkey and can disable native Auto Scale when automatic profile scaling is enabled.
The optional hotkey override preserves an editable user-facing trigger, assigns
Lossless Scaling an unmodified F24 internally, and routes the trigger through the
matching foreground-window profile (or the Default profile when none matches).

Companion checks GPU index mappings at startup, then compares fresh DXGI adapter
order, identities, and duplicate counts about every three hours when idle. The
standalone DXGI helper runs at Windows idle process priority. Both checks wait
while scaling, editing, tests, or updates are active. A changed layout
or LS process triggers an idle LS adapter-list check. Refreshes wait for scaling,
profile editors, tests, and updates to finish; they never start scaling or request
game focus. Explicit profile GPU choices are remapped by saved hardware identity,
with Auto and uncertain matches preserved. Native XML changes are backed up and
rolled back if LS's order changes across the confirmation restart.

The native name-list call is restricted to the inspected LS UI build. Other builds
report that local validation is needed and retain saved selections. See the
[local GPU mapping validation guide](idle-gpu-mapping-handoff.md) for the
remaining live LS checks, including Parsec/Vibeshine display changes.

Companion requires a separate copy of Lossless Scaling under
`%LOCALAPPDATA%\LSCompanion\runtime\lossless-scaling\installations\<generation>\app`.
The detected Steam installation is read only. Files are copied, never hard-linked.
A change to the LS executable, managed assembly, stock engine or runtime configuration
creates a separate installation while preserving Companion's private settings. Companion
updates its isolation DLLs in place. If private LS is running, the update waits until
its next launch. Switching profiles selects the matching installation, copies
changed configuration files and updates the named entry and fallback in the
shared private XML when needed. Upgrading ReShade or LS Addon Manager refreshes
the shared component in each installation when it is next used.
The source path is remembered separately from the managed executable path.

On first launch, Companion imports the first LS profile as Game Default and
adds the remaining named game profiles with their settings and executable
targets. Auto-scale starts off. Existing users can select **Import from LS**
beside **Add Profile** to choose missing games from the original settings or,
if unavailable, the first private backup. This leaves existing profiles intact.
Deleting a profile won't bring it back on the next launch.

Companion imports the existing XML once into
`runtime\lossless-scaling\data\LocalAppData\Lossless Scaling\Settings.xml`
under its configuration folder. It disables native auto-start/elevation in that
copy and creates `Settings.xml.bak` beside the private XML. Neither settings edits,
backup restoration, diagnostics nor add-on deployment may target the live XML or
source installation. Existing changes made by older builds are not restored automatically.

A mandatory .NET startup hook installs process-local Windows known-folder
redirection before LS enters Main, then verifies the same folder API LS uses.
Companion requires a nonce- and PID-matched receipt before accepting startup.
Missing bootstrap files, unsupported LS builds and unverified isolation stop
startup. Directly opening the cloned executable without Companion's launch
contract also stops before Main; launch the clone through Companion.

## Dashboard and cleanup

The tray opens one Python-owned WebView2 window, re-focusing the existing dashboard
instead of opening duplicates. Closing the window leaves the tray running; exiting
or crashing the companion also closes the dashboard host. Runtime changes are
pushed to the tray and dashboard without waiting for the process-monitor tick.
Disconnected or unresponsive backends show a stale-status warning and disable
dashboard controls until an authoritative state arrives. The window and tray share
the LS Companion lightning icon in packaged builds. Its collapsible settings
panels remember their expanded state.
By default, the dashboard follows the activation hotkey configured in Lossless
Scaling. The General Settings section's Scaling Behavior group controls automatic
profile scaling and the optional hotkey override. It also controls an elevated
`ONLOGON` Task Scheduler entry named `LosslessScalingHelper`. The companion
remains a tray process, and closing or minimizing the dashboard window does not
stop it.
The orange **Remove all profiles and reset settings to default (Clean install)**
button above Uninstall asks for confirmation, stops LS, and creates a fresh private
installation without importing old LS settings. It removes saved profiles,
ReShade presets and add-on settings, resets General Settings, recreates the two
default starter profiles, and deletes the old clone after the reset commits.
Downloaded packages, the source LS installation, and the local server connection
are preserved. RTSS and NVIDIA changes are restored and Companion's startup task
is disabled. Failed resets restore the previous configuration and clone; startup
also recovers an interrupted reset. Locked old files are reported and deletion
is retried on the next launch.

**Uninstall LS Companion and delete its data** asks for confirmation, stops the private
LS instance, restores managed RTSS and NVIDIA settings and removes the scheduled startup task.
The installed Windows uninstaller waits for Companion to exit and removes the application
and its data under %LOCALAPPDATA%\LSCompanion. The source LS installation and external
asset directories are kept.

An opt-in monitor-isolation setting minimizes other eligible application windows
on the scaled target's monitor and restores only those windows when scaling stops.
Lossless Scaling, the target application's other windows, the companion, shell
windows, tool windows, and windows already minimized by the user are excluded.

## Add-ons

On NVIDIA capture GPUs, the Companion Addon Host uses FriedSnowman's `DLSSNR02` implementation, including
NVIDIA Optical Flow, current-frame NR before LSFG, and SDR/scRGB composition.
Choose **Install bundled host** in Add-ons. On NVIDIA systems without an imported
model, leave **Include NVIDIA Neural Rendering from RHI** checked and confirm
**Install both**. For an existing host, choose **NVIDIA Neural Rendering** then
**Download model**. Companion downloads the
[RHI RTX 20/30/40/50 compatibility build](https://github.com/RankFTW/rhi-repo/releases/tag/dlssnr-310.9.16)
separately and verifies the SHA-256 hashes of both the ZIP and the x64 DLL.
This community model is unsigned. You can also supply your own model.
Automatic host updates skip the model download.

Enable Neural Rendering in the desired profile. All optional processing starts disabled. Neural rendering requires Windows 11 24H2 or later,
a verified LS 3.2.2.0 or 3.3.0.0 engine, and WGC. Select LSFG 4 (LS 3.3 only),
LSFG 3, or FG Off. FG Off requires Scaling
Off or NIS. Unknown LS builds and model failures can pause capture. Disable NR
and reload the profile or restart LS to recover.
Enabling the profile switch selects WGC, upgrades LSFG 1/2 to LSFG 3, and selects
NIS for an incompatible scaler when FG is off. These changes are saved together.
An unpinned profile attaches the most recently imported valid x64 NR model;
existing model pins and per-backend model paths are preserved. A missing model
is reported during deployment rather than silently omitted. The runtime status
shows capture/model failures and whether recent NR GPU timings were reported;
an enabled switch alone does not confirm that frames were enhanced.

Companion deploys the experimental AMD NR add-on only when the separate AMD runtime is installed.
Download **AMD Neural Rendering** in Add-ons, install Windows HIP 7, and use the
original NR 310.9.16 model matching the pinned runtime. The AMD model path can
differ from NVIDIA's patched model path. Compute flow and shared GPU textures
feed the asynchronous NR runtime; LS owns frame generation. AMD DLSS SR/RR is
not included: use FSR, XeSS or NIS. Adapter/model failures preserve the original
capture. Adapter-map-to-compute selection, hardware support, Ryzen iGPU test commands
and update notes are in [`native/amd_neuralrender/README.md`](../native/amd_neuralrender/README.md).

The dashboard displays real host/addon status and the last completed GPU timings
through a bounded local pipe. There is no separate manager window in Companion
mode. Telemetry does not establish displayed FPS or prove scaling is active.
There is no migration from Echo settings. See the pinned source, build procedure,
protocol and future-upgrade checklist in
[`native/addon_manager/BRIDGING.md`](../native/addon_manager/BRIDGING.md).

For DLSS upscaling, each profile's **DLSS Upscaler / DLAA** card exposes the
standard Auto/default/E/J/L/M presets. The separate **SM86 optimized Super
Resolution** dropdown offers **L-INT8** and **M-INT8** from sdli1995's backend.
Download its pinned package using **Add-ons → SM86 Super Resolution**, update the
bundled host, enable the DLSS upscaler, and select the desired INT8 mode. It pins
L or M and applies on a stopped profile reload. Off uses NVIDIA's ordinary
runtime. The optional SR files use a private directory; its FG features and
architecture spoofing are disabled. This targets RTX 30-series GPUs and does
not change DLSS 5 NR's model selection. Hardware activation, image quality and
speed must be checked on the selected GPU; the dashboard's proxy-loaded status
alone is not proof of INT8 inference. See the bridge notes for its log location.

## Benchmarks and diagnostics

### Graphics compatibility checks

After staging LSP-NeuralRender, ReShade, and Special K and configuring their
versions plus the DLSSNR runtime on a profile, exit LS Companion from the tray
and run the evaluator:

```powershell
python scripts/evaluate_graphics_stack.py
```

It selects the active profile by default (or asks which profile to use), performs
the preflight, asks for one explicit confirmation, and runs every viable
combination. To validate everything without changing the Lossless Scaling
installation, use:

```powershell
python scripts/evaluate_graphics_stack.py --preflight-only
```

The evaluator stops and restarts Lossless Scaling for each case, pauses while you
scale a representative application, records loaded modules and new Lossless
Scaling/LSP-NeuralRender/ReShade/Special K log content beneath
`diagnostics/graphics-stack`, and transactionally restores the managed deployment
that was active before the test. It prints a result summary when finished. Use
`--profile-id PROFILE_ID` to override the active profile,
`--cases lsp,lsp+reshade` for a subset, or `--capture-seconds 30` for timed
capture. It never deploys into a game directory. Logs establish load and runtime
health; visual quality still requires observing or capturing the scaled image.

### Performance benchmark

The performance benchmark is a separate permanent test path; it does not modify
or reuse the graphics-stack evaluator. Release builds embed the small,
project-owned `LSBenchmark.exe` workload directly in LS Companion. In the
dashboard's **Performance benchmark** panel, download and verify Intel's
PresentMon once to unlock the test. On startup, Companion also checks the managed
asset store, the user's Downloads folder, its own directory, common PresentMon
install directories, and `PATH`; a discovered binary is accepted only when its
x64 architecture and SHA-256 match an official GitHub Release. This detection is
silent and does not prompt or notify the user. While the test runs, Companion pauses its normal foreground automation
so the controlled test owns scaling. The dashboard test uses the Default
profile's existing Lossless Scaling, add-on, and RTSS limiter settings. For a
dynamic default it freezes the current learned limit, or the configured maximum
when no learned limit exists; it never calibrates or saves a different limit.
RTSS benchmark runs set High application detection only for the workload's
executable before launch and restore its prior profile afterward. The global
RTSS detection setting is unchanged.
**Run limiter benchmark** and the adaptive diagnostic use the Default profile's
RTSS method. They exercise light load, pressure, recovery and three brief
spikes before resetting the temporary controller for a fixed-load check.
The report grades observed adjustments and learned caps. A separate simulation
saves a learned cap, ends the game session and reloads settings for a new PID.
Missing live evidence produces an inconclusive result.

**Compare Async and Reflex** runs matched 30-second captures with the Default
profile's static source cap, fixed 2× LSFG 3 and identical shader load. It uses
the benchmark display's GPU for the game and tests WGC and DXGI with LS on
that GPU and the first distinct mapped GPU, when available. The Companion
add-on host verifies the actual capture API, GPU identities and output window.
Each pair reports source FPS, LS output FPS, p95 and p99 display intervals,
estimated drops and median software input-to-visible latency. The JSON report
includes Reflex minus Async differences. A dedicated AMD or Intel control
checks cap response with Reflex requested. RTSS exposes the requested method,
so the control verifies fallback behavior without identifying the internal
limiter. Missing hardware is marked skipped.
Raw CSV and a JSON summary are written under
`%LOCALAPPDATA%\LSCompanion\benchmarks` in a packaged release or
`diagnostics/performance-benchmark` in a source checkout.

The deterministic shader-heavy Direct3D 11 workload has adjustable GPU pressure
and a full-frame software-visible latency marker. A source checkout can also run
the Python command below after building `benchmark_app/ls_benchmark.cpp` into
`build/native/LSBenchmark.exe`.

```powershell
python scripts/benchmark_lossless_scaling.py `
  --width 1920 --height 1080 --shader-load 64 `
  --download-presentmon --use-default-profile --duration 90
```

When invoking the standalone Python command, exit the tray companion so it cannot
react to foreground changes. Use `--no-scale` for an unscaled baseline.
PresentMon latency fields are reported as software input/display observations,
not physical display click-to-photon measurements; the report does not assume
that source-process input is correlated to an LS-process output frame. With the
bundled workload, F15 additionally produces a known cyan/magenta frame and the
runner measures input injection to detection in Windows-composed screen output.
Use `--benchmark-exe` to substitute another windowed workload; the visual marker
measurement is unavailable for generic executables.

## Updates

**Notify me about Companion and add-on updates** is enabled by default.
**Automatically install updates** is opt-in and takes priority over update
notifications while preserving that preference. Automatic updates wait for
scaling, profile editors, diagnostics, and pending edits to finish. During the
update, the dashboard shows progress and blocks edits; hotkeys, foreground
automation, and server-side mutations are paused as well. A failed download or
verification releases the lock and can be retried manually; automatic retries
back off for an hour. Installed addon-host, ReShade, and Special K updates use their
existing verified release pipeline without enabling disabled integrations.
Checks use the versions selected by enabled profiles; merely downloading an
installer or staging a package does not mark those profiles as updated.
Automatic installs preserve newer and prerelease profile selections.
Community runtimes requiring a separate approval remain manual.

Automatic Companion updates download the stable GitHub release installer and
checksum, verify the staged installer again before launching, and use a silent
installation in the current app directory. Verified cached installers are reused,
including after a restart, without downloading them again. The WebView2 dashboard
helper exits before Companion releases its executable for replacement; closing
or disconnecting the dashboard cannot cancel an accepted installer handoff.
The installer waits for the old
process to exit before replacing files and reopens Companion on success, without
rebooting Windows. If setup aborts, it attempts to reopen the previous executable;
a persisted retry cooldown prevents repeated restart attempts. Installer logs remain under the configuration directory's
`updates/<version>/install.log`. Every Windows build now compiles and uploads
the updater installer and checksum; versioned releases publish those same assets
to GitHub Releases. Packaged updates replace the compiled application rather
than modifying source files inside a running Python/PyInstaller process.

Each available component update has its own dashboard notification row. Its
Download button stages that component directly, with percentage progress when
the download size is known and a byte counter otherwise. A shared server-side
lock prevents overlapping downloads/installs across dashboards and tray actions;
controls remain disabled through verification and installation. ReShade Setup
and Special K archives are extracted without running their installers. Their
profile updates wait until scaling stops before replacing active injector files.
The addon-host update flow may still restart LS when updating its host.

Opening Companion's Windows shortcut again opens or focuses the existing
dashboard instead of starting a second tray instance. Special K uses its private
component folder and `Global` configuration to hide its HUD and startup banner.
Its explicit injection mode selects D3D11 through the clone's `SpecialK.d3d11`
marker. Changes require restarting the managed LS process.

## Add-on host and packaging

The addon host is pinned to FriedSnowman build-11 with Companion overlay revision 1.
The build verifies source/release archive digests, compiles the host, and retains
the release's unchanged NR/upscaler binaries, corresponding source and licences.
Run `python scripts/build_addon_manager.py` before packaging. Companion's controls
use the new NR schema directly; Echo-only processors are not included.

The existing host remains the engine integration. ReShade, Special K and custom
DLLs are explicitly loaded by that host from full paths beneath
`.companion/components/`, with identities and SHA-256 hashes declared in
`.companion/components.json`. The startup hook initializes selected components
before LS can create graphics devices. ReShade and Special K do not occupy
`dxgi.dll`, `d3d11.dll` or another Windows proxy filename. Conflicting loaded
copies and invalid component plans stop startup. Native host add-ons continue to
use their SDK manifests. Build the private-settings bootstrap with
`python scripts/build_runtime_isolation.py` before packaging (requires the .NET SDK).
DLL filenames are stable: `ReShade64.dll`, `SpecialK64.dll`, and custom slots
`LSC_CustomAddon1.dll`, `LSC_CustomAddon2.dll`, etc. Updating a binary changes its
manifest checksum without changing its slot name.

Host status comes from the loaded LS process and is checked against its PID,
creation time and a fresh sample. The host's capture diagnostics are advisory;
scaling confirmation continues to use native LS log/window evidence. The
managed host is pinned for the process lifetime and settings use stopped reloads.
GPU image quality and performance require live validation on supported hardware;
the synthetic smoke test validates startup, IPC and shutdown only.

Packaged launches of LS temporarily clear PyInstaller's private DLL search
directory so external programs resolve their own runtime dependencies. See
[PyInstaller's external-program guidance](https://pyinstaller.org/en/stable/common-issues-and-pitfalls.html#launching-external-programs-from-the-frozen-application).

The build intentionally uses PyInstaller's one-folder mode. PyInstaller advises
against granting administrator privileges to one-file bundles because they unpack
executable dependencies into a temporary directory before starting.

## Development

For tray-app development, use the dependency-free reload launcher:

```powershell
python run_test_companion.py
```

It watches companion Python and dashboard files, gracefully stops the child it
launched, and relaunches it after a short debounce. Add `--include-extension` to
restart on Chrome extension JavaScript/CSS/HTML changes as well. Press Ctrl+C in
the watcher terminal to stop both the watcher and its companion child.

### Experimental cached runtime

The application uses `managed_runtime.py` for the private installations
and settings described above. The separate recipe cache below remains
experimental.

`companion/services/runtime_cache.py` is a staging prototype, not yet connected
to normal Lossless Scaling launches. It requires an explicit, verified pristine
file manifest rather than copying an already modified Steam installation.
Addon runtimes receive a private `Lossless.dll` manager and
`Lossless_original.dll` engine; vanilla runtimes retain the original
`Lossless.dll`. DLLs and per-profile INI/JSON files are real copies, not links.

Shader/texture directories can use Windows junctions to cache-owned asset
snapshots, with a copy fallback. These links never target Steam. Junctions are
not read-only: edits affect their shared cache target, and subsequent integrity
checks reject modified assets. Unchanged runtime recipes reuse their generation
without resetting edited configs; changed inputs create a separate generation.
Old generations are retained to avoid disrupting running processes. The prototype
rejects unexpected runtime files; handling legitimate new LS output files,
generation eviction, Steam launch behavior and executable-path-specific GPU rules
must be addressed before production integration.

Run the isolated tests (no real LS launch):

```powershell
python -m pytest tests/test_runtime_cache.py -q
```

### Experimental multi-instance probe

The older Windows-only probe supports read-only inventory. Its `Launch` and
`Full` modes are disabled because overriding environment variables alone does
not redirect the Windows known-folder API used by LS. Production launches use
Companion's mandatory managed runtime and verified startup hook.

Start with the non-mutating inventory:

```powershell
.\scripts\Test-LosslessScalingMultiInstance.ps1 `
  -LosslessScalingExe 'D:\SteamLibrary\steamapps\common\Lossless Scaling\LosslessScaling.exe' `
  -Mode Inventory
```

Native isolation and pre-Main component loading are tested by
`tests/test_managed_runtime.py`; build instructions are in `native/README.md`.
