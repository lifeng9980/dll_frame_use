#include "dp100_bridge_internal.h"
#include "dp100_sample_gate.h"

#include <msclr/gcroot.h>
#include <vcclr.h>
#include <Windows.h>
#include <cstdint>
#include <cstring>
#include <string>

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

public ref class Dp100Receiver {
public:
    explicit Dp100Receiver(ir_dp100::Dp100SampleGate *gate)
        : lock_(gcnew Object()), gate_(gate) {}

    void OnBasicInfo(UInt16 millivolts, UInt16 milliamps)
    {
        System::Threading::Monitor::Enter(lock_);
        try {
            if (gate_ != nullptr) {
                gate_->deliver(millivolts, milliamps);
            }
        } finally {
            System::Threading::Monitor::Exit(lock_);
        }
    }

    void Detach()
    {
        System::Threading::Monitor::Enter(lock_);
        try {
            gate_ = nullptr;
        } finally {
            System::Threading::Monitor::Exit(lock_);
        }
    }

private:
    Object ^lock_;
    ir_dp100::Dp100SampleGate *gate_;
};

struct Dp100ClrSession {
    ir_dp100::Dp100SampleGate gate;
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

void cleanupManagedSession(Dp100ClrSession *session)
{
    if (!session) return;
    try {
        FieldInfo ^evtField = session->receBasicInfoField;
        Object ^api = session->api;
        if (evtField != nullptr && api != nullptr) {
            evtField->SetValue(api, nullptr);
        }
        Dp100Receiver ^rx = session->receiver;
        if (rx != nullptr) {
            rx->Detach();
        }
        MethodInfo ^toggle = session->devOpenOrCloseMethod;
        if (api != nullptr && toggle != nullptr && getConnState(session)) {
            toggle->Invoke(api, nullptr);
        }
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

bool readCurrentBasic(Dp100ClrSession *session, BasicState &out, std::string &err)
{
    MethodInfo ^method = session->getCurrentBasicMethod;
    Object ^api = session->api;
    Byte zB = 0;
    UInt16 zW = 0;
    array<Object ^> ^args = gcnew array<Object ^>{zB, zB, zW, zW, zW, zW};
    Object ^ret = method->Invoke(api, args);
    if (!safe_cast<Boolean>(ret)) {
        err = "DP100 GetCurrentBasic returned false";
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
                     std::string &outIdentity, std::string &outErr) noexcept
{
    *outSession = nullptr;
    outIdentity.clear();
    outErr.clear();

    Dp100ClrSession *session = nullptr;
    try {
        String ^managedDllPath = Path::GetFullPath(utf8ToManaged(cfg.dllPath));
        if (!File::Exists(managedDllPath)) {
            outErr = "DP100 vendor DLL not found: " + cfg.dllPath;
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
            outErr = "DP100 vendor assembly is missing expected ATKDP100API members";
            return IR_IO_ERROR;
        }

        Dp100Receiver ^rx = gcnew Dp100Receiver(&session->gate);
        session->receiver = rx;
        Delegate ^del = Delegate::CreateDelegate(delegateType, rx, "OnBasicInfo");
        session->receBasicInfoField->SetValue(session->api, del);

        if (!getConnState(session)) {
            session->devOpenOrCloseMethod->Invoke(session->api, nullptr);
        }
        if (!getConnState(session)) {
            cleanupManagedSession(session);
            delete session;
            outErr = "DP100 USB HID failed to open";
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
            outErr = "DP100 identity check failed (kind='" + kindStr + "', serial='" + snStr +
                     "', expected='" + cfg.serial + "')";
            return IR_IO_ERROR;
        }

        outIdentity = kindStr + " " + snStr + (versionStr.empty() ? "" : " " + versionStr);
        *outSession = session;
        return IR_OK;
    } catch (Exception ^ex) {
        outErr = formatManagedException(ex);
        if (session) {
            cleanupManagedSession(session);
            delete session;
        }
        return IR_IO_ERROR;
    } catch (const std::exception &ex) {
        outErr = ex.what();
        if (session) {
            cleanupManagedSession(session);
            delete session;
        }
        return IR_IO_ERROR;
    } catch (...) {
        outErr = "Unknown native exception in dp100ClrOpen";
        if (session) {
            cleanupManagedSession(session);
            delete session;
        }
        return IR_IO_ERROR;
    }
}

int32_t dp100ClrRead(void *rawSession, IRPowerReading &outReading,
                     std::string &outErr) noexcept
{
    outErr.clear();
    outReading = IRPowerReading{};
    auto *session = static_cast<Dp100ClrSession *>(rawSession);
    if (!session) {
        outErr = "Invalid DP100 session";
        return IR_INVALID_HANDLE;
    }

    try {
        if (!getConnState(session)) {
            outErr = "DP100 USB HID is disconnected";
            return IR_IO_ERROR;
        }

        BasicState basic{};
        if (!readCurrentBasic(session, basic, outErr)) {
            return IR_IO_ERROR;
        }

        session->gate.beginWait();
        try {
            Object ^reqOk = session->getBasicInfoMethod->Invoke(session->api, nullptr);
            if (!safe_cast<Boolean>(reqOk)) {
                session->gate.cancelWait();
                outErr = "DP100 GetBasicInfo returned false";
                return IR_IO_ERROR;
            }
        } catch (...) {
            session->gate.cancelWait();
            throw;
        }

        uint16_t measMv = 0;
        uint16_t measMa = 0;
        if (!session->gate.wait(static_cast<uint32_t>(session->timeoutMs), measMv, measMa)) {
            outErr = "DP100 measured voltage/current readback timed out";
            return IR_TIMEOUT;
        }

        outReading.setpoint_v = static_cast<double>(basic.setMv) / 1000.0;
        outReading.current_limit_a = static_cast<double>(basic.setMa) / 1000.0;
        outReading.measured_v = static_cast<double>(measMv) / 1000.0;
        outReading.measured_a = static_cast<double>(measMa) / 1000.0;
        outReading.output_enabled = basic.enabled ? 1 : 0;
        outReading.reserved = 0;
        return IR_OK;
    } catch (Exception ^ex) {
        outErr = formatManagedException(ex);
        return IR_IO_ERROR;
    } catch (const std::exception &ex) {
        outErr = ex.what();
        return IR_IO_ERROR;
    } catch (...) {
        outErr = "Unknown native exception in dp100ClrRead";
        return IR_IO_ERROR;
    }
}

int32_t dp100ClrSetOutput(void *rawSession, bool enabled,
                          IRPowerReading &outReadback, std::string &outErr) noexcept
{
    outErr.clear();
    outReadback = IRPowerReading{};
    auto *session = static_cast<Dp100ClrSession *>(rawSession);
    if (!session) {
        outErr = "Invalid DP100 session";
        return IR_INVALID_HANDLE;
    }

    try {
        if (!getConnState(session)) {
            outErr = "DP100 USB HID is disconnected";
            return IR_IO_ERROR;
        }

        BasicState basic{};
        if (!readCurrentBasic(session, basic, outErr)) {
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
            outErr = enabled ? "DP100 OpenOut request failed" : "DP100 CloseOut request failed";
            return IR_IO_ERROR;
        }

        Sleep(150);
        const int32_t rc = dp100ClrRead(rawSession, outReadback, outErr);
        if (rc != IR_OK) {
            return rc;
        }
        if ((outReadback.output_enabled != 0) != enabled) {
            outErr = "DP100 output readback mismatch";
            return IR_IO_ERROR;
        }
        return IR_OK;
    } catch (Exception ^ex) {
        outErr = formatManagedException(ex);
        return IR_IO_ERROR;
    } catch (const std::exception &ex) {
        outErr = ex.what();
        return IR_IO_ERROR;
    } catch (...) {
        outErr = "Unknown native exception in dp100ClrSetOutput";
        return IR_IO_ERROR;
    }
}

int32_t dp100ClrClose(void *rawSession, std::string &outErr) noexcept
{
    outErr.clear();
    auto *session = static_cast<Dp100ClrSession *>(rawSession);
    if (!session) {
        outErr = "Invalid DP100 session";
        return IR_INVALID_HANDLE;
    }

    int32_t status = IR_OK;
    try {
        FieldInfo ^evtField = session->receBasicInfoField;
        Object ^api = session->api;
        if (evtField != nullptr && api != nullptr) {
            evtField->SetValue(api, nullptr);
        }
        Dp100Receiver ^rx = session->receiver;
        if (rx != nullptr) {
            rx->Detach();
        }
        MethodInfo ^toggle = session->devOpenOrCloseMethod;
        if (api != nullptr && toggle != nullptr && getConnState(session)) {
            toggle->Invoke(api, nullptr);
            if (getConnState(session)) {
                outErr = "DP100 failed to close USB HID connection";
                status = IR_IO_ERROR;
            }
        }
    } catch (Exception ^ex) {
        outErr = formatManagedException(ex);
        status = IR_IO_ERROR;
    } catch (const std::exception &ex) {
        outErr = ex.what();
        status = IR_IO_ERROR;
    } catch (...) {
        outErr = "Unknown native exception in dp100ClrClose";
        status = IR_IO_ERROR;
    }

    delete session;
    return status;
}

} // namespace ir_dp100
