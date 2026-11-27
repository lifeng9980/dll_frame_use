#pragma once

#ifndef WIN32_LEAN_AND_MEAN
#define WIN32_LEAN_AND_MEAN
#endif
#ifndef NOMINMAX
#define NOMINMAX
#endif
#include <Windows.h>
#include <cstdint>

namespace ir_dp100 {

// Thread-safe epoch-gated latch for DP100 asynchronous ReceBasicInfoEvent callbacks.
// Compiled cleanly in both /clr and pure native C++20 translation units.
class Dp100SampleGate {
public:
    Dp100SampleGate() noexcept
    {
        InitializeCriticalSection(&cs_);
        InitializeConditionVariable(&cv_);
    }

    ~Dp100SampleGate() noexcept
    {
        DeleteCriticalSection(&cs_);
    }

    Dp100SampleGate(const Dp100SampleGate &) = delete;
    Dp100SampleGate &operator=(const Dp100SampleGate &) = delete;

    uint64_t beginWait() noexcept
    {
        EnterCriticalSection(&cs_);
        ++epoch_;
        waiting_ = true;
        hasSample_ = false;
        const uint64_t current = epoch_;
        LeaveCriticalSection(&cs_);
        return current;
    }

    bool deliver(uint16_t mv, uint16_t ma) noexcept
    {
        EnterCriticalSection(&cs_);
        if (!waiting_) {
            LeaveCriticalSection(&cs_);
            return false;
        }
        mv_ = mv;
        ma_ = ma;
        hasSample_ = true;
        waiting_ = false;
        WakeConditionVariable(&cv_);
        LeaveCriticalSection(&cs_);
        return true;
    }

    bool wait(uint32_t timeoutMs, uint16_t &mv, uint16_t &ma) noexcept
    {
        const ULONGLONG deadline = GetTickCount64() + static_cast<ULONGLONG>(timeoutMs);
        EnterCriticalSection(&cs_);
        while (!hasSample_) {
            const ULONGLONG now = GetTickCount64();
            if (now >= deadline) {
                waiting_ = false;
                ++epoch_;
                LeaveCriticalSection(&cs_);
                return false;
            }
            const DWORD remaining = static_cast<DWORD>(deadline - now);
            const BOOL ok = SleepConditionVariableCS(&cv_, &cs_, remaining);
            if (!ok && GetLastError() == ERROR_TIMEOUT && !hasSample_) {
                waiting_ = false;
                ++epoch_;
                LeaveCriticalSection(&cs_);
                return false;
            }
        }
        mv = mv_;
        ma = ma_;
        hasSample_ = false;
        waiting_ = false;
        LeaveCriticalSection(&cs_);
        return true;
    }

    void cancelWait() noexcept
    {
        EnterCriticalSection(&cs_);
        waiting_ = false;
        hasSample_ = false;
        ++epoch_;
        LeaveCriticalSection(&cs_);
    }

    uint64_t epoch() noexcept
    {
        EnterCriticalSection(&cs_);
        const uint64_t current = epoch_;
        LeaveCriticalSection(&cs_);
        return current;
    }

private:
    CRITICAL_SECTION cs_{};
    CONDITION_VARIABLE cv_{};
    uint64_t epoch_{0};
    bool waiting_{false};
    bool hasSample_{false};
    uint16_t mv_{0};
    uint16_t ma_{0};
};

} // namespace ir_dp100
