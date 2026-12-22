// SPDX-License-Identifier: MIT
#include <windows.h>
// This loader fixture exposes the Build 11 lifecycle without starting LS.
using StatusCallback = void (__stdcall*)(int, HWND, int, int, int, int, BYTE, float, int);
extern "C" __declspec(dllexport) bool __fastcall Init(StatusCallback) { return true; }
extern "C" __declspec(dllexport) void __fastcall ApplySettings() {}
extern "C" __declspec(dllexport) bool __fastcall Activate(HWND) { return false; }
extern "C" __declspec(dllexport) void __fastcall UnInit() {}
BOOL APIENTRY DllMain(HMODULE, DWORD, LPVOID) { return TRUE; }
