#define WIN32_LEAN_AND_MEAN
#define NOMINMAX
#include <windows.h>
#include <shellapi.h>
#include <d3d11.h>
#include <d3dcompiler.h>
#include <dxgi1_2.h>
#include <cstdio>

#include <algorithm>
#include <chrono>
#include <cstring>
#include <filesystem>
#include <fstream>
#include <string>
#include <vector>
#include "adapter_selection.h"

#pragma comment(lib, "d3d11.lib")
#pragma comment(lib, "dxgi.lib")
#pragma comment(lib, "d3dcompiler.lib")

namespace {
struct Options {
    int width = 1280;
    int height = 720;
    int shader_load = 64;
    int duration_seconds = 0;
    bool vsync = false;
#ifdef LSC_BENCHMARK_TEST_WARP
    bool fail_present_for_test = false;
#endif
    std::wstring event_log;
    std::wstring adapter_name, adapter_report;
    std::wstring startup_report;
    std::wstring adapter_display;
};

Options g_options;
struct PresentationStats {
    unsigned long long calls=0, submitted=0, occluded=0, failed=0, other=0;
    HRESULT last=S_OK;
    void record(HRESULT result) {
        ++calls;last=result;
        if(result==S_OK)++submitted;
        else if(result==DXGI_STATUS_OCCLUDED)++occluded;
        else if(FAILED(result))++failed;
        else ++other;
    }
    void write(const char* stage) const {
        LARGE_INTEGER qpc{},frequency{};
        QueryPerformanceCounter(&qpc);QueryPerformanceFrequency(&frequency);
        fprintf(stdout,"{\"kind\":\"workload_presentation\",\"version\":1,\"pid\":%lu,\"stage\":\"%s\","
                "\"calls\":%llu,\"submitted\":%llu,\"occluded\":%llu,\"failed\":%llu,\"other\":%llu,"
                "\"lastHresult\":\"0x%08X\",\"qpcMs\":%.3f}\n",GetCurrentProcessId(),stage,calls,submitted,occluded,failed,other,unsigned(last),
                1000.*double(qpc.QuadPart)/double(frequency.QuadPart));
        fflush(stdout);
    }
};
bool g_running = true;
std::vector<DXGI_ADAPTER_DESC1> g_adapter_candidates;
benchmark::AdapterChoice g_adapter_choice;
LUID g_display_luid{};
bool g_has_display_luid = false;
unsigned g_flash_index = 0;
ULONGLONG g_flash_until = 0;

template <typename T> void release(T*& value) {
    if (value) value->Release();
    value = nullptr;
}

std::wstring argument_value(int argc, wchar_t** argv, int& index) {
    if (index + 1 >= argc) return L"";
    return argv[++index];
}

Options parse_options() {
    Options result;
    int argc = 0;
    wchar_t** argv = CommandLineToArgvW(GetCommandLineW(), &argc);
    if (!argv) return result;
    for (int i = 1; i < argc; ++i) {
        const std::wstring arg = argv[i];
        if (arg == L"--width") result.width = _wtoi(argument_value(argc, argv, i).c_str());
        else if (arg == L"--height") result.height = _wtoi(argument_value(argc, argv, i).c_str());
        else if (arg == L"--shader-load") result.shader_load = _wtoi(argument_value(argc, argv, i).c_str());
        else if (arg == L"--duration") result.duration_seconds = _wtoi(argument_value(argc, argv, i).c_str());
        else if (arg == L"--event-log") result.event_log = argument_value(argc, argv, i);
        else if (arg == L"--adapter-name") result.adapter_name = argument_value(argc, argv, i);
        else if (arg == L"--adapter-report") result.adapter_report = argument_value(argc, argv, i);
        else if (arg == L"--adapter-display") result.adapter_display = argument_value(argc, argv, i);
        else if (arg == L"--startup-report") result.startup_report = argument_value(argc, argv, i);
        else if (arg == L"--vsync") result.vsync = true;
#ifdef LSC_BENCHMARK_TEST_WARP
        else if (arg == L"--fail-present-for-test") result.fail_present_for_test = true;
#endif
    }
    LocalFree(argv);
    result.width = std::clamp(result.width, 320, 7680);
    result.height = std::clamp(result.height, 240, 4320);
    result.shader_load = std::clamp(result.shader_load, 16, 4096);
    result.duration_seconds = std::max(0, result.duration_seconds);
    return result;
}

void record_input_event() {
    if (g_options.event_log.empty()) return;
    LARGE_INTEGER counter{}, frequency{};
    QueryPerformanceCounter(&counter);
    QueryPerformanceFrequency(&frequency);
    std::ofstream stream(std::filesystem::path(g_options.event_log), std::ios::app);
    stream << g_flash_index << ',' << counter.QuadPart << ',' << frequency.QuadPart << '\n';
}

LRESULT CALLBACK window_proc(HWND hwnd, UINT message, WPARAM wparam, LPARAM lparam) {
    static const UINT set_shader_load = RegisterWindowMessageW(L"LSCompanion.Benchmark.SetShaderLoad.v1");
    if (set_shader_load && message == set_shader_load && wparam >= 16 && wparam <= 4096) {
        g_options.shader_load = static_cast<int>(wparam);
        return g_options.shader_load;
    }
    switch (message) {
    case WM_KEYDOWN:
        if (wparam == VK_F15 && !(lparam & (1u << 30))) {
            ++g_flash_index;
            g_flash_until = GetTickCount64() + 120;
            record_input_event();
            return 0;
        }
        if (wparam == VK_ESCAPE) {
            DestroyWindow(hwnd);
            return 0;
        }
        break;
    case WM_CLOSE:
        DestroyWindow(hwnd);
        return 0;
    case WM_DESTROY:
        g_running = false;
        PostQuitMessage(0);
        return 0;
    case WM_SYSCOMMAND:
        if ((wparam & 0xfff0) == SC_SCREENSAVE || (wparam & 0xfff0) == SC_MONITORPOWER) return 0;
        break;
    }
    return DefWindowProcW(hwnd, message, wparam, lparam);
}

const char* shader_source = R"HLSL(
cbuffer BenchmarkConstants : register(b0) {
    float elapsed;
    int shaderLoad;
    float flashActive;
    float flashPhase;
};
struct VSOut { float4 position : SV_Position; float2 uv : TEXCOORD0; };
VSOut vs_main(uint id : SV_VertexID) {
    VSOut o;
    o.uv = float2((id << 1) & 2, id & 2);
    o.position = float4(o.uv * float2(2, -2) + float2(-1, 1), 0, 1);
    return o;
}
float4 ps_main(VSOut input) : SV_Target {
    if (flashActive > 0.5) {
        return flashPhase > 0.5 ? float4(1, 0, 1, 1) : float4(0, 1, 1, 1);
    }
    float2 p = input.uv * 2.0 - 1.0;
    p.x *= 1.7777778;
    float3 z = float3(p * 0.72, 0.35 + 0.08 * sin(elapsed));
    float accumulator = 0.0;
    [loop] for (int i = 0; i < shaderLoad; ++i) {
        float fi = (float)i;
        z = abs(z) / max(dot(z, z), 0.075) - float3(0.72, 0.63, 0.54);
        z.xy = float2(z.x * 0.997 - z.y * 0.077, z.x * 0.077 + z.y * 0.997);
        accumulator += exp(-7.0 * abs(length(z) - (0.82 + 0.07 * sin(fi * 0.11 + elapsed))));
    }
    float glow = accumulator / max(1.0, (float)shaderLoad);
    float rings = 0.5 + 0.5 * cos(12.0 * length(p) - elapsed * 2.0);
    float3 color = float3(glow * 2.2, glow * glow * 3.0, glow * 1.4 + rings * 0.12);
    color *= 0.72 + 0.28 * cos(float3(0.0, 2.1, 4.2) + elapsed * 0.3);
    return float4(saturate(pow(abs(color), 0.75)), 1.0);
}
)HLSL";

