#pragma once

#include "IR_device.h"
#include <cstdint>
#include <string>

namespace ir_dp100 {

struct Dp100Config {
    std::string dllPath;
    std::string serial;
    int32_t timeoutMs{1500};
};

int32_t dp100ClrOpen(const Dp100Config &cfg, void **outSession,
                     std::string &outIdentity, std::string &outErr) noexcept;

int32_t dp100ClrRead(void *session, IRPowerReading &outReading,
                     std::string &outErr) noexcept;

int32_t dp100ClrSetOutput(void *session, bool enabled,
                          IRPowerReading &outReadback, std::string &outErr) noexcept;

int32_t dp100ClrClose(void *session, std::string &outErr) noexcept;

} // namespace ir_dp100
