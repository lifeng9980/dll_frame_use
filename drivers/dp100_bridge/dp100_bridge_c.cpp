#include "IR_power_driver_abi.h"
#include "dp100_bridge_internal.h"
#include "dp100_json.h"

#include <algorithm>
#include <cstring>
#include <new>
#include <string>
#include <string_view>

namespace {

void writeBuffer(char *buf, int32_t bufBytes, std::string_view text) noexcept
{
    if (!buf || bufBytes <= 0) return;
    const size_t maxCopy = static_cast<size_t>(bufBytes - 1);
    const size_t n = std::min(maxCopy, text.size());
    if (n > 0) std::memcpy(buf, text.data(), n);
    buf[n] = '\0';
}

// Concatenate up to three views into the caller's raw buffer without allocating a
// ``std::string``: diagnostics must stay allocation-free on the failure path.
void writeBufferParts(char *buf, int32_t bufBytes, std::string_view a, std::string_view b,
                      std::string_view c = {}) noexcept
{
    if (!buf || bufBytes <= 0) return;
    const size_t maxCopy = static_cast<size_t>(bufBytes - 1);
    size_t written = 0;
    for (const std::string_view part : {a, b, c}) {
        const size_t n = std::min(maxCopy - written, part.size());
        if (n > 0) std::memcpy(buf + written, part.data(), n);
        written += n;
    }
    buf[written] = '\0';
}

// A DP100 serial is compared against the vendor's `GetDevInfo` string and used as the intra-process
// registry key.  Restricting it to printable ASCII without surrounding whitespace makes both
// comparisons provably identical (no Unicode case/whitespace folding to disagree about).
bool isPlainAsciiSerial(const std::string &serial)
{
    if (serial.empty()) return false;
    for (const char raw : serial) {
        const unsigned char ch = static_cast<unsigned char>(raw);
        if (ch <= 0x20 || ch >= 0x7F) return false;
    }
    return true;
}

// Validates the DP100 driver_config object and fills ``outCfg``.  Deliberately *not* noexcept:
// an allocation failure must unwind out of here so the extern "C" noexcept entry points below
// can turn it into a fixed-literal IR_COMPUTATION_FAILED instead of terminating the host
// process.  Returns IR_OK / IR_BAD_ARGUMENT and writes the diagnostic straight into ``err``.
int32_t parseConfig(const char *configJsonUtf8, ir_dp100::Dp100Config &outCfg,
                    char *err, int32_t errBytes)
{
    if (!configJsonUtf8 || !*configJsonUtf8) {
        writeBuffer(err, errBytes, "DP100 config JSON is empty");
        return IR_BAD_ARGUMENT;
    }
    dp100_json::Value config;
    std::string parseErr;
    if (!dp100_json::parseObject(configJsonUtf8, config, parseErr)) {
        writeBufferParts(err, errBytes, "DP100 config contains invalid JSON: ", parseErr);
        return IR_BAD_ARGUMENT;
    }
    for (const dp100_json::Value::Member &member : config.members) {
        const std::string &k = member.first;
        if (k != "dll_path" && k != "serial" && k != "timeout_ms") {
            writeBufferParts(err, errBytes, "DP100 config has unsupported field: ", k);
            return IR_BAD_ARGUMENT;
        }
    }
    const auto readReqString = [&](const char *key, std::string &dst) -> int32_t {
        const dp100_json::Value *node = config.find(key);
        if (!node || !node->isString()) {
            writeBufferParts(err, errBytes, "DP100 config.", key, " must be a string");
            return IR_BAD_ARGUMENT;
        }
        const std::string &s = node->text;
        if (s.find('\0') != std::string::npos) {
            writeBufferParts(err, errBytes, "DP100 config.", key, " must not contain NUL");
            return IR_BAD_ARGUMENT;
        }
        const auto first = s.find_first_not_of(" \t\r\n");
        if (first == std::string::npos) {
            writeBufferParts(err, errBytes, "DP100 config.", key, " must be nonempty");
            return IR_BAD_ARGUMENT;
        }
        dst = s.substr(first, s.find_last_not_of(" \t\r\n") - first + 1);
        return IR_OK;
    };

    if (const int32_t rc = readReqString("dll_path", outCfg.dllPath); rc != IR_OK) return rc;
    if (const int32_t rc = readReqString("serial", outCfg.serial); rc != IR_OK) return rc;
    if (!isPlainAsciiSerial(outCfg.serial)) {
        writeBuffer(err, errBytes,
                    "DP100 config.serial must be printable ASCII without whitespace or control "
                    "characters (it is matched against the vendor serial and used as the "
                    "intra-process lock key)");
        return IR_BAD_ARGUMENT;
    }

    if (const dp100_json::Value *timeout = config.find("timeout_ms")) {
        if (!timeout->isNumber()) {
            writeBuffer(err, errBytes, "DP100 config.timeout_ms must be a number");
            return IR_BAD_ARGUMENT;
        }
        // Strict integer literal only: ``1500.5``, ``1500.0``, ``1e3`` and ``true`` are all
        // rejected so the HID timeout can never be silently rounded.
        if (!timeout->isInteger()) {
            writeBuffer(err, errBytes, "DP100 config.timeout_ms must be an integer in [50, 60000]");
            return IR_BAD_ARGUMENT;
        }
        if (timeout->int_value < 50 || timeout->int_value > 60000) {
            writeBuffer(err, errBytes, "DP100 config.timeout_ms must be an integer in [50, 60000]");
            return IR_BAD_ARGUMENT;
        }
        outCfg.timeoutMs = static_cast<int32_t>(timeout->int_value);
    } else {
        outCfg.timeoutMs = 1500;
    }
    return IR_OK;
}

// Converts any escaping exception into a status without allocating inside the catch block:
// ``std::bad_alloc`` and unknown exceptions use fixed literals, ``std::exception`` reuses the
// live ``what()`` pointer (copied into the caller buffer before the exception object dies).
template <typename Body>
int32_t guardFailures(char *err, int32_t errBytes, Body &&body) noexcept
{
    try {
        return body();
    } catch (const std::bad_alloc &) {
        writeBuffer(err, errBytes, "Out of memory in DP100 bridge");
        return IR_COMPUTATION_FAILED;
    } catch (const std::exception &ex) {
        writeBuffer(err, errBytes,
                    ex.what() ? ex.what() : "Native exception in DP100 bridge");
        return IR_COMPUTATION_FAILED;
    } catch (...) {
        writeBuffer(err, errBytes, "Unknown error in DP100 bridge");
        return IR_COMPUTATION_FAILED;
    }
}

int32_t dp100ValidateConfig(const char *config_json_utf8, char *err, int32_t err_bytes) noexcept
{
    writeBuffer(err, err_bytes, {});
    return guardFailures(err, err_bytes, [&]() {
        ir_dp100::Dp100Config cfg;
        return parseConfig(config_json_utf8, cfg, err, err_bytes);
    });
}

int32_t dp100Open(const char *config_json_utf8, IRPowerDriverHandle *out_handle,
                  char *identity_utf8, int32_t identity_bytes,
                  char *err, int32_t err_bytes) noexcept
{
    writeBuffer(err, err_bytes, {});
    writeBuffer(identity_utf8, identity_bytes, {});
    if (!out_handle) {
        writeBuffer(err, err_bytes, "out_handle is NULL");
        return IR_NULL_POINTER;
    }
    *out_handle = nullptr;
    return guardFailures(err, err_bytes, [&]() -> int32_t {
        ir_dp100::Dp100Config cfg;
        if (const int32_t rc = parseConfig(config_json_utf8, cfg, err, err_bytes); rc != IR_OK) {
            return rc;
        }
        // Diagnostics and the identity string are written straight into the caller's buffers:
        // no std::string is alive across the managed/native boundary.
        void *session = nullptr;
        if (const int32_t rc = ir_dp100::dp100ClrOpen(cfg, &session, identity_utf8,
                                                      identity_bytes, err, err_bytes);
            rc != IR_OK) {
            return rc;
        }
        *out_handle = session;
        return IR_OK;
    });
}

int32_t dp100Read(IRPowerDriverHandle handle, int32_t channel,
                  IRPowerReading *out_reading, char *err, int32_t err_bytes) noexcept
{
    writeBuffer(err, err_bytes, {});
    if (!handle) {
        writeBuffer(err, err_bytes, "DP100 handle is NULL");
        return IR_INVALID_HANDLE;
    }
    if (!out_reading) {
        writeBuffer(err, err_bytes, "out_reading is NULL");
        return IR_NULL_POINTER;
    }
    if (channel != 1) {
        writeBuffer(err, err_bytes, "DP100 only supports channel 1");
        return IR_BAD_ARGUMENT;
    }

    // The CLR helper reports straight into ``err``; guardFailures still converts any escaping
    // allocation failure into IR_COMPUTATION_FAILED (this callback is noexcept).
    return guardFailures(err, err_bytes, [&]() {
        return ir_dp100::dp100ClrRead(handle, *out_reading, err, err_bytes);
    });
}

int32_t dp100SetOutput(IRPowerDriverHandle handle, int32_t channel, int32_t enabled,
                       IRPowerReading *out_readback, char *err, int32_t err_bytes) noexcept
{
    writeBuffer(err, err_bytes, {});
    if (!handle) {
        writeBuffer(err, err_bytes, "DP100 handle is NULL");
        return IR_INVALID_HANDLE;
    }
    if (!out_readback) {
        writeBuffer(err, err_bytes, "out_readback is NULL");
        return IR_NULL_POINTER;
    }
    if (channel != 1) {
        writeBuffer(err, err_bytes, "DP100 only supports channel 1");
        return IR_BAD_ARGUMENT;
    }

    return guardFailures(err, err_bytes, [&]() {
        return ir_dp100::dp100ClrSetOutput(handle, enabled != 0, *out_readback, err, err_bytes);
    });
}

int32_t dp100Close(IRPowerDriverHandle handle, char *err, int32_t err_bytes) noexcept
{
    writeBuffer(err, err_bytes, {});
    if (!handle) {
        writeBuffer(err, err_bytes, "DP100 handle is NULL");
        return IR_INVALID_HANDLE;
    }
    return guardFailures(err, err_bytes, [&]() {
        return ir_dp100::dp100ClrClose(handle, err, err_bytes);
    });
}

const IRPowerDriverDescriptor kDp100Descriptor{
    IR_POWER_DRIVER_ABI_VERSION,
    static_cast<uint32_t>(sizeof(IRPowerDriverDescriptor)),
    "dp100",
    IR_POWER_CAP_READ | IR_POWER_CAP_OUTPUT,
    1,
    1,
    &dp100ValidateConfig,
    &dp100Open,
    &dp100Read,
    &dp100SetOutput,
    nullptr,
    &dp100Close
};

} // namespace

extern "C" IR_POWER_DRIVER_EXPORT int32_t ir_power_driver_query(
    const IRPowerDriverDescriptor **out_desc, char *err, int32_t err_bytes) noexcept
{
    writeBuffer(err, err_bytes, {});
    if (!out_desc) {
        writeBuffer(err, err_bytes, "out_desc is NULL");
        return IR_NULL_POINTER;
    }
    *out_desc = &kDp100Descriptor;
    return IR_OK;
}
