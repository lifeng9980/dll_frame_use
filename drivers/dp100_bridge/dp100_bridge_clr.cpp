#include "dp100_bridge_internal.h"
#include "dp100_sample_gate.h"

#include <msclr/gcroot.h>
#include <vcclr.h>
#include <Windows.h>
#include <algorithm>
#include <cstdint>
#include <cstring>
#include <initializer_list>
#include <new>
#include <string>
#include <string_view>

using namespace System;
using namespace System::IO;
using namespace System::Reflection;

namespace {

String ^utf8ToManaged(const std::string &text)
{
    if (text.empty()) return String::Empty;
    const int needed = MultiByteToWideChar(CP_UTF8, MB_ERR_INVALID_CHARS, text.data(),
                                           static_cast<int>(text.size()), nullptr, 0);
    if (needed <= 0) {
        return gcnew String(text.c_str());
    }
    std::wstring wide(static_cast<size_t>(needed), L'\0');
    MultiByteToWideChar(CP_UTF8, MB_ERR_INVALID_CHARS, text.data(),
                        static_cast<int>(text.size()), &wide[0], needed);
    return gcnew String(wide.c_str(), 0, needed);
}

std::string managedToUtf8(String ^text)
{
    if (text == nullptr || text->Length == 0) return {};
    pin_ptr<const wchar_t> pinned = PtrToStringChars(text);
    const int needed = WideCharToMultiByte(CP_UTF8, 0, pinned, text->Length,
                                           nullptr, 0, nullptr, nullptr);
    if (needed <= 0) return {};
    std::string out(static_cast<size_t>(needed), '\0');
    WideCharToMultiByte(CP_UTF8, 0, pinned, text->Length,
                        &out[0], needed, nullptr, nullptr);
    return out;
}

std::string cleanManagedField(String ^text)
{
    if (text == nullptr || text->Length == 0) return {};
    const int nulIdx = text->IndexOf(L'\0');
    String ^sliced = (nulIdx >= 0) ? text->Substring(0, nulIdx) : text;
    std::string utf8 = managedToUtf8(sliced->Trim());
    while (!utf8.empty() && (static_cast<unsigned char>(utf8.back()) <= 0x20 ||
                             static_cast<unsigned char>(utf8.back()) == 0xEF)) {
        utf8.pop_back();
    }
    return utf8;
}

std::string formatManagedException(Exception ^ex)
{
    if (ex == nullptr) return "Unknown .NET exception";
    if (dynamic_cast<TargetInvocationException ^>(ex) != nullptr && ex->InnerException != nullptr) {
        ex = ex->InnerException;
    }
    return managedToUtf8(ex->Message);
}

// Allocation-free diagnostics: every error/catch path of this translation unit writes straight
// into the caller's raw buffer instead of building a ``std::string`` (an allocation failure
// inside a catch block would terminate the noexcept extern "C" callback).
void writeClrBuffer(char *buf, int32_t bufBytes, std::string_view text) noexcept
{
    if (!buf || bufBytes <= 0) return;
    const size_t maxCopy = static_cast<size_t>(bufBytes - 1);
    const size_t n = std::min(maxCopy, text.size());
    if (n > 0) std::memcpy(buf, text.data(), n);
    buf[n] = '\0';
}

void writeClrBufferList(char *buf, int32_t bufBytes,
                        std::initializer_list<std::string_view> parts) noexcept
{
    if (!buf || bufBytes <= 0) return;
    const size_t maxCopy = static_cast<size_t>(bufBytes - 1);
    size_t written = 0;
    for (const std::string_view part : parts) {
        const size_t n = std::min(maxCopy - written, part.size());
        if (n > 0) std::memcpy(buf + written, part.data(), n);
        written += n;
    }
    buf[written] = '\0';
}

// Pure-native, ref-counted owner of the sample gate.
//
// Why not let the session own the gate directly: the vendor assembly keeps the delegate (and
// therefore the managed Dp100Receiver) alive after the native session is deleted, so an
// asynchronous ReceBasicInfoEvent callback can still arrive afterwards.  Two owners (session +
// receiver) share one GateSlot through InterlockedIncrement/Decrement; ``detach()`` flips the
// slot under an exclusive SRW lock, which (a) blocks until any in-flight ``deliver`` returns and
// (b) makes every later callback a no-op.  The GateSlot is only freed once the last owner drops
// its reference, so no callback can ever touch freed memory.
struct GateSlot {
    GateSlot() = default;
    GateSlot(const GateSlot &) = delete;
    GateSlot &operator=(const GateSlot &) = delete;

