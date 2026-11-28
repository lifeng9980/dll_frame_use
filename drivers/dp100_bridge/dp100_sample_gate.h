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
//
// Three hazards are handled here:
//  1. ``ReceBasicInfoEvent(UInt16, UInt16)`` carries **no request correlation ID**, so a reply that
//     arrives after its request already timed out is indistinguishable from a fresh one.  ``wait()``
//     therefore increments ``pendingLateReplies_`` on every timeout, and ``resync()`` may only clear
//     that debt when it actually *receives and discards* the missing reply inside its drain window.
//     An empty drain proves nothing: the caller must fail closed (close/reopen the HID session).
//  2. ``poisoned_`` marks a stream that can no longer be proven synchronized; ``needsResync()``
//     keeps reporting it so no caller accidentally resumes measuring on a desynchronized stream.
//  3. An orphan callback (no waiter armed) is dropped instead of being cached.
// Compiled cleanly in both /clr (C++17) and pure native (C++20) translation units: only Win32
// synchronisation primitives are used, no C++20-only library features.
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
        draining_ = false;
        hasSample_ = false;
        drainHit_ = false;
        const uint64_t current = epoch_;
        LeaveCriticalSection(&cs_);
        return current;
    }

    bool deliver(uint16_t mv, uint16_t ma) noexcept
    {
        EnterCriticalSection(&cs_);
        if (draining_) {
            // Unknown-origin reply captured by the drain window: discard it, never cache it.
            drainHit_ = true;
            draining_ = false;
            waiting_ = false;
            WakeAllConditionVariable(&cv_);
            LeaveCriticalSection(&cs_);
            return false;
        }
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
                // Every timeout creates one outstanding reply that must be drained later.
                waiting_ = false;
                ++pendingLateReplies_;
                ++epoch_;
                LeaveCriticalSection(&cs_);
                return false;
            }
            const DWORD remaining = static_cast<DWORD>(deadline - now);
            const BOOL ok = SleepConditionVariableCS(&cv_, &cs_, remaining);
            if (!ok && GetLastError() == ERROR_TIMEOUT && !hasSample_) {
                waiting_ = false;
                ++pendingLateReplies_;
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

    // Drain/discard cycle for *every* outstanding late reply (one per timed-out request).
    //
    // Returns true only when the whole debt was settled: each pending reply showed up inside its
    // own ``drainMs`` window and was discarded, leaving ``pendingLateReplies_ == 0``.  If any reply
    // fails to appear, the drain is unconfirmed — the counter is left untouched, the gate stays
    // latched and ``false`` is returned so the caller can fail closed.  A poisoned gate never
    // reports success.
    bool resync(uint32_t drainMs) noexcept
    {
        EnterCriticalSection(&cs_);
        if (poisoned_) {
            LeaveCriticalSection(&cs_);
            return false;
        }
        waiting_ = false;
        hasSample_ = false;
        drainHit_ = false;
        draining_ = false;
        while (pendingLateReplies_ > 0) {
            const ULONGLONG deadline = GetTickCount64() + static_cast<ULONGLONG>(drainMs);
            draining_ = true;
            drainHit_ = false;
            while (!drainHit_) {
                const ULONGLONG now = GetTickCount64();
                if (now >= deadline) break;
                const DWORD remaining = static_cast<DWORD>(deadline - now);
                const BOOL ok = SleepConditionVariableCS(&cv_, &cs_, remaining);
                if (!ok && GetLastError() == ERROR_TIMEOUT && !drainHit_) break;
            }
            draining_ = false;
            if (!drainHit_) {
                // Unconfirmed drain: keep the outstanding count and stay latched.
                waiting_ = false;
                hasSample_ = false;
                ++epoch_;
                LeaveCriticalSection(&cs_);
                return false;
            }
            drainHit_ = false;
            if (pendingLateReplies_ > 0) --pendingLateReplies_;
        }
        waiting_ = false;
        hasSample_ = false;
        ++epoch_;
        LeaveCriticalSection(&cs_);
        return true;
    }

    // Marks the stream as unusable until the session is closed and reopened.
    void poison() noexcept
    {
        EnterCriticalSection(&cs_);
        poisoned_ = true;
        waiting_ = false;
        draining_ = false;
        hasSample_ = false;
        drainHit_ = false;
        WakeAllConditionVariable(&cv_);
        LeaveCriticalSection(&cs_);
    }

    bool poisoned() noexcept
    {
        EnterCriticalSection(&cs_);
        const bool value = poisoned_;
        LeaveCriticalSection(&cs_);
        return value;
    }

    bool needsResync() noexcept
    {
        EnterCriticalSection(&cs_);
        const bool pending = pendingLateReplies_ > 0 || poisoned_;
        LeaveCriticalSection(&cs_);
        return pending;
    }

    uint32_t pendingLateReplies() noexcept
    {
        EnterCriticalSection(&cs_);
        const uint32_t pending = pendingLateReplies_;
        LeaveCriticalSection(&cs_);
        return pending;
    }

    // Closes the gate without touching the reply debt: ``pendingLateReplies_`` and ``poisoned_``
    // are preserved so a reply that is still on the wire can never be mistaken for a fresh sample.
    // Production teardown uses ``poison()`` (see ``GateSlot::detach``); this helper stays for callers
    // that only need to disarm a waiter.
    void cancelWait() noexcept
    {
        EnterCriticalSection(&cs_);
        waiting_ = false;
        draining_ = false;
        hasSample_ = false;
        drainHit_ = false;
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
    bool draining_{false};
    bool drainHit_{false};
    bool hasSample_{false};
    bool poisoned_{false};
    uint32_t pendingLateReplies_{0};
    uint16_t mv_{0};
    uint16_t ma_{0};
};

} // namespace ir_dp100
