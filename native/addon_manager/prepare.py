"""Apply the small Companion overlay to an otherwise unmodified pinned checkout."""
from pathlib import Path
import argparse
import shutil


def replace_once(path, before, after):
    text = path.read_text(encoding="utf-8")
    if text.count(before) != 1:
        raise RuntimeError(f"Upstream drift in {path}: expected exactly one overlay anchor")
    path.write_text(text.replace(before, after), encoding="utf-8", newline="\n")


def patch_scaling_status(main):
    # Build 11 forwards LS status without the Core event read by ls_inspector.
    # Flush transitions even when the logger's normal 100 ms batch stays idle.
    anchor = "    RealFrameHook::Gate().ObserveStatus(state);"
    replace_once(main, anchor, anchor + """
    if (lsc::IsManagedHost()) {
        LOG_INFO("Core", "Scaling status %d (window %p, %dx%d -> %dx%d, resized %d, scale %.4f, error %d)",
                 state, static_cast<void*>(window), iw, ih, ow, oh, int(resized != 0), double(scale), error);
        eam::Logger::Instance().Flush();
    }""")


def patch_managed_startup(main):
    legacy = 'eam::GuiManager::StartGuiThread(addons.get(), [] { D3D11Hook::InstallDispatchHooks(); });'
    current = ('eam::GuiManager::StartGuiThread(addons.get(), [lossless] {\n'
               '        D3D11Hook::InstallDispatchHooks();\n'
               '        eam::features::scaling::InstallHooks(lossless);\n'
               '    });')
    text = main.read_text(encoding="utf-8")
    if text.count(legacy) + text.count(current) != 1:
        raise RuntimeError(f"Upstream drift in {main}: expected one known GUI startup sequence")
    before = current if current in text else legacy
    setup = ', [lossless] { eam::features::scaling::InstallHooks(lossless); }' if before == current else ''
    replace_once(main, before,
        'if (!lsc::StartManagedHost(addons.get(), [](eam::AddonManager* manager) { '
        'eam::GuiManager::StartGuiThread(manager); }' + setup + '))\n        ' + before)


def patch_capture_diagnostics(capture: Path):
    header = capture.with_suffix(".h")
    replace_once(header, 'void ObserveDevice(ID3D11Device*);',
                 'void ObserveDevice(ID3D11Device*, bool fromCapture=false);')
    replace_once(header, '    int fg = 0, capture = 0, scaler = 0;',
                 '    std::string adapterLuid;\n    bool captureAdapterObserved=false;\n'
                 '    int fg = 0, capture = 0, scaler = 0;')
    replace_once(capture, 'void ObserveDevice(ID3D11Device* device) {',
                 'void ObserveDevice(ID3D11Device* device, bool fromCapture) {')
    replace_once(capture, '        ObserveDevice(device.Get());',
                 '        ObserveDevice(device.Get(),true);')
    replace_once(capture, '    std::lock_guard<std::mutex> lock(diagnosticMutex);diagnostic.adapter=name;diagnostic.driver=driver;',
                 '    char luid[32]{};snprintf(luid,sizeof luid,"%08X:%08X",unsigned(desc.AdapterLuid.HighPart),unsigned(desc.AdapterLuid.LowPart));\n'
                 '    std::lock_guard<std::mutex> lock(diagnosticMutex);diagnostic.adapter=name;diagnostic.driver=driver;\n'
                 '    diagnostic.adapterLuid=luid;diagnostic.captureAdapterObserved=fromCapture;')
    replace_once(capture, 'diagnostic.captureError.clear();diagnostic.width=0;',
                 'diagnostic.captureAdapterObserved=false;diagnostic.captureError.clear();diagnostic.width=0;')
    replace_once(header, '#include <string>', '#include <string>\n#include "capture_trace.h"')
    replace_once(header, '    unsigned width = 0, height = 0, format = 0;',
                 '    CaptureTraceSnapshot trace;\n    unsigned width = 0, height = 0, format = 0;')
    replace_once(header, 'void CallbackFailed();', 'void CallbackEntering();\nvoid CallbackFailed();')
    replace_once(capture, 'Diagnostics diagnostic;', 'Diagnostics diagnostic;\nCaptureTrace captureTrace;')
    replace_once(capture, '    { std::lock_guard<std::mutex> lock(diagnosticMutex);diagnostic.captureError=detail; }',
                 '    captureTrace.Count(CaptureStep::Unsupported);\n'
                 '    { std::lock_guard<std::mutex> lock(diagnosticMutex);diagnostic.captureError=detail; }')
    replace_once(capture, '    return host->InvokeRealFrame(frame, history);',
                 '    captureTrace.Count(CaptureStep::HandoffAttempt);\n'
                 '    bool accepted=false;\n'
                 '    const bool substitute=host->InvokeRealFrame(frame, history, &accepted);\n'
                 '    captureTrace.Count(accepted?CaptureStep::HandoffAccepted:CaptureStep::HandoffDeclined);\n'
                 '    return substitute;')
    replace_once(capture, 'dispatches=0;captures=0;lastDispatch=0;lastCapture=0;settingsAt=GetTickCount64();',
                 'dispatches=0;captures=0;lastDispatch=0;lastCapture=0;settingsAt=GetTickCount64();\n'
                 '    captureTrace.Reset();')
    replace_once(capture, 'void CallbackFailed(){support=EamFrameSupport::CallbackFailed;}',
                 'void CallbackEntering(){captureTrace.Count(CaptureStep::CallbackEntered);}\n'
                 'void CallbackFailed(){support=EamFrameSupport::CallbackFailed;}')
    replace_once(capture, 'd.lastDispatch=lastDispatch;d.lastCapture=lastCapture;d.settingsAt=settingsAt;return d;',
                 'd.lastDispatch=lastDispatch;d.lastCapture=lastCapture;d.settingsAt=settingsAt;\n'
                 '    d.trace=captureTrace.Snapshot();return d;')