    void retain() noexcept { InterlockedIncrement(&refs); }

    void release() noexcept
    {
        if (InterlockedDecrement(&refs) == 0) delete this;
    }

    void deliver(uint16_t mv, uint16_t ma) noexcept
    {
        AcquireSRWLockShared(&lock);
        if (!detached) {
            gate.deliver(mv, ma);
        }
        ReleaseSRWLockShared(&lock);
    }

    // Pure native, allocation-free and non-throwing: never lets a teardown failure leave the
    // vendor delegate pointing at freed memory.
    void detach() noexcept
    {
        AcquireSRWLockExclusive(&lock);
        detached = true;
        gate.cancelWait();
        ReleaseSRWLockExclusive(&lock);
    }

    SRWLOCK lock = SRWLOCK_INIT;
    bool detached{false};
    ir_dp100::Dp100SampleGate gate;
    volatile LONG refs{1};
};

// C4461 ("finalizer without destructor") is intentional: releasing the slot from a public
// Dispose()/~Dp100Receiver() could free the gate while a vendor callback is executing.  The
// finalizer is the only owner that drops the reference, and OnBasicInfo keeps the object alive
// with GC::KeepAlive while it touches the slot.
#pragma warning(push)
#pragma warning(disable : 4461)
public ref class Dp100Receiver {
public:
    explicit Dp100Receiver(GateSlot *slot) : slot_(nullptr)
    {
        if (slot) {
            slot->retain();
            slot_ = slot;
        }
    }

    // No ~Dp100Receiver()/Dispose(): the slot must only be released by the finalizer, otherwise
    // a Dispose() while a callback is executing could free the gate under it.
    !Dp100Receiver()
    {
        GateSlot *slot = slot_;
        slot_ = nullptr;
        if (slot) slot->release();
    }

    void OnBasicInfo(UInt16 millivolts, UInt16 milliamps)
    {
        GateSlot *slot = slot_;
        if (slot) slot->deliver(millivolts, milliamps);
        // Keeps ``this`` (and therefore the retained GateSlot) alive until deliver() returned.
        GC::KeepAlive(this);
    }

private:
    GateSlot *slot_;
};
#pragma warning(pop)

struct Dp100ClrSession {
    Dp100ClrSession() { gateSlot = new GateSlot(); }
    Dp100ClrSession(const Dp100ClrSession &) = delete;
    Dp100ClrSession &operator=(const Dp100ClrSession &) = delete;
    ~Dp100ClrSession() noexcept
    {
        if (gateSlot) {
            gateSlot->detach();
            gateSlot->release();
            gateSlot = nullptr;
        }
    }

