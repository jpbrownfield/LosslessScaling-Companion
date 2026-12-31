# Release notes

## Unreleased

## v1.4.1-beta

**Benchmarks.** The Benchmark tab groups each test with its settings and run button. The Addon Manager comparison and standard test now use the same installed add-ons and deployment records as the dashboard. If setup fails, the tab shows the reason.

## v1.4.0

**Per-profile Addon Manager.** Clear Enable Addon Manager above the Lossless Scaling settings to run a profile without add-ons or custom DLLs. Companion keeps your settings for when you turn it back on.

**Addon Manager performance.** The host skips unused compute callbacks and only times frames during requested measurements. In Benchmark, compare source and scaled FPS, 1% lows and frame time variance with Addon Manager on and off.

## v1.3.1-beta

**In-game overlays.** Companion gives the game time to regain focus when an overlay opens during startup. During scaling, adaptive RTSS keeps monitoring the game, and Companion follows replacement game windows confirmed by LS. Brief gaps in output detection no longer end the session immediately.

**Game profiles.** Companion can match a game by its executable name even when Windows withholds the full path. The game can also appear in Add Profile while its window is visible.

**Scaling confirmation.** The updated Companion Addon Host restores start and stop events that went missing in Build 11. Companion can now confirm scaling even when it misses the output window. Failure notifications show the reason or LS error code when available.

## addon-host-build-11-lsc.2

**Companion Addon Host build-11-lsc.2** restores the scaling start and stop events missing in Build 11. Companion can use these events to confirm scaling when it cannot detect the output window.

This download contains the host ZIP and its SHA-256 checksum. Companion v1.3.0 still installs its bundled host. The next Companion update will include this fix.

## v1.3.0

**GPU and display calibration.** Companion now checks frame output through the bundled Addon Host, so it can move to the next GPU or display without starting PresentMon each time. If the host cannot verify frames, Companion uses PresentMon when installed.

## v1.2.1-beta

**Lossless Scaling launches.** Companion closes conflicting copies of Lossless Scaling silently at startup. If you launch Lossless Scaling manually afterward, Companion closes that copy and shows a tray notification. Exit Companion first to run Lossless Scaling on its own.

**Help.** The new Help tab below Settings walks you through setting the scaling shortcut, calibrating displays, installing add-ons and creating profiles from the dashboard or tray. It also shows your overlay shortcuts and answers common setup questions.

## v1.2.0

**Profile upscaling.** The editor greys out the DLSS, FSR and XeSS add-ons until you install and enable Companion Addon Host in Add-ons. Existing selections stay saved. Lossless Scaling's built-in FSR remains available.

## v1.1.0

**Special K.** Companion now applies the profile's SDR-to-HDR settings each time Special K loads, even when it has a saved profile. Turning off conversion also turns off the temporary Windows HDR request. The Smooth Motion option has been removed.

**Neural Rendering.** The section starts collapsed in the profile editor. Select Neural Rendering in the navigation bar to open it.

## v1.0.2-beta

**Display calibration.** When automatic calibration is enabled, Companion stops scaling and starts calibration if it detects the wrong GPU or display. It skips automatic calibration while the PC is idle.

## v1.0.1-beta

**Start Menu.** Reinstalling or updating LS Companion now restores a missing shortcut if you selected it during setup. If you opted out, the shortcut stays off.

## v1.0.0

**Display calibration.** Calibration uses a lighter benchmark and shorter frame checks. It reuses the running Lossless Scaling instance when the first route already matches. Automatic checks now require a recent GPU or display mismatch and desktop activity.

**Live profiling.** Debug shows a graph only for GPUs that the game or Lossless Scaling is using.

**Overlay settings.** An open profile editor now reflects changes made in Addon Manager, including turning Neural Rendering off.

**AMD Neural Rendering.** The AMD plug-in appears in Addon Manager only after you download the AMD runtime.

## v0.14.0

**Live profiling.** Open Debug to see source and scaled FPS, the rendering GPU, output display and RTSS cap changes. Each GPU has a graph showing how much the game and Lossless Scaling use it. The graphs keep the last minute on screen and stop recording when you leave Debug.

**RTSS profiles.** New game profiles now appear in the RTSS application list after you save them in Companion.

**NVIDIA Neural Rendering.** You can download the RHI model when installing Addon Manager or add it later from Add-ons. Neural Rendering requires WGC.

**Updates.** If the dashboard was open when a Companion update started, it opens again when the update finishes.