def check_capture_contract(text):
    # Our observer replaces Before/After. Require review if upstream changes
    # the shader identities, writer contract or LSFG 4 history validation.
    for anchor in ("sha!=eam::ls::Lsfg3Capture", "sha!=eam::ls::Lsfg4Capture",
                   "sha!=eam::ls::Nis && sha!=eam::ls::NisHdr",
                   "x!=(d.Width+63)/64", "writable ? uav.Get() : nullptr"):
        if text.count(anchor) != 1:
            raise RuntimeError(f"Upstream drift in real-frame capture: {anchor}")


def patch_capture_observer(capture: Path):
    header = capture.with_suffix(".h")
    replace_once(header, 'void SettingsChanging();',
                 'void SettingsChanging();\nvoid EnableCaptureObservation(bool);\nbool CaptureObservationEnabled();\n'
                 '#ifdef LSC_CAPTURE_OBSERVER_TEST\nvoid VerifyCaptureFixture(EamLsRuntime version=EamLsRuntime::V322);\n#endif')
    text = capture.read_text(encoding="utf-8")
    check_capture_contract(text)
    begin = text.index('void Before(eam::HostImpl*')
    end = text.index('void Shutdown()', begin)
    replace_once(capture, text[begin:end], '#include "capture_observer.inc"\n')
    replace_once(capture, '    ++captures; lastCapture=GetTickCount64();', '')
    replace_once(capture, '    std::lock_guard<std::mutex> lock(diagnosticMutex);diagnostic.adapter=name;diagnostic.driver=driver;',
                 '    std::lock_guard<std::mutex> lock(diagnosticMutex);\n'
                 '    if(!fromCapture&&diagnostic.captureAdapterObserved)return;\n'
                 '    diagnostic.adapter=name;diagnostic.driver=driver;')