struct Constants {
    float elapsed;
    int shader_load;
    float flash_active;
    float flash_phase;
};

std::string json_string(const wchar_t* text) {
    const int size = WideCharToMultiByte(CP_UTF8, 0, text, -1, nullptr, 0, nullptr, nullptr);
    std::vector<char> bytes(size > 0 ? size : 1, 0);
    if (size > 0) WideCharToMultiByte(CP_UTF8, 0, text, -1, bytes.data(), size, nullptr, nullptr);
    std::string escaped = "\"";
    for (unsigned char c : std::string(bytes.data())) {
        if (c == '"' || c == '\\') escaped += '\\';
        if (c < 32) { char code[8]{}; snprintf(code, sizeof code, "\\u%04x", c); escaped += code; }
        else escaped += char(c);
    }
    return escaped + '"';
}

std::string luid_string(const LUID& luid) {
    char text[32]{};
    snprintf(text, sizeof text, "%08X:%08X", unsigned(luid.HighPart), unsigned(luid.LowPart));
    return text;
}

LONG display_adapter_luid(const std::wstring& display, LUID& result) {
    // Active display paths identify the real display-owning adapter, rather
    // than choosing one of several same-name DXGI ghosts by numeric index.
    for (unsigned attempt = 0; attempt < 3; ++attempt) {
        UINT32 path_count = 0, mode_count = 0;
        LONG error = GetDisplayConfigBufferSizes(QDC_ONLY_ACTIVE_PATHS, &path_count, &mode_count);
        if (error != ERROR_SUCCESS) return error;
        std::vector<DISPLAYCONFIG_PATH_INFO> paths(path_count);
        std::vector<DISPLAYCONFIG_MODE_INFO> modes(mode_count);
        error = QueryDisplayConfig(QDC_ONLY_ACTIVE_PATHS, &path_count, paths.data(),
                                   &mode_count, modes.data(), nullptr);
        if (error == ERROR_INSUFFICIENT_BUFFER) continue;
        if (error != ERROR_SUCCESS) return error;
        bool found = false;
        for (UINT32 index = 0; index < path_count; ++index) {
            DISPLAYCONFIG_SOURCE_DEVICE_NAME source{};
            source.header.type = DISPLAYCONFIG_DEVICE_INFO_GET_SOURCE_NAME;
            source.header.size = sizeof(source);
            source.header.adapterId = paths[index].sourceInfo.adapterId;
            source.header.id = paths[index].sourceInfo.id;
            error = DisplayConfigGetDeviceInfo(&source.header);
            if (error != ERROR_SUCCESS) return error;
            if (_wcsicmp(source.viewGdiDeviceName, display.c_str())) continue;
            if (found && !benchmark::same_luid(result, source.header.adapterId)) return ERROR_DUP_NAME;
            result = source.header.adapterId;
            found = true;
        }
        return found ? ERROR_SUCCESS : ERROR_NOT_FOUND;
    }
    return ERROR_RETRY;
}

