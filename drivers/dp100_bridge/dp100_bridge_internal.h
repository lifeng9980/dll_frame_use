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

// Every CLR helper writes diagnostics straight into the caller's raw buffers: no
// ``std::string`` crosses the managed/native boundary, so an allocation failure inside an
// error path can never terminate a noexcept extern "C" callback.
int32_t dp100ClrOpen(const Dp100Config &cfg, void **outSession,
                     char *outIdentity, int32_t outIdentityBytes,
                     char *outErr, int32_t outErrBytes) noexcept;

int32_t dp100ClrRead(void *session, IRPowerReading &outReading,
                     char *outErr, int32_t outErrBytes) noexcept;

int32_t dp100ClrSetOutput(void *session, bool enabled,
                          IRPowerReading &outReadback,
                          char *outErr, int32_t outErrBytes) noexcept;

int32_t dp100ClrClose(void *session, char *outErr, int32_t outErrBytes) noexcept;

} // namespace ir_dp100