def patch_passthrough(manager: Path):
    source = manager / "src/features/reshade_passthrough.cpp"
    header = manager / "src/features/reshade_passthrough.h"
    replace_once(source, '#include <atomic>', '#include <atomic>\n#include <mutex>\n#include <map>\n#include <MinHook.h>\n#include "../core/hook_util.h"')
    replace_once(header, 'void ForcePassthroughForTest(bool on);',
                 'bool CompanionControlAvailable();\nbool CompanionControlPending();\n'
                 'bool CompanionOverlayRequested();\nvoid CompanionFocusForTest(int focused);\n'
                 'const char* CompanionControlError();\n'
                 'void RequestCompanionPassthrough(bool on, unsigned long targetPid=0, unsigned long long targetHwnd=0);\n\n'
                 'void ForcePassthroughForTest(bool on);')
    control = (Path(__file__).parent / "passthrough_control.inc").read_text(encoding="utf-8")
    focus = (Path(__file__).parent / "passthrough_focus.inc").read_text(encoding="utf-8")
    replace_once(source, 'void Watch() {',
                 'void ProtectCompanionPresentation(HWND hwnd, bool enabled);\n' + control + '\n' + focus + '\nvoid Watch() {')
    replace_once(source, '        if (g_passthroughOn && !FocusIsOurs()) {',
                 '        ApplyCompanionRequest();\n'
                 '        if (g_companionControlled) UpdateCompanionFocus();\n'
                 '        if (!g_companionControlled && g_passthroughOn && !FocusIsOurs()) {')
    replace_once(source, 'if (down && !wasDown && !g_simulating && FocusIsOurs()) {',
                 'if (!g_companionControlled && down && !wasDown && !g_simulating && FocusIsOurs()) {')
    replace_once(source, '    LoadSettings();\n    g_running = true;',
                 '    LoadSettings();\n'
                 '    g_companionControlled = Cfg().Get(kId, "companion_control", "0") == "1";\n'
                 '    g_companionError = 0;\n'
                 '    if (g_companionControlled && !InstallCompanionFocusGuard()) g_companionError = 5;\n'
                 '    g_companionRequest = -1;\n    g_companionWanted = false;\n'
                 '    g_companionFocusForTest = -1;\n    g_running = true;')
    replace_once(source, '    g_passthroughOn = false;\n    RestoreAll();',
                 '    if (g_companionControlled) { g_companionRequest=0; ApplyCompanionRequest(); }\n'
                 '    g_passthroughOn = false;\n    RestoreAll();')
    replace_once(source, 'void ForcePassthroughForTest(bool on) {',
                 'bool CompanionControlAvailable() { return g_running && g_companionControlled && g_focusGuardReady; }\n'
                 'bool CompanionControlPending() { return g_companionApplying || g_companionRequest >= 0; }\n'
                 'bool CompanionOverlayRequested() { return g_companionWanted; }\n'
                 'const char* CompanionControlError() { return CompanionErrorText(); }\n'
                 'void CompanionFocusForTest(int focused) { g_companionFocusForTest=focused; }\n'
                 'void RequestCompanionPassthrough(bool on, unsigned long targetPid, unsigned long long targetHwnd) {\n'
                 '    if (!CompanionControlAvailable()) return;\n'
                 '    std::lock_guard<std::mutex> lock(g_companionRequestMutex);\n'
                 '    g_companionRequestTarget=reinterpret_cast<HWND>(targetHwnd);\n'
                 '    g_companionRequestTargetPid=targetPid;\n'
                 '    g_companionError=0;\n'
                 '    g_companionRequest = on ? 1 : 0;\n}\n\n'
                 'void ForcePassthroughForTest(bool on) {')
    replace_once(source, 'void RenderOptions() {',
                 'void RenderOptions() {\n    if (g_companionControlled) {\n'
                 '        ImGui::TextDisabled("Input passthrough follows Companion overlay toggle.");\n'
                 '        return;\n    }')
    # Select the presentation rather than the hidden/auxiliary manager window.
    replace_once(source,
                 '        if (BelongsToUs(hwnd) && IsWindowVisible(hwnd)) { *(HWND*)out = hwnd; return FALSE; }',
                 '        wchar_t cls[64]{};GetClassNameW(hwnd,cls,64);\n'
                 '        if (!BelongsToUs(hwnd) || !IsWindowVisible(hwnd) || IsIconic(hwnd) ||\n'
                 '            wcscmp(cls,L"LSAddonManagerClass")==0 ||\n'
                 '            (!g_ignoreFocusForTest && wcscmp(cls,L"LosslessScaling")!=0)) return TRUE;\n'
                 '        RECT rect{},best{};GetWindowRect(hwnd,&rect);\n'
                 '        if (*(HWND*)out) GetWindowRect(*(HWND*)out,&best);\n'
                 '        if ((rect.right-rect.left)*static_cast<long long>(rect.bottom-rect.top) >\n'
                 '            (best.right-best.left)*static_cast<long long>(best.bottom-best.top)) *(HWND*)out=hwnd;')
    replace_once(source, '        if (BelongsToUs(top) && IsWindowVisible(top) && !IsManagerWindow(top)) {',
                 '        wchar_t cls[64]{};GetClassNameW(top,cls,64);\n'
                 '        if (BelongsToUs(top) && IsWindowVisible(top) && !IsManagerWindow(top) &&\n'
                 '                (g_ignoreFocusForTest || wcscmp(cls,L"LosslessScaling")==0)) {')
    replace_once(manager / "src/features/reshade_windows.cpp",
                 'exStyle & ~(WS_EX_TRANSPARENT | WS_EX_NOACTIVATE | WS_EX_LAYERED)',
                 'exStyle & ~(WS_EX_TRANSPARENT | WS_EX_NOACTIVATE)')
    # Opening/resuming overlay input must leave the game in the foreground.
    # A deliberate click can still activate ReShade for keyboard/text input.
    windows = manager / "src/features/reshade_windows.cpp"
    text = windows.read_text(encoding="utf-8")
    start = text.index('void BringForward(HWND hwnd) {')
    end = text.index('\n} // namespace', start)
    text = text[:start] + (
        'void BringForward(HWND hwnd) {\n'
        '    SetWindowPos(hwnd, HWND_TOPMOST, 0, 0, 0, 0,\n'
        '                 SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE | SWP_FRAMECHANGED);\n'
        '}\n'
    ) + text[end:]
    windows.write_text(text, encoding="utf-8")
    replace_once(windows,
                 'SWP_NOMOVE | SWP_NOSIZE | SWP_FRAMECHANGED | SWP_NOZORDER);',
                 'SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE | SWP_FRAMECHANGED | SWP_NOZORDER);')
    # GWL_EXSTYLE alone does not undo HWND_TOPMOST. Restore Z order explicitly,
    # and never activate a window while yielding focus to another application.
    replace_once(manager / "src/features/reshade_windows.cpp",
                 'SetWindowPos(hwnd, nullptr, 0, 0, 0, 0, SWP_NOMOVE | SWP_NOSIZE | SWP_NOZORDER | SWP_FRAMECHANGED);',
                 'SetWindowPos(hwnd, (s.exStyle & WS_EX_TOPMOST) ? HWND_TOPMOST : HWND_NOTOPMOST,\n'
                 '                         0,0,0,0,SWP_NOMOVE|SWP_NOSIZE|SWP_NOACTIVATE|SWP_FRAMECHANGED);')
    test = manager / "tools/features_test.cpp"
    harness = (Path(__file__).parent / "passthrough_test.inc").read_text(encoding="utf-8")
    replace_once(test, 'int main(int argc, char** argv) {', harness + '\nint main(int argc, char** argv) {')
    replace_once(test, '    printf("== the list of features\\n");',
                 '    if (argc>1 && !strcmp(argv[1], "companion")) {\n'
                 '        CompanionPassthroughOnce();\n'
                 '        std::error_code ec;fs::remove_all(dir,ec);return g_fail ? 1 : 0;\n    }\n\n'
                 '    printf("== the list of features\\n");')