    GateSlot *gateSlot{nullptr};
    int32_t timeoutMs{1500};
    msclr::gcroot<Type ^> apiType;
    msclr::gcroot<Object ^> api;
    msclr::gcroot<Dp100Receiver ^> receiver;
    msclr::gcroot<PropertyInfo ^> connStateProp;
    msclr::gcroot<FieldInfo ^> receBasicInfoField;
    msclr::gcroot<MethodInfo ^> devOpenOrCloseMethod;
    msclr::gcroot<MethodInfo ^> getDevInfoMethod;
    msclr::gcroot<MethodInfo ^> getCurrentBasicMethod;
    msclr::gcroot<MethodInfo ^> getBasicInfoMethod;
    msclr::gcroot<MethodInfo ^> openOutMethod;
    msclr::gcroot<MethodInfo ^> closeOutMethod;
};

bool getConnState(Dp100ClrSession *session)
{
    PropertyInfo ^prop = session->connStateProp;
    Object ^api = session->api;
    if (prop == nullptr || api == nullptr) return false;
    Object ^val = prop->GetValue(api, nullptr);
    return safe_cast<Boolean>(val);
}

// Best-effort cleanup on the error path: noexcept with no allocation, and it swallows both
// managed and native exceptions so a failing teardown can never mask the original error.
void cleanupManagedSession(Dp100ClrSession *session) noexcept
{
    if (!session) return;

    // 1) Detach the gate first (pure native, zero alloc, cannot throw).  Once this returns the
    //    vendor delegate can no longer touch the gate, even if every step below fails.
    if (session->gateSlot) session->gateSlot->detach();

    // 2) Unhook the vendor delegate, isolated so a managed OOM here cannot skip step 3.
    try {
        FieldInfo ^evtField = session->receBasicInfoField;
        Object ^api = session->api;
        if (evtField != nullptr && api != nullptr) {
            evtField->SetValue(api, nullptr);
        }
    } catch (Exception ^) {
        // Best-effort cleanup on error path.
    } catch (...) {
        // Best-effort cleanup on error path.
    }

    // 3) Best-effort HID close, isolated from the delegate unhook above.
    try {
        Object ^api = session->api;
        MethodInfo ^toggle = session->devOpenOrCloseMethod;
        if (api != nullptr && toggle != nullptr && getConnState(session)) {
            toggle->Invoke(api, nullptr);
        }
    } catch (Exception ^) {
        // Best-effort cleanup on error path.
    } catch (...) {
        // Best-effort cleanup on error path.
    }
}

struct BasicState {
    Byte group{0};
    bool enabled{false};
    UInt16 setMv{0};
    UInt16 setMa{0};
};

bool readCurrentBasic(Dp100ClrSession *session, BasicState &out,
                      char *outErr, int32_t outErrBytes)
{
    MethodInfo ^method = session->getCurrentBasicMethod;
    Object ^api = session->api;
    Byte zB = 0;
    UInt16 zW = 0;
    array<Object ^> ^args = gcnew array<Object ^>{zB, zB, zW, zW, zW, zW};
    Object ^ret = method->Invoke(api, args);
    if (!safe_cast<Boolean>(ret)) {
        writeClrBuffer(outErr, outErrBytes, "DP100 GetCurrentBasic returned false");
        return false;
    }
    out.group = safe_cast<Byte>(args[0]);
    out.enabled = safe_cast<Byte>(args[1]) != 0;
    out.setMv = safe_cast<UInt16>(args[2]);
    out.setMa = safe_cast<UInt16>(args[3]);
    return true;
}

} // namespace