bool write_adapter_report(ID3D11Device* device) {
    if(g_options.adapter_report.empty())return true;
    IDXGIDevice* dxgi=nullptr;IDXGIAdapter* adapter=nullptr;DXGI_ADAPTER_DESC desc{};
    HRESULT hr=device->QueryInterface(__uuidof(IDXGIDevice),reinterpret_cast<void**>(&dxgi));
    if(SUCCEEDED(hr))hr=dxgi->GetAdapter(&adapter);
    if(SUCCEEDED(hr))hr=adapter->GetDesc(&desc);
    release(adapter);release(dxgi);if(FAILED(hr))return false;
    std::ofstream stream(std::filesystem::path(g_options.adapter_report),std::ios::trunc);
    stream<<"{\"version\":1,\"adapter\":"<<json_string(desc.Description)
          <<",\"adapterLuid\":\""<<luid_string(desc.AdapterLuid)<<"\"}\n";
    return bool(stream);
}

// Startup-only evidence survives failures before ShowWindow and shader compile.
// No file writes or diagnostics are added to the measured render loop.
void startup_status(const char* stage, int code = -1, HRESULT error = S_OK, HWND window = nullptr) {
    if (g_options.startup_report.empty()) return;
    char hex[16]{};
    snprintf(hex, sizeof hex, "0x%08X", unsigned(error));
    std::ofstream stream(std::filesystem::path(g_options.startup_report), std::ios::trunc);
    stream << "{\"version\":1,\"stage\":\"" << stage << "\",\"status\":\""
           << (code < 0 ? "starting" : code == 0 ? "ready" : "failed")
           << "\",\"pid\":" << GetCurrentProcessId() << ",\"exitCode\":";
    if (code < 0) stream << "null"; else stream << code;
    stream << ",\"hresult\":\"" << hex << "\",\"hwnd\":" << reinterpret_cast<UINT_PTR>(window)
           << ",\"visible\":" << (window && IsWindowVisible(window) ? "true" : "false")
           << ",\"requestedAdapter\":" << json_string(g_options.adapter_name.c_str())
           << ",\"requestedDisplay\":" << json_string(g_options.adapter_display.c_str())
           << ",\"matchingAdapterEntries\":" << g_adapter_choice.matches
           << ",\"ambiguousAdapter\":" << (g_adapter_choice.ambiguous ? "true" : "false")
           << ",\"displayLuid\":";
    if (g_has_display_luid) stream << '"' << luid_string(g_display_luid) << '"'; else stream << "null";
    stream << ",\"adapterCandidates\":[";
    for (size_t index = 0; index < g_adapter_candidates.size(); ++index) {
        const auto& desc = g_adapter_candidates[index];
        if (index) stream << ',';
        stream << "{\"description\":" << json_string(desc.Description)
               << ",\"adapterLuid\":\"" << luid_string(desc.AdapterLuid)
               << "\",\"software\":" << (desc.Flags & DXGI_ADAPTER_FLAG_SOFTWARE ? "true" : "false") << '}';
    }
    stream << "]}\n";
}