def prepare(source: Path):
    overlay = Path(__file__).resolve().parent
    manager = source / "manager"
    capture = source / "manager/src/core/real_frame_hook.cpp"
    replace_once(capture, '    while(host->RealFrameRequired())Sleep(25);\n', '')
    replace_once(capture, '        if(!host->RealFrameRequired())return;\n        Sleep(25);',
                 '        return; // Unsupported NR must not block ordinary LS compute work.')
    replace_once(capture, '        PauseUnsupported(host,EamFrameSupport::UnrecognizedShader,"No bytecode identity on the LS compute shader; restart LS and check hook installation");',
                 '        // ReShade and other unrelated compute passes may have no LS identity.\n'
                 '        // Skip them; only a positively identified capture belongs to NR.')
    dispatch = manager / "src/core/d3d11_hook.cpp"
    replace_once(dispatch, '#include "d3d11_hook.h"',
                 '#include "d3d11_hook.h"\n#include "context_identity.h"')
    replace_once(dispatch, '    if (!IsLossless(context)) g_lsContexts[g_nextContext.fetch_add(1) % kContexts].store(context, std::memory_order_release);',
                 '    // Resolve proxy identity once at device creation, never on the render path.\n'
                 '    const auto nativeContext=lsc::NativeDispatchContext(context);\n'
                 '    if (!nativeContext) { RealFrameHook::HookFailed("Cannot identify LS immediate context"); return; }\n'
                 '    if (!IsLossless(nativeContext.Get())) g_lsContexts[g_nextContext.fetch_add(1) % kContexts].store(nativeContext.Get(), std::memory_order_release);\n'
                 '    if (nativeContext.Get()!=context) LOG_INFO("D3D11Hook", "Tracking native context %p behind proxy %p", nativeContext.Get(), context);')
    patch_passthrough(manager)
    # ReShade also detours the system D3D11 entry points. Its D3D11 hook skips
    # WARP devices, so keep the small manager UI on software rendering. LS and
    # the add-ons retain their existing hardware devices and rendering paths.
    window_device = manager / "src/gui/window/window_device.cpp"
    replace_once(window_device, 'D3D_DRIVER_TYPE_HARDWARE, nullptr, 0, levels',
                 'D3D_DRIVER_TYPE_WARP, nullptr, 0, levels')
    replace_once(manager / "src/gui/window/window_device.h",
                 'and is created from the system\'s d3d11.dll and dxgi.dll directly so a ReShade sitting in the folder cannot get in between.',
                 'and uses the system WARP software renderer, which ReShade skips even when it hooks system D3D11 calls.')
    host_h = manager / "src/host/host_impl.h"
    host_cpp = manager / "src/host/host_impl.cpp"
    replace_once(host_h, 'private:\n', 'private:\n    friend struct CompanionRoutingTest;\n')
    # A writer can handle a frame directly without requesting a copy.
    replace_once(host_h, 'bool InvokeRealFrame(const EamRealFrame&, void* historyUav = nullptr);',
                 'bool InvokeRealFrame(const EamRealFrame&, void* historyUav = nullptr, bool* accepted = nullptr);')
    replace_once(host_h, 'bool RealFrameRequired() const { return m_realRequired.load(std::memory_order_acquire); }',
                 'bool RealFrameRequired() const;\n    unsigned SelectRealFrameAdapter(void* device);')
    replace_once(host_h, 'Hook<EamRealFrameCallback> m_realHook{};',
                 'Hook<EamRealFrameCallback> m_realHook{}, m_amdRealHook{};\n'
                 '    std::atomic<void*> m_amdRealModule{nullptr};\n'
                 '    std::atomic<bool> m_amdRealRequired{false};\n'
                 '    std::atomic<bool> m_nativeNr{false};\n'
                 '    std::atomic<uint32_t> m_boundRealVendor{0};\n'
                 '    std::atomic<uint32_t> m_realVendor{0};')
    replace_once(host_cpp, '#include "host_impl.h"',
                 '#include "host_impl.h"\n#include "../core/companion_bridge.h"\n'
                 '#include <d3d11.h>\n#include <dxgi.h>\n#include <wrl/client.h>')
    text = host_cpp.read_text(encoding="utf-8")
    begin = text.index('bool HostImpl::SetRealFrameCallback(')
    end = text.index('// ---- live status and metrics', begin)
    replace_once(host_cpp, text[begin:end], '#include "../core/companion_real_frame.inc"\n\n')
    replace_once(host_cpp, '    for (auto& hook : m_preHooks) {',
                 '    for (auto& hook : m_preHooks) {\n        if(!lsc::AllowDispatchModule(hook.module))continue;')
    replace_once(host_cpp, '        if (!CallPost(hook.callback, x, y, z, hook.owner))',
                 '        if (lsc::AllowDispatchModule(hook.module) && !CallPost(hook.callback, x, y, z, hook.owner))')
    replace_once(host_cpp, '    return removed;\n}',
                 '    const auto amd = reinterpret_cast<uintptr_t>(m_amdRealModule.load());\n'
                 '    if (amd >= begin && amd < end) {\n'
                 '        std::lock_guard<std::mutex> lock(m_realMutex);\n'
                 '        if (inside(m_amdRealHook)) {\n'
                 '            m_amdRealHook={};m_amdRealModule.store(nullptr);m_amdRealRequired.store(false);++removed;\n'
                 '        }\n    }\n    return removed;\n}')
    replace_once(host_cpp, 'm_postHooks.size() + HasRealFrameCallback();',
                 'm_postHooks.size() + (m_realKind.load()!=RealKind::None) + (m_amdRealModule.load()!=nullptr);')
    replace_once(host_h, 'return m_realKind.load() != RealKind::None;',
                 'return m_realKind.load() != RealKind::None || m_amdRealModule.load();')
    replace_once(host_h, '        const auto kind = m_realKind.load(std::memory_order_acquire);',
                 '        if (m_amdRealModule.load() && m_realVendor.load()==0x1002) return true;\n'
                 '        const auto kind = m_realKind.load(std::memory_order_acquire);')
    capture = manager / "src/core/real_frame_hook.cpp"
    main = manager / "src/core/main.cpp"
    replace_once(main, '#include "../gui/gui_manager.h"',
                 '#include "../gui/gui_manager.h"\n#include "companion_bridge.h"')
    patch_managed_startup(main)
    patch_scaling_status(main)
    # Keep managed DXGI scaling available. Forward the actual capture value to
    # LS and the real-frame observer. EamProfileSupport still rejects DXGI NR.
    gate = manager / "src/core/scaling_gate.h"
    replace_once(gate, "bool Apply(int capture, Forward forward)",
                 "bool Apply(int capture, Forward forward, bool managed = false)")
    replace_once(gate, "if (EamDecodeCapture(runtime_, capture) != EamLsCapture::Wgc) {",
                 "const auto api = EamDecodeCapture(runtime_, capture);\n"
                 "        if (api != EamLsCapture::Wgc && !(managed && api == EamLsCapture::Dxgi)) {")
    replace_once(main, "RealFrameHook::SetSettings(frameGenType, captureApi, scalingType, hdrSupport != 0);\n    })) {",
                 "RealFrameHook::SetSettings(frameGenType, captureApi, scalingType, hdrSupport != 0);\n"
                 "    }, lsc::IsManagedHost())) {")
    # Build 11's instance::Detach already avoids calling into add-ons on exit.
    # Companion shows the existing HWND from its own shortcuts. Keep the GUI's
    # hidden flag in sync so an external ShowWindow wakes its blocked render loop.
    replace_once(manager / "src/gui/gui_manager.cpp", '    case WM_SIZE:',
                 '    case WM_SHOWWINDOW:\n        g.hidden = !wParam;\n        break;\n\n    case WM_SIZE:')
    # Companion ships a patched host. Its own updater must remain the source of
    # updates, and upstream's consent prompt must not reveal the hidden panel.
    updates = manager / "src/gui/widgets/update_notice.cpp"
    if updates.is_file():
        managed = ('ConfigManager::Instance().GlobalGetOr<bool>("companion", "managed", false) || '
                   'ConfigManager::Instance().GlobalGetOr<bool>("companion", "headless", false)')
        replace_once(updates, 'void InitializeUpdateCheck(updates::Checker& checker) {',
                     'void InitializeUpdateCheck(updates::Checker& checker) {\n'
                     f'    if ({managed}) {{ checker.SetPolicy(updates::Policy::Disabled); return; }}')
        replace_once(updates, 'void RenderUpdateSettings(updates::Checker& checker) {',
                     'void RenderUpdateSettings(updates::Checker& checker) {\n'
                     f'    if ({managed}) {{ ImGui::TextDisabled("Updates are provided by Lossless Scaling Companion."); return; }}')
    patch_capture_diagnostics(capture)
    patch_capture_observer(capture)
    status_text = manager / "src/gui/window/status_text.cpp"
    replace_once(status_text,
                 '    std::string text="LS GPU: "+(d.adapter.empty()?std::string("not observed yet"):d.adapter);',
                 '    std::string text=std::string(d.captureAdapterObserved?"Capture GPU: ":"Observed LS device (capture unverified): ") +\n'
                 '        (d.adapter.empty()?std::string("not observed yet"):d.adapter);\n'
                 '    if(!d.adapterLuid.empty())text+=" [LUID "+d.adapterLuid+"]";')
    gui_test = manager / "tools/gui_test.cpp"
    replace_once(gui_test, '    capture.adapter="GPU A";',
                 '    capture.adapter="GPU A";\n'
                 '    Check("status: first device is not a verified capture adapter",\n'
                 '        MachineSummary(capture,machine,gpu).find("capture unverified")!=std::string::npos);\n'
                 '    capture.captureAdapterObserved=true;capture.adapterLuid="00000000:00001234";')
    replace_once(gui_test, 'hardware.find("LS GPU: GPU A")', 'hardware.find("Capture GPU: GPU A [LUID 00000000:00001234]")')
    probe = manager / "tools/capture_probe.cpp"
    replace_once(probe, '#include "src/core/real_frame_hook.h"',
                 '#include "src/core/real_frame_hook.h"\n#include "src/core/hdr_probe.h"')
    replace_once(probe, 'D3D11Hook::Initialize(&host,ls);D3D11Hook::InstallDispatchHooks();',
                 'D3D11Hook::Initialize(&host,ls);D3D11Hook::InstallDispatchHooks();\n'
                 '    const bool lsPacing=getenv("EAM_PROBE_LS_PACING")!=nullptr;\n'
                 '    if(lsPacing){lsc::StartHdrProbe();lsc::EnablePresentationMonitoring(true);}')
    replace_once(probe, '    stop();',
                 '    if(lsPacing) {\n'
                 '        const auto pacing=lsc::PresentationPacingSnapshot();\n'
                 '        printf("LS pacing intervals=%zu median_ms=%.4f p95_ms=%.4f maximum_ms=%.4f relative_stalls=%zu present_p95_ms=%.4f measurement_only=1\\n",\n'
                 '            pacing.intervals,pacing.medianMs,pacing.p95Ms,pacing.maximumMs,pacing.relativeStalls,pacing.presentP95Ms);\n'
                 '        if(pacing.intervals<30)++failures;\n'
                 '        printf("LS pacing coverage observed=%llu successful=%llu eligible=%llu\\n",\n'
                 '            pacing.observedPresents,pacing.successfulPresents,pacing.eligiblePresents);\n'
                 '    }\n'
                 '    stop();')
    replace_once(probe, '        }Sleep(16);}',
                 '        }\n'
                 '        if(lsPacing) {\n'
                 '            static ULONGLONG nextRenewal=0;\n'
                 '            if(GetTickCount64()>=nextRenewal){lsc::EnablePresentationMonitoring(true);nextRenewal=GetTickCount64()+2000;}\n'
                 '            if(GetForegroundWindow()!=window)SetForegroundWindow(window);\n'
                 '        }\n'
                 '        Sleep(16);}')
    replace_once(probe, 'CloseHandle(child.hProcess);CloseHandle(child.hThread);',
                 'if(WaitForSingleObject(child.hProcess,3000)==WAIT_TIMEOUT) {\n'
                 '        TerminateProcess(child.hProcess,1);WaitForSingleObject(child.hProcess,3000);\n'
                 '    }\n'
                 '    CloseHandle(child.hProcess);CloseHandle(child.hThread);')
    replace_once(probe, '    printf("Frame support %u\\n",(unsigned)host.GetRealFrameSupport());',
                 '    printf("Frame support %u\\n",(unsigned)host.GetRealFrameSupport());\n'
                 '    const auto trace=RealFrameHook::GetDiagnostics().trace;\n'
                 '    const auto adapter=RealFrameHook::GetDiagnostics();\n'
                 '    printf("Capture adapter %s luid=%s verified=%u\\n",adapter.adapter.c_str(),adapter.adapterLuid.c_str(),adapter.captureAdapterObserved?1u:0u);\n'
                 '    for(const auto& entry:trace.counts)printf("Capture trace %s %llu\\n",entry.first.c_str(),static_cast<unsigned long long>(entry.second));\n'
                 '    for(const auto& shader:trace.shaders)printf("Capture shader %s\\n",shader.c_str());')
    dispatch = manager / "src/core/d3d11_hook.cpp"
    replace_once(host_h, 'bool HasRealFrameCallback() const {',
                 'bool HasDispatchWork() const { return m_preCount.load(std::memory_order_relaxed) || '
                 'm_postCount.load(std::memory_order_relaxed) || HasRealFrameCallback(); }\n'
                 '    bool HasRealFrameCallback() const {')
    replace_once(dispatch, '    eam::HostImpl* const host = g_host.load(std::memory_order_acquire);\n'
                 '    if (host) RealFrameHook::Before(host, ctx, x, y, z);',
                 '    if (host) RealFrameHook::Before(host, ctx, x, y, z);')
    replace_once(dispatch, '    t_dispatching = ctx;',
                 '    eam::HostImpl* const host = g_host.load(std::memory_order_acquire);\n'
                 '    if (!host || (!host->HasDispatchWork() && !RealFrameHook::CaptureObservationEnabled())) {\n'
                 '        original(ctx, x, y, z); return;\n'
                 '    }\n    t_dispatching = ctx;')
    replace_once(dispatch, '#include "d3d11_hook.h"', '#include "d3d11_hook.h"\n#include "hdr_probe.h"')
    replace_once(dispatch, 'if (t_dispatching || !ctx || !IsLossless(ctx))',
                 'if (lsc::IsHdrProbeDispatch() || t_dispatching || !ctx || !IsLossless(ctx))')
    for name in ("companion_bridge.h", "companion_bridge.cpp", "component_loader.h", "component_loader.cpp", "context_identity.h", "hdr_probe.h", "hdr_probe.cpp", "pacing_probe.h", "pacing_probe_test.cpp", "presentation_binding_test.inc", "cursor_guard.h", "cursor_guard.cpp", "cursor_cache.h", "cursor_cache.cpp", "cursor_cache_contract.h", "cursor_test.cpp", "capture_trace.h", "capture_trace_test.cpp", "capture_observer.inc", "capture_observer_test.inc", "companion_real_frame.inc", "headless_smoke.cpp", "fake_engine.cpp", "routing_fixture.cpp", "routing_test.cpp", "panel_test.cpp"):
        shutil.copy2(overlay / name, manager / "src/core" / name)
    with (manager / "CMakeLists.txt").open("a", encoding="utf-8") as output:
        output.write('\n# Companion overlay: rendering sources and SDK are unchanged.\n'
                     'foreach(feature_test eam_featurestest eam_fpstest)\n'
                     '  if(TARGET ${feature_test})\n'
                     '    target_sources(${feature_test} PRIVATE src/core/hook_util.cpp)\n'
                     '  endif()\n'
                     'endforeach()\n'
                     'target_sources(Lossless PRIVATE src/core/companion_bridge.cpp src/core/component_loader.cpp src/core/hdr_probe.cpp src/core/cursor_guard.cpp src/core/cursor_cache.cpp)\n'
                     'foreach(test_target eam_uipreview eam_coretest eam_sampletest eam_guitest eam_captureprobe)\n'
                     '  target_sources(${test_target} PRIVATE src/core/companion_bridge.cpp src/core/component_loader.cpp src/core/hdr_probe.cpp src/core/cursor_guard.cpp src/core/cursor_cache.cpp)\n'
                     '  target_compile_definitions(${test_target} PRIVATE LSC_HOST_VERSION="${LSC_HOST_VERSION}")\n'
                     'endforeach()\n'
                     'target_compile_definitions(Lossless PRIVATE LSC_HOST_VERSION="${LSC_HOST_VERSION}")\n'
                     'target_compile_options(Lossless PRIVATE /MP4 /FS)\n'
                     'set_property(TARGET Lossless PROPERTY MSVC_RUNTIME_LIBRARY "MultiThreaded$<$<CONFIG:Debug>:Debug>")\n'
                     'add_executable(lsc_headless_smoke src/core/headless_smoke.cpp)\n'
                     'add_executable(lsc_capture_trace_test src/core/capture_trace_test.cpp)\n'
                     'add_executable(lsc_pacing_probe_test src/core/pacing_probe_test.cpp)\n'
                     'add_library(lsc_fake_engine SHARED src/core/fake_engine.cpp)\n'
                     'add_executable(lsc_panel_test src/core/panel_test.cpp src/gui/window/window_device.cpp)\n'
                     'target_link_libraries(lsc_panel_test d3d11 dxgi user32)\n'
                     'add_executable(lsc_cursor_test src/core/cursor_test.cpp src/core/cursor_guard.cpp src/core/cursor_cache.cpp src/core/hook_util.cpp)\n'
                     'target_include_directories(lsc_cursor_test PRIVATE ${minhook_SOURCE_DIR}/include)\n'
                     'target_link_libraries(lsc_cursor_test user32 minhook)\n'
                     'set_target_properties(lsc_fake_engine PROPERTIES OUTPUT_NAME "Lossless_original")\n'
                     'get_target_property(routing_sources eam_coretest SOURCES)\n'
                     'list(REMOVE_ITEM routing_sources tools/core_test.cpp)\n'
                     'add_executable(lsc_routing_test ${routing_sources} src/core/routing_test.cpp)\n'
                     'get_target_property(routing_includes eam_coretest INCLUDE_DIRECTORIES)\n'
                     'target_include_directories(lsc_routing_test PRIVATE ${routing_includes})\n'
                     'target_compile_definitions(lsc_routing_test PRIVATE LSC_HOST_VERSION="${LSC_HOST_VERSION}")\n'
                      'target_compile_definitions(lsc_routing_test PRIVATE LSC_CAPTURE_OBSERVER_TEST)\n'
                     'target_compile_options(lsc_routing_test PRIVATE /MP4 /FS)\n'
                     'target_link_libraries(lsc_routing_test d3d11 dxgi d3dcompiler bcrypt minhook)\n'
                     'foreach(vendor DLSSNR02 LSC_AMDNR)\n'
                     '  add_library(lsc_fixture_${vendor} SHARED src/core/routing_fixture.cpp)\n'
                     '  target_include_directories(lsc_fixture_${vendor} PRIVATE sdk/include)\n'
                     '  set_target_properties(lsc_fixture_${vendor} PROPERTIES OUTPUT_NAME ${vendor} RUNTIME_OUTPUT_DIRECTORY_RELEASE "${CMAKE_BINARY_DIR}/Release/routing-fixtures")\n'
                     '  add_dependencies(lsc_routing_test lsc_fixture_${vendor})\n'
                     'endforeach()\n')


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("source", type=Path)
    prepare(parser.parse_args().source)
