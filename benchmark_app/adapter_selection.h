#pragma once
#include <dxgi1_2.h>
#include <cwchar>

namespace benchmark {
inline bool same_luid(const LUID& left, const LUID& right) {
    return left.HighPart == right.HighPart && left.LowPart == right.LowPart;
}

// Identity, never enumeration order, breaks same-name adapter ties. Repeated
// entries for the same LUID describe one adapter and are safe to deduplicate.
struct AdapterChoice {
    int index = -1;
    unsigned matches = 0;
    bool ambiguous = false;
    LUID luid{};

    void consider(UINT candidate, const DXGI_ADAPTER_DESC1& desc,
                  const wchar_t* name, const LUID* display_luid = nullptr) {
        if ((desc.Flags & DXGI_ADAPTER_FLAG_SOFTWARE) || _wcsicmp(desc.Description, name)
                || (display_luid && !same_luid(desc.AdapterLuid, *display_luid))) return;
        ++matches;
        if (index < 0) {
            index = static_cast<int>(candidate);
            luid = desc.AdapterLuid;
        } else if (!same_luid(luid, desc.AdapterLuid)) {
            ambiguous = true;
        }
    }

    bool valid() const { return index >= 0 && !ambiguous; }
};
}