namespace ir_dp100 {

int32_t dp100ClrOpen(const Dp100Config &cfg, void **outSession,
                     char *outIdentity, int32_t outIdentityBytes,
                     char *outErr, int32_t outErrBytes) noexcept
{
    writeClrBuffer(outIdentity, outIdentityBytes, {});
    writeClrBuffer(outErr, outErrBytes, {});
    if (!outSession) {
        writeClrBuffer(outErr, outErrBytes, "outSession is NULL");
        return IR_NULL_POINTER;
    }
    *outSession = nullptr;

    Dp100ClrSession *session = nullptr;
    try {
        String ^managedDllPath = Path::GetFullPath(utf8ToManaged(cfg.dllPath));
        if (!File::Exists(managedDllPath)) {
            writeClrBufferList(outErr, outErrBytes, {"DP100 vendor DLL not found: ", cfg.dllPath});
            return IR_IO_ERROR;
        }

        Assembly ^asmObj = Assembly::LoadFrom(managedDllPath);
        Type ^apiType = asmObj->GetType("ATK_DP100DLL.ATKDP100API", true);
        Type ^delegateType = asmObj->GetType("ATK_DP100DLL.ATKDP100API+ReceBasicInfo", true);

        session = new Dp100ClrSession();
        session->timeoutMs = cfg.timeoutMs;
        session->apiType = apiType;
        session->api = Activator::CreateInstance(apiType);
        session->connStateProp = apiType->GetProperty("ConnState");
        session->receBasicInfoField = apiType->GetField("ReceBasicInfoEvent");
        session->devOpenOrCloseMethod = apiType->GetMethod("DevOpenOrClose");
        session->getDevInfoMethod = apiType->GetMethod("GetDevInfo");
        session->getCurrentBasicMethod = apiType->GetMethod("GetCurrentBasic");
        session->getBasicInfoMethod = apiType->GetMethod("GetBasicInfo");
        session->openOutMethod = apiType->GetMethod("OpenOut");
        session->closeOutMethod = apiType->GetMethod("CloseOut");

        if (static_cast<PropertyInfo ^>(session->connStateProp) == nullptr ||
            static_cast<FieldInfo ^>(session->receBasicInfoField) == nullptr ||
            static_cast<MethodInfo ^>(session->devOpenOrCloseMethod) == nullptr ||
            static_cast<MethodInfo ^>(session->getDevInfoMethod) == nullptr ||
            static_cast<MethodInfo ^>(session->getCurrentBasicMethod) == nullptr ||
            static_cast<MethodInfo ^>(session->getBasicInfoMethod) == nullptr ||
            static_cast<MethodInfo ^>(session->openOutMethod) == nullptr ||
            static_cast<MethodInfo ^>(session->closeOutMethod) == nullptr) {
            cleanupManagedSession(session);
            delete session;
            session = nullptr;
            writeClrBuffer(outErr, outErrBytes,
                           "DP100 vendor assembly is missing expected ATKDP100API members");
            return IR_IO_ERROR;
        }

        Dp100Receiver ^rx = gcnew Dp100Receiver(session->gateSlot);
        session->receiver = rx;
        Delegate ^del = Delegate::CreateDelegate(delegateType, rx, "OnBasicInfo");
        session->receBasicInfoField->SetValue(session->api, del);

        if (!getConnState(session)) {
            session->devOpenOrCloseMethod->Invoke(session->api, nullptr);
        }
        if (!getConnState(session)) {
            cleanupManagedSession(session);
            delete session;
            session = nullptr;
            writeClrBuffer(outErr, outErrBytes, "DP100 USB HID failed to open");
            return IR_IO_ERROR;
        }

        array<Object ^> ^infoArgs = gcnew array<Object ^>{
            String::Empty, String::Empty, String::Empty, String::Empty, String::Empty
        };
        Object ^infoOk = session->getDevInfoMethod->Invoke(session->api, infoArgs);
        const std::string kindStr = cleanManagedField(safe_cast<String ^>(infoArgs[0]));
        const std::string versionStr = cleanManagedField(safe_cast<String ^>(infoArgs[2]));
        const std::string snStr = cleanManagedField(safe_cast<String ^>(infoArgs[3]));

        String ^kindClean = utf8ToManaged(kindStr);
        String ^snClean = utf8ToManaged(snStr);
        String ^expectedSn = utf8ToManaged(cfg.serial);

        if (!safe_cast<Boolean>(infoOk) ||
            kindClean->IndexOf("DP100", StringComparison::OrdinalIgnoreCase) < 0 ||
            !String::Equals(snClean, expectedSn->Trim(), StringComparison::OrdinalIgnoreCase)) {
            cleanupManagedSession(session);
            delete session;
            session = nullptr;
            writeClrBufferList(outErr, outErrBytes,
                               {"DP100 identity check failed (kind='", kindStr,
                                "', serial='", snStr,
                                "', expected='", cfg.serial, "')"});
            return IR_IO_ERROR;
        }

        // Identity first: the caller may read it even though the session pointer is swapped in
        // right after (allocation-free, so nothing can fail in between).
        writeClrBufferList(outIdentity, outIdentityBytes,
                           {kindStr, " ", snStr, versionStr.empty() ? "" : " ", versionStr});
        *outSession = session;
        return IR_OK;
    } catch (System::OutOfMemoryException ^) {
        if (session) {
            cleanupManagedSession(session);
            delete session;
            session = nullptr;
        }
        writeClrBuffer(outErr, outErrBytes, "Out of memory in dp100ClrOpen");
        return IR_COMPUTATION_FAILED;
    } catch (const std::bad_alloc &) {
        if (session) {
            cleanupManagedSession(session);
            delete session;
            session = nullptr;
        }
        writeClrBuffer(outErr, outErrBytes, "Out of memory in dp100ClrOpen");
        return IR_COMPUTATION_FAILED;
    } catch (Exception ^ex) {
        if (session) {
            cleanupManagedSession(session);
            delete session;
            session = nullptr;
        }
        try {
            const std::string message = formatManagedException(ex);
            writeClrBuffer(outErr, outErrBytes, message);
        } catch (...) {
            writeClrBuffer(outErr, outErrBytes, "Managed exception in dp100ClrOpen");
        }
        return IR_IO_ERROR;
    } catch (const std::exception &ex) {
        if (session) {
            cleanupManagedSession(session);
            delete session;
            session = nullptr;
        }
        writeClrBuffer(outErr, outErrBytes,
                       ex.what() ? ex.what() : "Native exception in dp100ClrOpen");
        return IR_IO_ERROR;
    } catch (...) {
        if (session) {
            cleanupManagedSession(session);
            delete session;
            session = nullptr;
        }
        writeClrBuffer(outErr, outErrBytes, "Unknown native exception in dp100ClrOpen");
        return IR_IO_ERROR;
    }
}

int32_t dp100ClrRead(void *rawSession, IRPowerReading &outReading,
                     char *outErr, int32_t outErrBytes) noexcept
{
    writeClrBuffer(outErr, outErrBytes, {});
    outReading = IRPowerReading{};
    auto *session = static_cast<Dp100ClrSession *>(rawSession);
    if (!session) {
        writeClrBuffer(outErr, outErrBytes, "Invalid DP100 session");
        return IR_INVALID_HANDLE;
    }

    try {
        if (!getConnState(session)) {
            writeClrBuffer(outErr, outErrBytes, "DP100 USB HID is disconnected");
            return IR_IO_ERROR;
        }

        BasicState basic{};
        if (!readCurrentBasic(session, basic, outErr, outErrBytes)) {
            return IR_IO_ERROR;
        }

        session->gateSlot->gate.beginWait();
        try {
            Object ^reqOk = session->getBasicInfoMethod->Invoke(session->api, nullptr);
            if (!safe_cast<Boolean>(reqOk)) {
                session->gateSlot->gate.cancelWait();
                writeClrBuffer(outErr, outErrBytes, "DP100 GetBasicInfo returned false");
                return IR_IO_ERROR;
            }
        } catch (...) {
            session->gateSlot->gate.cancelWait();
            throw;
        }

        uint16_t measMv = 0;
        uint16_t measMa = 0;
        if (!session->gateSlot->gate.wait(static_cast<uint32_t>(session->timeoutMs), measMv,
                                          measMa)) {
            writeClrBuffer(outErr, outErrBytes,
                           "DP100 measured voltage/current readback timed out");
            return IR_TIMEOUT;
        }

        outReading.setpoint_v = static_cast<double>(basic.setMv) / 1000.0;
        outReading.current_limit_a = static_cast<double>(basic.setMa) / 1000.0;
        outReading.measured_v = static_cast<double>(measMv) / 1000.0;
        outReading.measured_a = static_cast<double>(measMa) / 1000.0;
        outReading.output_enabled = basic.enabled ? 1 : 0;
        outReading.reserved = 0;
        return IR_OK;
    } catch (System::OutOfMemoryException ^) {
        writeClrBuffer(outErr, outErrBytes, "Out of memory in dp100ClrRead");
        return IR_COMPUTATION_FAILED;
    } catch (const std::bad_alloc &) {
        writeClrBuffer(outErr, outErrBytes, "Out of memory in dp100ClrRead");
        return IR_COMPUTATION_FAILED;
    } catch (Exception ^ex) {
        try {
            const std::string message = formatManagedException(ex);
            writeClrBuffer(outErr, outErrBytes, message);
        } catch (...) {
            writeClrBuffer(outErr, outErrBytes, "Managed exception in dp100ClrRead");
        }
        return IR_IO_ERROR;
    } catch (const std::exception &ex) {
        writeClrBuffer(outErr, outErrBytes,
                       ex.what() ? ex.what() : "Native exception in dp100ClrRead");
        return IR_IO_ERROR;
    } catch (...) {
        writeClrBuffer(outErr, outErrBytes, "Unknown native exception in dp100ClrRead");
        return IR_IO_ERROR;
    }
}

int32_t dp100ClrSetOutput(void *rawSession, bool enabled,
                          IRPowerReading &outReadback,
                          char *outErr, int32_t outErrBytes) noexcept
{
    writeClrBuffer(outErr, outErrBytes, {});
    outReadback = IRPowerReading{};
    auto *session = static_cast<Dp100ClrSession *>(rawSession);
    if (!session) {
        writeClrBuffer(outErr, outErrBytes, "Invalid DP100 session");
        return IR_INVALID_HANDLE;
    }

    try {
        if (!getConnState(session)) {
            writeClrBuffer(outErr, outErrBytes, "DP100 USB HID is disconnected");
            return IR_IO_ERROR;
        }

        BasicState basic{};
        if (!readCurrentBasic(session, basic, outErr, outErrBytes)) {
            return IR_IO_ERROR;
        }

        MethodInfo ^action = enabled ? session->openOutMethod : session->closeOutMethod;
        array<Object ^> ^args = gcnew array<Object ^>{
            basic.group,
            basic.setMa,
            basic.setMv
        };
        Object ^ok = action->Invoke(session->api, args);
        if (!safe_cast<Boolean>(ok)) {
            writeClrBuffer(outErr, outErrBytes,
                           enabled ? "DP100 OpenOut request failed"
                                   : "DP100 CloseOut request failed");
            return IR_IO_ERROR;
        }

        Sleep(150);
        const int32_t rc = dp100ClrRead(rawSession, outReadback, outErr, outErrBytes);
        if (rc != IR_OK) {
            return rc;
        }
        if ((outReadback.output_enabled != 0) != enabled) {
            writeClrBuffer(outErr, outErrBytes, "DP100 output readback mismatch");
            return IR_IO_ERROR;
        }
        return IR_OK;
    } catch (System::OutOfMemoryException ^) {
        writeClrBuffer(outErr, outErrBytes, "Out of memory in dp100ClrSetOutput");
        return IR_COMPUTATION_FAILED;
    } catch (const std::bad_alloc &) {
        writeClrBuffer(outErr, outErrBytes, "Out of memory in dp100ClrSetOutput");
        return IR_COMPUTATION_FAILED;
    } catch (Exception ^ex) {
        try {
            const std::string message = formatManagedException(ex);
            writeClrBuffer(outErr, outErrBytes, message);
        } catch (...) {
            writeClrBuffer(outErr, outErrBytes, "Managed exception in dp100ClrSetOutput");
        }
        return IR_IO_ERROR;
    } catch (const std::exception &ex) {
        writeClrBuffer(outErr, outErrBytes,
                       ex.what() ? ex.what() : "Native exception in dp100ClrSetOutput");
        return IR_IO_ERROR;
    } catch (...) {
        writeClrBuffer(outErr, outErrBytes, "Unknown native exception in dp100ClrSetOutput");
        return IR_IO_ERROR;
    }
}

int32_t dp100ClrClose(void *rawSession, char *outErr, int32_t outErrBytes) noexcept
{
    writeClrBuffer(outErr, outErrBytes, {});
    auto *session = static_cast<Dp100ClrSession *>(rawSession);
    if (!session) {
        writeClrBuffer(outErr, outErrBytes, "Invalid DP100 session");
        return IR_INVALID_HANDLE;
    }

    // Detach before touching the managed world: from here on the vendor delegate can only find a
    // detached slot, so it cannot reach the gate even if the teardown below throws.
    if (session->gateSlot) session->gateSlot->detach();

    int32_t status = IR_OK;
    try {
        FieldInfo ^evtField = session->receBasicInfoField;
        Object ^api = session->api;
        if (evtField != nullptr && api != nullptr) {
            evtField->SetValue(api, nullptr);
        }
        MethodInfo ^toggle = session->devOpenOrCloseMethod;
        if (api != nullptr && toggle != nullptr && getConnState(session)) {
            toggle->Invoke(api, nullptr);
            if (getConnState(session)) {
                writeClrBuffer(outErr, outErrBytes,
                               "DP100 failed to close USB HID connection");
                status = IR_IO_ERROR;
            }
        }
    } catch (System::OutOfMemoryException ^) {
        writeClrBuffer(outErr, outErrBytes, "Out of memory in dp100ClrClose");
        status = IR_COMPUTATION_FAILED;
    } catch (const std::bad_alloc &) {
        writeClrBuffer(outErr, outErrBytes, "Out of memory in dp100ClrClose");
        status = IR_COMPUTATION_FAILED;
    } catch (Exception ^ex) {
        try {
            const std::string message = formatManagedException(ex);
            writeClrBuffer(outErr, outErrBytes, message);
        } catch (...) {
            writeClrBuffer(outErr, outErrBytes, "Managed exception in dp100ClrClose");
        }
        status = IR_IO_ERROR;
    } catch (const std::exception &ex) {
        writeClrBuffer(outErr, outErrBytes,
                       ex.what() ? ex.what() : "Native exception in dp100ClrClose");
        status = IR_IO_ERROR;
    } catch (...) {
        writeClrBuffer(outErr, outErrBytes, "Unknown native exception in dp100ClrClose");
        status = IR_IO_ERROR;
    }

    // Second best-effort pass when the first one failed (the ladder can be entered before the HID
    // close); it must not mask the original status.
    if (status != IR_OK) cleanupManagedSession(session);

    // Unconditional: the session must never leak, whatever the teardown outcome was.  The
    // destructor detaches/releases the slot idempotently, and the GateSlot stays alive through
    // Dp100Receiver's reference while the vendor assembly still holds the delegate.
    delete session;
    return status;
}

} // namespace ir_dp100