int startup_failure(const char* stage, int code, HRESULT error = E_FAIL, HWND window = nullptr) {
    startup_status(stage, code, error, window);
    fprintf(stderr, "LSBenchmark startup failed at %s (exit %d, HRESULT 0x%08X)\n", stage, code, unsigned(error));
    return code;
}
}

int WINAPI wWinMain(HINSTANCE instance, HINSTANCE, PWSTR, int show_command) {
    g_options = parse_options();
    startup_status("register_window");
    WNDCLASSW wc{};
    wc.lpfnWndProc = window_proc;
    wc.hInstance = instance;
    wc.hCursor = LoadCursorW(nullptr, IDC_ARROW);
    wc.lpszClassName = L"LSHelperBenchmarkWindow";
    if (!RegisterClassW(&wc)) return startup_failure("register_window", 2, HRESULT_FROM_WIN32(GetLastError()));

    RECT rect{0, 0, g_options.width, g_options.height};
    const DWORD style = WS_OVERLAPPED | WS_CAPTION | WS_SYSMENU | WS_MINIMIZEBOX;
    AdjustWindowRect(&rect, style, FALSE);
    HWND hwnd = CreateWindowExW(
        0, wc.lpszClassName, L"LS Helper GPU Benchmark - F15 latency marker",
        style, CW_USEDEFAULT, CW_USEDEFAULT, rect.right - rect.left, rect.bottom - rect.top,
        nullptr, nullptr, instance, nullptr);
    if (!hwnd) return startup_failure("create_window", 3, HRESULT_FROM_WIN32(GetLastError()));
    startup_status("select_adapter", -1, S_OK, hwnd);

    DXGI_SWAP_CHAIN_DESC swap_desc{};
    swap_desc.BufferDesc.Width = static_cast<UINT>(g_options.width);
    swap_desc.BufferDesc.Height = static_cast<UINT>(g_options.height);
    swap_desc.BufferDesc.Format = DXGI_FORMAT_R8G8B8A8_UNORM;
    swap_desc.SampleDesc.Count = 1;
    swap_desc.BufferUsage = DXGI_USAGE_RENDER_TARGET_OUTPUT;
    swap_desc.BufferCount = 2;
    swap_desc.OutputWindow = hwnd;
    swap_desc.Windowed = TRUE;
    swap_desc.SwapEffect = DXGI_SWAP_EFFECT_FLIP_DISCARD;

    ID3D11Device* device = nullptr;
    ID3D11DeviceContext* context = nullptr;
    IDXGISwapChain* swap_chain = nullptr;
    D3D_FEATURE_LEVEL feature_level{};
    const D3D_FEATURE_LEVEL requested[] = {D3D_FEATURE_LEVEL_11_1, D3D_FEATURE_LEVEL_11_0};
    IDXGIAdapter1* selected_adapter=nullptr;
    if(!g_options.adapter_name.empty() || !g_options.adapter_display.empty()) {
        if (g_options.adapter_name.empty()) return startup_failure("select_adapter", 11, E_INVALIDARG, hwnd);
        if (!g_options.adapter_display.empty()) {
            const LONG display_error = display_adapter_luid(g_options.adapter_display, g_display_luid);
            if (display_error != ERROR_SUCCESS)
                return startup_failure("resolve_adapter_display", 15, HRESULT_FROM_WIN32(display_error), hwnd);
            g_has_display_luid = true;
        }
        IDXGIFactory1* factory=nullptr;
        const HRESULT factory_hr = CreateDXGIFactory1(__uuidof(IDXGIFactory1),reinterpret_cast<void**>(&factory));
        if(FAILED(factory_hr))return startup_failure("create_dxgi_factory", 10, factory_hr, hwnd);
        for(UINT index=0;;++index) {
            IDXGIAdapter1* candidate=nullptr;
            const HRESULT enum_hr = factory->EnumAdapters1(index,&candidate);
            if (enum_hr == DXGI_ERROR_NOT_FOUND) break;
            if (FAILED(enum_hr)) {
                release(candidate); release(selected_adapter); release(factory);
                return startup_failure("enumerate_adapters", 16, enum_hr, hwnd);
            }
            DXGI_ADAPTER_DESC1 desc{};
            const HRESULT desc_hr = candidate->GetDesc1(&desc);
            if (FAILED(desc_hr)) {
                release(candidate); release(selected_adapter); release(factory);
                return startup_failure("describe_adapter", 16, desc_hr, hwnd);
            }
            g_adapter_candidates.push_back(desc);
            g_adapter_choice.consider(index, desc, g_options.adapter_name.c_str(),
                                      g_has_display_luid ? &g_display_luid : nullptr);
            if (g_adapter_choice.index == static_cast<int>(index)) {
                selected_adapter=candidate;candidate=nullptr;
            }
            release(candidate);
        }
        release(factory);
        // An explicit request must never silently choose another adapter.
        if(!g_adapter_choice.valid()){release(selected_adapter);return startup_failure("select_adapter", 11, DXGI_ERROR_NOT_FOUND, hwnd);}
    }
    startup_status("create_device_and_swapchain", -1, S_OK, hwnd);
    HRESULT hr = D3D11CreateDeviceAndSwapChain(
        selected_adapter,
#ifdef LSC_BENCHMARK_TEST_WARP
        // The input integration fixture uses the real benchmark window on
        // machines without a hardware GPU. Production benchmarks stay native.
        selected_adapter?D3D_DRIVER_TYPE_UNKNOWN:D3D_DRIVER_TYPE_WARP,
#else
        selected_adapter?D3D_DRIVER_TYPE_UNKNOWN:D3D_DRIVER_TYPE_HARDWARE,
#endif
        nullptr, 0, requested, 2,
        D3D11_SDK_VERSION, &swap_desc, &swap_chain, &device, &feature_level, &context);
    release(selected_adapter);
    if (FAILED(hr)) return startup_failure("create_device_and_swapchain", 4, hr, hwnd);
    if(!write_adapter_report(device))return startup_failure("write_adapter_report", 12, E_FAIL, hwnd);

    ID3D11Texture2D* back_buffer = nullptr;
    ID3D11RenderTargetView* render_target = nullptr;
    hr = swap_chain->GetBuffer(0, __uuidof(ID3D11Texture2D), reinterpret_cast<void**>(&back_buffer));
    if (FAILED(hr)) return startup_failure("get_back_buffer", 13, hr, hwnd);
    hr = device->CreateRenderTargetView(back_buffer, nullptr, &render_target);
    release(back_buffer);
    if (FAILED(hr)) return startup_failure("create_render_target", 13, hr, hwnd);

    ID3DBlob* vs_blob = nullptr;
    ID3DBlob* ps_blob = nullptr;
    ID3DBlob* errors = nullptr;
    startup_status("compile_vertex_shader", -1, S_OK, hwnd);
    hr = D3DCompile(shader_source, strlen(shader_source), nullptr, nullptr, nullptr,
                    "vs_main", "vs_5_0", D3DCOMPILE_OPTIMIZATION_LEVEL3, 0, &vs_blob, &errors);
    if (FAILED(hr) && errors) fwrite(errors->GetBufferPointer(), 1, errors->GetBufferSize(), stderr);
    release(errors);
    if (FAILED(hr)) return startup_failure("compile_vertex_shader", 5, hr, hwnd);
    startup_status("compile_pixel_shader", -1, S_OK, hwnd);
    hr = D3DCompile(shader_source, strlen(shader_source), nullptr, nullptr, nullptr,
                    "ps_main", "ps_5_0", D3DCOMPILE_OPTIMIZATION_LEVEL3, 0, &ps_blob, &errors);
    if (FAILED(hr) && errors) fwrite(errors->GetBufferPointer(), 1, errors->GetBufferSize(), stderr);
    release(errors);
    if (FAILED(hr)) return startup_failure("compile_pixel_shader", 6, hr, hwnd);

    ID3D11VertexShader* vertex_shader = nullptr;
    ID3D11PixelShader* pixel_shader = nullptr;
    ID3D11Buffer* constant_buffer = nullptr;
    hr = device->CreateVertexShader(vs_blob->GetBufferPointer(), vs_blob->GetBufferSize(), nullptr, &vertex_shader);
    if (FAILED(hr)) return startup_failure("create_vertex_shader", 13, hr, hwnd);
    hr = device->CreatePixelShader(ps_blob->GetBufferPointer(), ps_blob->GetBufferSize(), nullptr, &pixel_shader);
    if (FAILED(hr)) return startup_failure("create_pixel_shader", 13, hr, hwnd);
    D3D11_BUFFER_DESC cb_desc{};
    cb_desc.ByteWidth = sizeof(Constants);
    cb_desc.Usage = D3D11_USAGE_DYNAMIC;
    cb_desc.BindFlags = D3D11_BIND_CONSTANT_BUFFER;
    cb_desc.CPUAccessFlags = D3D11_CPU_ACCESS_WRITE;
    hr = device->CreateBuffer(&cb_desc, nullptr, &constant_buffer);
    if (FAILED(hr)) return startup_failure("create_constant_buffer", 13, hr, hwnd);
    release(vs_blob);
    release(ps_blob);

    ShowWindow(hwnd, show_command);
    // STARTUPINFO can override the first ShowWindow call with SW_HIDE. This
    // interactive workload must be discoverable even from a hidden GUI parent.
    if (!IsWindowVisible(hwnd)) ShowWindow(hwnd, SW_SHOWNORMAL);
    if (!IsWindowVisible(hwnd)) return startup_failure("show_window", 14, E_FAIL, hwnd);
    startup_status("ready", 0, S_OK, hwnd);
    SetForegroundWindow(hwnd);
    const auto started = std::chrono::steady_clock::now();
    MSG message{};
    PresentationStats presentation;
    bool reported_abnormal_present=false;
    int exit_code=0;
    while (g_running) {
        while (PeekMessageW(&message, nullptr, 0, 0, PM_REMOVE)) {
            TranslateMessage(&message);
            DispatchMessageW(&message);
        }
        if (!g_running) break;
        const float elapsed = std::chrono::duration<float>(std::chrono::steady_clock::now() - started).count();
        if (g_options.duration_seconds && elapsed >= g_options.duration_seconds) break;
        D3D11_MAPPED_SUBRESOURCE mapped{};
        if (SUCCEEDED(context->Map(constant_buffer, 0, D3D11_MAP_WRITE_DISCARD, 0, &mapped))) {
            auto* constants = static_cast<Constants*>(mapped.pData);
            constants->elapsed = elapsed;
            constants->shader_load = g_options.shader_load;
            constants->flash_active = GetTickCount64() < g_flash_until ? 1.0f : 0.0f;
            constants->flash_phase = (g_flash_index & 1u) ? 1.0f : 0.0f;
            context->Unmap(constant_buffer, 0);
        }
        D3D11_VIEWPORT viewport{0, 0, static_cast<float>(g_options.width), static_cast<float>(g_options.height), 0, 1};
        context->RSSetViewports(1, &viewport);
        context->OMSetRenderTargets(1, &render_target, nullptr);
        context->IASetPrimitiveTopology(D3D11_PRIMITIVE_TOPOLOGY_TRIANGLELIST);
        context->VSSetShader(vertex_shader, nullptr, 0);
        context->PSSetShader(pixel_shader, nullptr, 0);
        context->PSSetConstantBuffers(0, 1, &constant_buffer);
        context->Draw(3, 0);
        const HRESULT present_result=
#ifdef LSC_BENCHMARK_TEST_WARP
            g_options.fail_present_for_test ? E_FAIL :
#endif
            swap_chain->Present(g_options.vsync ? 1 : 0, 0);
        presentation.record(present_result);
        // No periodic logging or file writes on the steady rendering path.
        if(presentation.calls==1)presentation.write("first_present");
        if(present_result!=S_OK && !reported_abnormal_present) {
            reported_abnormal_present=true;
            if(presentation.calls!=1)presentation.write("first_non_success");
        }
        if(FAILED(present_result)) {
            fprintf(stderr,"Device removal reason: 0x%08X\n",unsigned(device->GetDeviceRemovedReason()));
            exit_code=startup_failure("present",17,present_result,hwnd);
            break;
        }
    }
    presentation.write("finished");

    release(constant_buffer);
    release(pixel_shader);
    release(vertex_shader);
    release(render_target);
    release(swap_chain);
    release(context);
    release(device);
    DestroyWindow(hwnd);
    return exit_code;
}
