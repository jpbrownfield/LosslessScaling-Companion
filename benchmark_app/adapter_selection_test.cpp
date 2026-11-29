#define WIN32_LEAN_AND_MEAN
#define NOMINMAX
#include <windows.h>
#include "adapter_selection.h"
#include <cstdio>
#include <stdexcept>

static void check(bool condition, const char* message) {
    if (!condition) throw std::runtime_error(message);
}

static DXGI_ADAPTER_DESC1 adapter(const wchar_t* name, DWORD luid, bool software = false) {
    DXGI_ADAPTER_DESC1 desc{};
    wcscpy_s(desc.Description, name);
    desc.AdapterLuid = {luid, 0};
    desc.Flags = software ? DXGI_ADAPTER_FLAG_SOFTWARE : 0;
    return desc;
}

int main() {
    try {
        constexpr auto name = L"NVIDIA GeForce RTX 3090 Ti";
        LUID display_luid{3, 0};
        benchmark::AdapterChoice ambiguous, resolved;
        for (UINT index = 0; index < 5; ++index) {
            const auto desc = adapter(name, index + 1);
            ambiguous.consider(index, desc, name);
            resolved.consider(index, desc, name, &display_luid);
        }
        check(!ambiguous.valid() && ambiguous.matches == 5, "Five same-name LUIDs require disambiguation");
        check(resolved.valid() && resolved.index == 2 && resolved.matches == 1,
              "The display LUID selects the real 3090 among five ghost entries");
        benchmark::AdapterChoice reordered;
        for (UINT index = 0; index < 5; ++index)
            reordered.consider(index, adapter(name, (index + 2) % 5 + 1), name, &display_luid);
        check(reordered.valid() && reordered.index == 0 && benchmark::same_luid(reordered.luid, display_luid),
              "Enumeration reordering does not change the chosen adapter identity");
        benchmark::AdapterChoice duplicates;
        duplicates.consider(0, adapter(name, 3), name);
        duplicates.consider(1, adapter(name, 3), name);
        check(duplicates.valid() && duplicates.index == 0 && duplicates.matches == 2,
              "Duplicate entries with one LUID are safely deduplicated");
        benchmark::AdapterChoice wrong;
        wrong.consider(0, adapter(L"NVIDIA GeForce RTX 5050", 3), name, &display_luid);
        wrong.consider(1, adapter(name, 4), name, &display_luid);
        wrong.consider(2, adapter(name, 3, true), name, &display_luid);
        check(!wrong.valid(), "Wrong models, stale LUIDs and software adapters never qualify");
        benchmark::AdapterChoice unique;
        unique.consider(7, adapter(name, 3), L"nvidia geforce rtx 3090 ti");
        check(unique.valid() && unique.index == 7, "A unique case-insensitive name remains supported");
        puts("Benchmark adapter identity tests passed: five ghosts, reordered entries, duplicate LUIDs and wrong-GPU rejection.");
        return 0;
    } catch (const std::exception& error) {
        fprintf(stderr, "%s\n", error.what());
        return 1;
    }
}
