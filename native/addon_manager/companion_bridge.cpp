// SPDX-License-Identifier: MIT
// Companion owns settings through stopped-profile deployment. This endpoint is
// bounded telemetry plus an explicit on/off request for overlay input passthrough.
// No paths, configuration writes, or GPU frame data are accepted.
#include "companion_bridge.h"
#include "hdr_probe.h"
#include "component_loader.h"
#include "cursor_guard.h"
#include "cursor_cache.h"
#include "d3d11_hook.h"
#include "real_frame_hook.h"
#include "../addon/addon_manager.h"
#include "../config/config_manager.h"
#include "../host/metrics.h"
#include "../features/reshade_passthrough.h"
#include "../log/logger.h"
#include "eam/real_frame_status.h"
#include "imgui.h"
#include <atomic>
#include <cstring>
#include <filesystem>
#include <fstream>
#include <string>
#include <tlhelp32.h>

namespace lsc {
namespace {
std::atomic<bool> headless{false};
std::atomic<bool> managed{false};
void (*startPanel)(eam::AddonManager*) = nullptr;
std::function<void()> initializeFeatures;
std::atomic<unsigned> scalingVendor{0};
std::atomic<unsigned> nrDriverVendor{0};
std::atomic<bool> blockSm86{false};
std::atomic<void*> nvidiaSrModule{nullptr}, nvidiaNrModule{nullptr};
std::atomic<bool> automaticNr{false};
std::mutex sm86Mutex;
bool deferSm86=false, triedSm86=false;
using json = nlohmann::json;
json sm86={{"mode","Off"},{"loaderReady",false},{"gateAllowed",false},{"error",""}};

// Optional SR proxy, explicitly loaded before any upscaler initializes NGX.
// Its private deployment contains no FG runtime/pack and never occupies the
// application's version.dll/dxgi.dll slots (ReShade and LS keep their loaders).
std::string StartSm86() {
    auto& config=eam::ConfigManager::Instance();
    if (!config.IsAddonEnabled("DLSS4DLAA",false)) return {};
    const std::string mode=config.Get("DLSS4DLAA","companionSm86Mode","Off");
    if (mode.empty() || mode=="Off") return {};
    sm86["mode"]=mode;
    auto fail=[](const std::string& error) {
        sm86["error"]=error;
        // A selected optimized path must not silently run the stock upscaler.
        eam::ConfigManager::Instance().SetAddonEnabled("DLSS4DLAA",false);
        LOG_ERROR("Companion","SM86 SR: %s",error.c_str());
        return error;
    };
    if (mode!="L-INT8" && mode!="M-INT8") return fail("Unsupported SM86 SR mode");
    wchar_t exe[32768]{};
    if (!GetModuleFileNameW(nullptr,exe,32768)) return fail("Cannot locate the SM86 SR deployment");
    const auto folder=std::filesystem::path(exe).parent_path()/L"companion-runtimes"/L"SM86SR";
    const auto ini=folder/L"dlssg_sm86.ini";
    wchar_t chosen[32]{};
    GetPrivateProfileStringW(L"SuperResolution",L"Mode",L"",chosen,32,ini.c_str());
    if (std::wstring(chosen)!=std::wstring(mode.begin(),mode.end()) ||
        GetPrivateProfileIntW(L"General",L"Enabled",-1,ini.c_str())!=0 ||
        GetPrivateProfileIntW(L"Compatibility",L"SpoofArchToGame",-1,ini.c_str())!=0)
        return fail("SM86 SR configuration is missing or mismatched; reapply this profile");
    for (const auto* relative : {L"version.dll",L"dlssg_sm86/backend/sm86_backend.dll",
                                 L"dlssg_sm86/sr/nvngx_dlss.dll",L"dlssg_sm86/sr/sr_kernels.dll"})
        if (!std::filesystem::is_regular_file(folder/relative)) return fail("SM86 SR files are missing; reinstall the backend");
    // Another copy would make ours a silent standby with a different INI.
    HANDLE modules=CreateToolhelp32Snapshot(TH32CS_SNAPMODULE,GetCurrentProcessId());
    if (modules==INVALID_HANDLE_VALUE) return fail("Cannot check for an existing SM86 proxy");
    MODULEENTRY32W entry{}; entry.dwSize=sizeof(entry); bool conflict=false;
    if (Module32FirstW(modules,&entry)) do {
        if (GetProcAddress(entry.hModule,"DlssgProxy_Name")) { conflict=true;break; }
    } while (Module32NextW(modules,&entry));
    CloseHandle(modules);
    if (conflict) return fail("Another SM86 proxy is loaded; remove that copy before using Companion's SR backend");
    const auto log=folder/L"dlssg_sm86"/L"logs"/L"dlssg_sm86.log";
    std::error_code ec;
    const auto size=std::filesystem::file_size(log,ec);
    const auto start=ec ? 0 : size;
    HMODULE proxy=LoadLibraryExW((folder/L"version.dll").c_str(),nullptr,LOAD_WITH_ALTERED_SEARCH_PATH);
    if (!proxy) return fail("SM86 SR proxy could not load (Windows error "+std::to_string(GetLastError())+")");
    HMODULE pinned=nullptr;
    GetModuleHandleExW(GET_MODULE_HANDLE_EX_FLAG_FROM_ADDRESS|GET_MODULE_HANDLE_EX_FLAG_PIN,
                      reinterpret_cast<LPCWSTR>(GetProcAddress(proxy,"DlssgProxy_Name")),&pinned);
    sm86["loaderReady"]=true;
    // The upstream proxy falls back to stock on some rejected devices. Trigger
    // its SR gate before loading the upscaler, and require a fresh verdict for
    // THIS PID. Loading a snippet does not create/evaluate a GPU feature.
    const HMODULE runtime=LoadLibraryExW((folder/L"dlssg_sm86"/L"sr"/L"nvngx_dlss.dll").c_str(),nullptr,LOAD_WITH_ALTERED_SEARCH_PATH);
    const auto deadline=GetTickCount64()+1500;
    while (GetTickCount64()<deadline) {
        std::ifstream stream(log,std::ios::binary);
        if (stream) {
            stream.seekg(static_cast<std::streamoff>(start));
            std::string text(262144,'\0');stream.read(text.data(),text.size());text.resize(static_cast<size_t>(stream.gcount()));
            size_t begin=0;
            while (begin<text.size()) {
                const size_t end=text.find('\n',begin);
                if (end==std::string::npos) break;
                const size_t brace=text.find('{',begin);
                if (brace<end) {
                    const auto event=json::parse(text.substr(brace,end-brace),nullptr,false);
                    if (event.is_object() && event.value("event",std::string())=="sr_gate" &&
                        event.value("pid",DWORD(0))==GetCurrentProcessId() && event.value("mode",std::string())==mode) {
                        if (!event.value("allowed",false))
                            return fail("SM86 SR unavailable: "+event.value("reason",std::string("device rejected"))+" ("+event.value("how",std::string())+")");
                        if (!runtime) return fail("SM86 SR runtime installation failed; see the backend log");
                        sm86["gateAllowed"]=true;
                        LOG_INFO("Companion","SM86 SR %s gate accepted and runtime loaded; frame inference remains to be validated",mode.c_str());
                        return {};
                    }
                }
                begin=end+1;
            }
        }
        Sleep(20);
    }
    return fail("SM86 SR did not confirm its device gate; see the backend log and reapply the profile");
}

double Seconds(FILETIME file) {
    ULARGE_INTEGER value{}; value.LowPart=file.dwLowDateTime; value.HighPart=file.dwHighDateTime;
    return double(value.QuadPart)/10000000.0-11644473600.0;
}
json Snapshot(eam::AddonManager* manager, const std::string& startupError) {
    FILETIME created{}, exited{}, kernel{}, user{}, now{};
    GetProcessTimes(GetCurrentProcess(), &created, &exited, &kernel, &user);
    GetSystemTimeAsFileTime(&now);
    json sr;{std::lock_guard<std::mutex> lock(sm86Mutex);sr=sm86;}
    const auto vendor=scalingVendor.load();
    json result={{"schema",1},{"pid",GetCurrentProcessId()},{"createdAt",Seconds(created)},
        {"sampledAt",Seconds(now)},{"headless",headless.load()},{"managed",true},{"hostVersion",LSC_HOST_VERSION},
        {"startupError",startupError},{"addons",json::array()},{"metrics",json::object()},
        {"sm86Sr",sr},{"components",ComponentStatus()},{"neuralBackend",vendor==0x1002?"AMD":vendor==0x10de?"NVIDIA":vendor?"unsupported":"waiting"}};
    auto& config=eam::ConfigManager::Instance();
    const auto cache=cursor::CacheStats();
    result["cursor"]={{"sharedHandleGuard",cursor::Ready()},
                      {"selfReplacementsPrevented",cursor::Prevented()},
                      {"guardError",cursor::Error()},
                      {"cacheRecovery",cursor::CacheRecoveryReady()},
                      {"recoveryEnabled",cursor::CacheRecoveryEnabled()},
                      {"controlProtocol",1},
                      {"cacheRecoveryError",cursor::CacheRecoveryError()},
                      {"cacheInvalidations",cursor::CacheInvalidations()},
                      {"cacheMissingImageRetries",cursor::CacheMissingImageRetries()},
                      {"cacheFocusEvents",cursor::CacheFocusEvents()},
                      {"cacheQueries",cache.queries},{"cacheImageQueries",cache.imageQueries},
                      {"cacheHiddenSkips",cache.hiddenSkips},{"cacheUnfocusedSkips",cache.unfocusedSkips},
                      {"cacheSettlingRetries",cache.settlingRetries}};
    result["reshade"]={{"interactive",!eam::features::reshade::Status().empty()},
        {"controlAvailable",eam::features::reshade::CompanionControlAvailable()},
        {"controlProtocol",2},
        {"controlError",eam::features::reshade::CompanionControlError()},
        {"controlPending",eam::features::reshade::CompanionControlPending()},
        {"controlRequested",eam::features::reshade::CompanionOverlayRequested()},
        {"hotkeyVk",std::atoi(config.Get("ReShadePassthrough","hotkey_vk","35").c_str())},
        {"ctrl",config.Get("ReShadePassthrough","hotkey_ctrl","0")=="1"},
        {"alt",config.Get("ReShadePassthrough","hotkey_alt","0")=="1"},
        {"shift",config.Get("ReShadePassthrough","hotkey_shift","0")=="1"}};
    {
        std::lock_guard<std::mutex> lock(manager->GetMutex());
        for (const auto& addon : manager->GetAddons()) {
            const auto status=eam::Metrics::Instance().GetStatus(addon.id);
            result["addons"].push_back({{"id",addon.id},{"name",addon.GetDisplayName()},
                {"enabled",addon.enabled},{"loaded",addon.IsLoaded()},{"faulted",addon.faulted},
                {"error",addon.errorMessage},{"status",status.text},{"level",status.level}});
        }
    }
    // Snapshot only recent samples; no telemetry collection is added to the render path.
    for (const auto& series : eam::Metrics::Instance().Snapshot(2.0))
        if (!series.samples.empty()) result["metrics"][series.addon][series.key]=series.last();
    const auto d=RealFrameHook::GetDiagnostics();
    const char* support=EamSupportText(RealFrameHook::Support());
    result["capture"]={{"support",support ? support : "Ready"},{"runtimeVersion",d.runtimeVersion},
        {"runtimeVerified",d.runtime!=EamLsRuntime::Unknown},{"adapter",d.adapter},{"hookError",d.hookError},
        {"error",d.captureError},{"width",d.width},{"height",d.height},{"captures",d.captures},
        {"lastCaptureTick",d.lastCapture},{"configured",d.configured},{"dispatches",d.dispatches},
        {"lastDispatchTick",d.lastDispatch},{"settingsAppliedTick",d.settingsAt},
        {"traceVersion",1},{"observationVersion",2},{"observationEnabled",RealFrameHook::CaptureObservationEnabled()},
        {"progress",d.trace.counts},{"shaderSamples",d.trace.shaders},
        {"driver",d.driver},{"format",d.format},
        {"adapterLuid",d.adapterLuid},{"adapterSource",d.captureAdapterObserved?"capture_frame":"device_creation"},
        {"captureApi",d.capture},{"frameGeneration",d.fg},{"scaler",d.scaler},{"hdr",d.hdr}};
    const auto pacing=PresentationPacingSnapshot(cursor::CacheFocusEvents());
    result["presentationPacing"]={{"version",2},{"controlProtocol",1},{"scope","LS successful Present calls; not displayed frames"},
        {"intervals",pacing.intervals},{"medianMs",pacing.medianMs},{"p95Ms",pacing.p95Ms},
        {"maximumMs",pacing.maximumMs},{"relativeStalls",pacing.relativeStalls},
        {"observedPresents",pacing.observedPresents},{"successfulPresents",pacing.successfulPresents},
        {"eligiblePresents",pacing.eligiblePresents},
        {"presentP95Ms",pacing.presentP95Ms},{"measurementOnly",false},
        {"enabled",pacing.enabled},{"identityVerified",pacing.identityVerified},{"focused",pacing.focused},{"bindingError",pacing.bindingError},
        {"sequence",pacing.sequence},{"generation",pacing.generation},{"context",pacing.context},{"monitor",pacing.monitor},{"refreshHz",pacing.refreshHz},
        {"monitorWidth",pacing.monitorWidth},{"monitorHeight",pacing.monitorHeight},
        {"startedMs",pacing.startedMs},{"endedMs",pacing.endedMs},{"ageMs",pacing.ageMs},
        {"dropped",pacing.dropped},{"totalDropped",pacing.totalDropped},{"overflow",pacing.overflow},{"sourcePid",pacing.sourcePid},
        {"sourceWindow",pacing.sourceWindow},{"outputWindow",pacing.outputWindow},
        {"swapchain",pacing.chain},{"device",pacing.device},{"presentationLuid",pacing.presentationLuid}};
    const auto hdr=HdrProbeSnapshot();
    result["hdrProbe"]={{"enabled",hdr.enabled},{"ready",hdr.ready},{"scans",hdr.scans},
        {"sampledTick",hdr.sampledTick},{"presentTick",hdr.presentTick},{"pixels",hdr.pixels},
        {"highlights",hdr.highlights},{"gamut",hdr.gamut},{"peakNits",hdr.peakNits},
        {"sampleDeviceName",hdr.sampleDeviceName},{"sampleWhiteNits",hdr.sampleWhiteNits},
        {"colorSpace",hdr.colorSpace},{"format",hdr.format},{"deviceName",hdr.deviceName},{"error",hdr.error}};
    return result;
}

DWORD WINAPI Run(void* parameter) {
    StartHdrProbe();
    auto* manager=static_cast<eam::AddonManager*>(parameter);
    std::string startupError;
    try {
        cursor::SetCacheRecoveryEnabled(eam::ConfigManager::Instance().GlobalGetOr<bool>("companion","cursor_cache_recovery",true));
        if (cursor::Install(GetModuleHandleW(L"Lossless_original.dll")))
            LOG_INFO("Cursor", "LS shared system cursor guard installed");
        else LOG_WARN("Cursor", "LS shared system cursor guard unavailable (Windows error %lu)",cursor::Error());
        if (cursor::CacheRecoveryReady())
            LOG_INFO("Cursor", "LS custom cursor cache recovery installed; Multi-display mode preserved");
        else LOG_WARN("Cursor", "LS custom cursor cache recovery unavailable (Windows error %lu)",cursor::CacheRecoveryError());
        if (LSCInitializeComponents()!=ERROR_SUCCESS) throw std::runtime_error("Explicit component initialization failed");
        {
            std::lock_guard<std::mutex> lock(sm86Mutex);
            auto& config=eam::ConfigManager::Instance();
            deferSm86=config.IsAddonEnabled("LSC-AMDNR",false);
            automaticNr.store(deferSm86);
            if(deferSm86&&config.IsAddonEnabled("DLSS4DLAA",false))sm86["mode"]=config.Get("DLSS4DLAA","companionSm86Mode","Off");
            else if(deferSm86)sm86["mode"]="Off";
            else {startupError=StartSm86();triedSm86=true;}
        }
        if (!startupError.empty()) {
            // ScanAddons ran before this worker and cached the enable flag.
            // Nothing is loaded yet: update that guarded record as well as the
            // config so LoadAddons cannot start a stock fallback.
            std::lock_guard<std::mutex> lock(manager->GetMutex());
            for (auto& addon : manager->GetAddons()) if (addon.id=="DLSS4DLAA") {
                addon.enabled=false;addon.errorMessage=startupError;
            }
        }
        D3D11Hook::InstallDispatchHooks();
        if (initializeFeatures) initializeFeatures();
        if (headless.load()) {
            // Retain the headless harness and older managed configurations.
            ImGui::CreateContext();
            manager->LoadAddons();
            manager->InitializeAddons(ImGui::GetCurrentContext());
        } else {
            // The GUI owns addon loading and the shared ImGui context. Its
            // hidden loop blocks in WaitMessage until Companion opens it.
            startPanel(manager);
        }
        LOG_INFO("Companion", "Managed host ready (%s)", LSC_HOST_VERSION);
    } catch (const std::exception& error) {
        startupError=error.what();
        LOG_ERROR("Companion", "Managed startup: %s", error.what());
    }
    const std::wstring name=L"\\\\.\\pipe\\LSCompanionAddonStatus-"+std::to_wstring(GetCurrentProcessId());
    // A fresh snapshot is sent only to a reader. Overlapped writes have a bounded
    // wait, so a stalled dashboard cannot stop subsequent readers or the renderer.
    for (;;) {
        HANDLE pipe=CreateNamedPipeW(name.c_str(),PIPE_ACCESS_DUPLEX|FILE_FLAG_OVERLAPPED|FILE_FLAG_FIRST_PIPE_INSTANCE,
            PIPE_TYPE_MESSAGE|PIPE_READMODE_MESSAGE|PIPE_WAIT|PIPE_REJECT_REMOTE_CLIENTS,1,262144,1,0,nullptr);
        if (pipe==INVALID_HANDLE_VALUE) { LOG_ERROR("Companion","Status pipe unavailable (%lu)",GetLastError()); return 1; }
        OVERLAPPED connection{};connection.hEvent=CreateEventW(nullptr,TRUE,FALSE,nullptr);
        if (!connection.hEvent) { CloseHandle(pipe);return 1; }
        const BOOL connected=ConnectNamedPipe(pipe,&connection);
        const DWORD error=connected ? ERROR_SUCCESS : GetLastError();
        bool ready=connected || error==ERROR_PIPE_CONNECTED;
        if (error==ERROR_IO_PENDING) {
            DWORD transferred=0;
            ready=WaitForSingleObject(connection.hEvent,INFINITE)==WAIT_OBJECT_0 &&
                GetOverlappedResult(pipe,&connection,&transferred,FALSE);
        }
        if (ready) {
            try {
                const auto payload=Snapshot(manager,startupError).dump();
                if (payload.size()<=262144) {
                    ResetEvent(connection.hEvent);
                    OVERLAPPED write{};write.hEvent=connection.hEvent;DWORD transferred=0;
                    if (!WriteFile(pipe,payload.data(),DWORD(payload.size()),&transferred,&write) && GetLastError()==ERROR_IO_PENDING) {
                        if (WaitForSingleObject(write.hEvent,500)!=WAIT_OBJECT_0) CancelIoEx(pipe,&write);
                        GetOverlappedResult(pipe,&write,&transferred,TRUE);
                    }
                    // DisconnectNamedPipe discards unread buffered data. Let the
                    // client acknowledge delivery. C/c set cursor recovery;
                    // E/D request passthrough on/off;
                    // the native watcher owns the transition, without replaying a key.
                    // Protocol 2 uses a 16-byte E request with target PID/HWND.
                    ResetEvent(connection.hEvent);
                    OVERLAPPED receipt{};receipt.hEvent=connection.hEvent;unsigned char ack[32]{};
                    bool received=ReadFile(pipe,ack,sizeof(ack),&transferred,&receipt)!=FALSE;
                    if (!received && GetLastError()==ERROR_IO_PENDING) {
                        if (WaitForSingleObject(receipt.hEvent,500)!=WAIT_OBJECT_0) CancelIoEx(pipe,&receipt);
                        received=GetOverlappedResult(pipe,&receipt,&transferred,TRUE)!=FALSE;
                    }
                    if (received && transferred==1 && (ack[0]=='E' || ack[0]=='D'))
                        eam::features::reshade::RequestCompanionPassthrough(ack[0]=='E');
                    else if (received && transferred==16 && ack[0]=='E' && !ack[1] && !ack[2] && !ack[3]) {
                        DWORD targetPid=0;unsigned long long targetHwnd=0;
                        memcpy(&targetPid,ack+4,4);memcpy(&targetHwnd,ack+8,8);
                        eam::features::reshade::RequestCompanionPassthrough(true,targetPid,targetHwnd);
                    }
                    else if(received && transferred==32 && ack[0]=='B' && !ack[1] && !ack[2] && !ack[3]) {
                        DWORD pid=0;uint64_t source=0,output=0,context=0;
                        memcpy(&pid,ack+4,4);memcpy(&source,ack+8,8);memcpy(&output,ack+16,8);memcpy(&context,ack+24,8);
                        BindPresentation(pid,source,output,context);
                    }
                    else if(received && transferred==1 && (ack[0]=='P'||ack[0]=='p'))EnablePresentationMonitoring(ack[0]=='P');
                    else if (received && transferred==1 && (ack[0]=='C' || ack[0]=='c')) {
                        const bool enabled=ack[0]=='C';
                        cursor::SetCacheRecoveryEnabled(enabled);
                        auto& config=eam::ConfigManager::Instance();
                        config.GlobalSet("companion","cursor_cache_recovery",enabled);
                        config.Save();
                        LOG_INFO("Cursor","Custom game cursor recovery %s",enabled?"enabled":"disabled");
                    }
                }
            } catch (const std::exception& error) { LOG_WARN("Companion","Status snapshot: %s",error.what()); }
        }
        DisconnectNamedPipe(pipe);CloseHandle(connection.hEvent);CloseHandle(pipe);
    }
}
}
bool IsHeadless() { return headless.load(); }
bool IsManagedHost() { return managed.load(); }
void ObserveRealFrameAdapter(unsigned vendor) {
    scalingVendor.store(vendor);
    nvidiaSrModule.store(GetModuleHandleW(L"DLSS4DLAA.dll"));
    nvidiaNrModule.store(GetModuleHandleW(L"DLSSNR02.dll"));
}
void PrepareSm86ForAdapter(unsigned vendor) {
    scalingVendor.store(vendor);
    unsigned empty=0;nrDriverVendor.compare_exchange_strong(empty,vendor);
    std::lock_guard<std::mutex> lock(sm86Mutex);
    if(!deferSm86||triedSm86)return;
    triedSm86=true;
    if(vendor!=0x10de) {
        if(sm86.value("mode",std::string("Off"))!="Off") {
            blockSm86.store(true);sm86["error"]="SM86 SR requires an NVIDIA scaling adapter";
        }
        return;
    }
    if(!StartSm86().empty())blockSm86.store(true);
}
bool AllowDispatchModule(void* module) {
    const bool amd=automaticNr.load()&&(scalingVendor.load()!=0x10de||nrDriverVendor.load()==0x1002);
    if(module&&module==nvidiaSrModule.load()&&(amd||blockSm86.load()))return false;
    if(module&&module==nvidiaNrModule.load()&&amd)return false;
    return true;
}
bool StartManagedHost(eam::AddonManager* manager, void (*panel)(eam::AddonManager*), std::function<void()> beforeAddons) {
    auto& config=eam::ConfigManager::Instance();
    const bool withoutPanel=config.GlobalGetOr<bool>("companion","headless",false);
    if (!withoutPanel && !config.GlobalGetOr<bool>("companion","managed",false)) return false;
    if (!withoutPanel && !panel) return false;
    // Lifetime is the LS process. Explicit unload is intentionally disabled; host
    // upgrades and settings changes go through Companion's stopped reload path.
    HMODULE module=nullptr;
    if (!GetModuleHandleExW(GET_MODULE_HANDLE_EX_FLAG_FROM_ADDRESS|GET_MODULE_HANDLE_EX_FLAG_PIN,
        reinterpret_cast<LPCWSTR>(&StartManagedHost),&module)) return false;
    headless.store(withoutPanel);
    managed.store(true);
    startPanel=panel;
    initializeFeatures=std::move(beforeAddons);
    HANDLE worker=CreateThread(nullptr,0,Run,manager,0,nullptr);
    if (!worker) { managed.store(false);LOG_ERROR("Companion","Could not start managed worker");return false; }
    CloseHandle(worker);return true;
}
}
