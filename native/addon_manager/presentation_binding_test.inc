// Actual binding/observer regression on a private desktop. No user windows,
// foreground changes, input synthesis, or GPU work are needed for these checks.
#include "hdr_probe.h"
static void TestPresentationBinding() {
    const auto name=L"LSCBindingTest-"+std::to_wstring(GetCurrentProcessId());
    struct Desktop {
        HDESK handle;
        ~Desktop(){if(handle)CloseDesktop(handle);}
    } desktop{CreateDesktopW(name.c_str(),nullptr,nullptr,0,GENERIC_ALL,nullptr)};
    Expect(desktop.handle!=nullptr,"Private binding-test desktop creates");
    std::async(std::launch::async,[&] {
        Expect(SetThreadDesktop(desktop.handle)!=FALSE,"Binding test uses a private desktop");
        struct Window {
            HWND handle;
            ~Window(){if(handle)DestroyWindow(handle);}
        } source{CreateWindowExW(0,L"STATIC",L"source",WS_OVERLAPPEDWINDOW,0,0,640,480,nullptr,nullptr,nullptr,nullptr)},
          output{CreateWindowExW(WS_EX_TOOLWINDOW|WS_EX_NOACTIVATE,L"STATIC",L"",WS_POPUP|WS_VISIBLE,0,0,640,480,nullptr,nullptr,nullptr,nullptr)};
        Expect(source.handle&&output.handle,"Binding test windows create");
        const auto pid=GetCurrentProcessId();
        const auto src=reinterpret_cast<uint64_t>(source.handle),out=reinterpret_cast<uint64_t>(output.handle);
        auto bind=[&](DWORD requestedPid,uint64_t window,uint64_t context=71) {
            lsc::BindPresentation(requestedPid,src,window,context);
            return lsc::PresentationPacingSnapshot();
        };
        auto accepted=[&] {
            auto state=bind(pid,out);
            Expect(state.sourcePid==pid&&state.sourceWindow==src&&state.outputWindow==out&&state.context==71,
                   "Native host retains the exact source/output binding");
            Expect(state.bindingError.empty()&&RealFrameHook::CaptureObservationEnabled(),
                   "Valid binding enables independent capture observation");
            return state.generation;
        };
        auto rejected=[&](lsc::PacingSnapshot state) {
            Expect(!state.sourcePid&&!state.sourceWindow&&!state.outputWindow&&!state.context,
                   "Rejected binding cannot retain a previous source");
            Expect(!state.bindingError.empty()&&!RealFrameHook::CaptureObservationEnabled(),
                   "Rejected binding explains why capture observation is disabled");
        };
        Expect(!lsc::PresentationPacingSnapshot().enabled,"Idle host does not time frames");
        auto generation=accepted(); // Empty title and TOOLWINDOW are valid.
        Expect(accepted()==generation,"Renewing a binding does not reset pacing history");
        SetWindowTextW(output.handle,L"Localized or changed LS render title");
        Expect(accepted()==generation,"A changed title does not invalidate the render HWND");
        lsc::EnablePresentationMonitoring(false);
        bind(pid,out);
        Expect(!RealFrameHook::CaptureObservationEnabled(),"Monitoring-off cannot renew the observer");
        lsc::EnablePresentationMonitoring(true);accepted();
        rejected(bind(pid+1,out));accepted();
        rejected(bind(pid,out,0));accepted();
        // A real foreign HWND must never be accepted, regardless of its title.
        rejected(bind(pid,reinterpret_cast<uint64_t>(GetDesktopWindow())));accepted();
        ShowWindow(output.handle,SW_HIDE);rejected(bind(pid,out));
        ShowWindow(output.handle,SW_SHOWNOACTIVATE);accepted();
        SetWindowPos(output.handle,nullptr,0,0,32,32,SWP_NOACTIVATE|SWP_NOZORDER);
        rejected(bind(pid,out));
        SetWindowPos(output.handle,nullptr,0,0,640,480,SWP_NOACTIVATE|SWP_NOZORDER);accepted();
        SetWindowTextW(output.handle,L"LosslessScaling");
        SetWindowLongPtrW(output.handle,GWL_STYLE,WS_POPUP|WS_VISIBLE|WS_CAPTION);
        rejected(bind(pid,out)); // An exact title cannot make a control surface valid.
        SetWindowLongPtrW(output.handle,GWL_STYLE,WS_POPUP|WS_VISIBLE);accepted();
        for(const auto* klass:{L"HwndWrapper[BindingTest]",L"ImGuiBindingTest",L"LSAddonManagerClass"}) {
            WNDCLASSW wc{};wc.lpfnWndProc=DefWindowProcW;wc.lpszClassName=klass;wc.hInstance=GetModuleHandleW(nullptr);
            Expect(RegisterClassW(&wc)!=0,"Control fixture class registers");
            {
                Window panel{CreateWindowExW(WS_EX_TOPMOST|WS_EX_NOACTIVATE,klass,L"LosslessScaling",
                    WS_POPUP|WS_VISIBLE,0,0,640,480,nullptr,nullptr,wc.hInstance,nullptr)};
                Expect(panel.handle!=nullptr,"Control fixture window creates");
                rejected(bind(pid,reinterpret_cast<uint64_t>(panel.handle)));
            }
            UnregisterClassW(klass,wc.hInstance);accepted();
        }
        DestroyWindow(output.handle);output.handle=nullptr;
        rejected(bind(pid,out));
        lsc::EnablePresentationMonitoring(false);
    }).get();
    std::cout<<"Presentation binding passed (blank/changed titles, exact HWNDs, observer control, stale/control/foreign windows).\n";
}
