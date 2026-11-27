#include "IR_power_driver_abi.h"
#include "dp100_bridge_internal.h"

#include <nlohmann/json.hpp>
#include <algorithm>
#include <cmath>
#include <cstring>
#include <string>
#include <string_view>

namespace {
using Json = nlohmann::json;

void writeBuffer(char *buf, int32_t bufBytes, std::string_view text) noexcept
{
    if (!buf || bufBytes <= 0) return;
    const size_t maxCopy = static_cast<size_t>(bufBytes - 1);
    const size_t n = std::min(maxCopy, text.size());
    if (n > 0) std::memcpy(buf, text.data(), n);
    buf[n] = '\0';
}

bool parseConfig(const char *configJsonUtf8, ir_dp100::Dp100Config &outCfg, std::string &outErr) noexcept
{
    if (!configJsonUtf8 || !*configJsonUtf8) {
        outErr = "DP100 config JSON is empty";
        return false;
    }
    try {
        const Json json = Json::parse(configJsonUtf8);
        if (!json.is_object()) {
            outErr = "DP100 config must be a JSON object";
            return false;
        }
        for (auto it = json.begin(); it != json.end(); ++it) {
            const std::string &k = it.key();
            if (k != "dll_path" && k != "serial" && k != "timeout_ms") {
                outErr = "DP100 config has unsupported field: " + k;
                return false;
            }
        }
        auto readReqString = [&](const char *key, std::string &dst) -> bool {
            const auto it = json.find(key);
            if (it == json.end() || !it->is_string()) {
                outErr = std::string("DP100 config.") + key + " must be a string";
                return false;
            }
            const auto &s = it->get_ref<const std::string &>();
            if (s.find('\0') != std::string::npos) {
                outErr = std::string("DP100 config.") + key + " must not contain NUL";
                return false;
            }
            const auto first = s.find_first_not_of(" \t\r\n");
            if (first == std::string::npos) {
                outErr = std::string("DP100 config.") + key + " must be nonempty";
                return false;
            }
            dst = s.substr(first, s.find_last_not_of(" \t\r\n") - first + 1);
            return true;
        };

        if (!readReqString("dll_path", outCfg.dllPath)) return false;
        if (!readReqString("serial", outCfg.serial)) return false;

        if (const auto it = json.find("timeout_ms"); it != json.end()) {
            if (!it->is_number()) {
                outErr = "DP100 config.timeout_ms must be a number";
                return false;
            }
            const double val = it->get<double>();
            if (!std::isfinite(val) || std::trunc(val) != val || val < 50.0 || val > 60000.0) {
                outErr = "DP100 config.timeout_ms must be an integer in [50, 60000]";
                return false;
            }
            outCfg.timeoutMs = static_cast<int32_t>(val);
        } else {
            outCfg.timeoutMs = 1500;
        }
        return true;
    } catch (const Json::parse_error &ex) {
        outErr = std::string("DP100 config contains invalid JSON: ") + ex.what();
        return false;
    } catch (const std::exception &ex) {
        outErr = ex.what();
        return false;
    } catch (...) {
        outErr = "Unknown error parsing DP100 config";
        return false;
    }
}

int32_t dp100ValidateConfig(const char *config_json_utf8, char *err, int32_t err_bytes) noexcept
{
    writeBuffer(err, err_bytes, {});
    ir_dp100::Dp100Config cfg;
    std::string msg;
    if (!parseConfig(config_json_utf8, cfg, msg)) {
        writeBuffer(err, err_bytes, msg);
        return IR_BAD_ARGUMENT;
    }
    return IR_OK;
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

    ir_dp100::Dp100Config cfg;
    std::string msg;
    if (!parseConfig(config_json_utf8, cfg, msg)) {
        writeBuffer(err, err_bytes, msg);
        return IR_BAD_ARGUMENT;
    }

    void *session = nullptr;
    std::string identity;
    const int32_t rc = ir_dp100::dp100ClrOpen(cfg, &session, identity, msg);
    if (rc != IR_OK) {
        writeBuffer(err, err_bytes, msg);
        return rc;
    }
    *out_handle = session;
    writeBuffer(identity_utf8, identity_bytes, identity);
    return IR_OK;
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

    std::string msg;
    const int32_t rc = ir_dp100::dp100ClrRead(handle, *out_reading, msg);
    if (rc != IR_OK) {
        writeBuffer(err, err_bytes, msg);
    }
    return rc;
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

    std::string msg;
    const int32_t rc = ir_dp100::dp100ClrSetOutput(handle, enabled != 0, *out_readback, msg);
    if (rc != IR_OK) {
        writeBuffer(err, err_bytes, msg);
    }
    return rc;
}

int32_t dp100Close(IRPowerDriverHandle handle, char *err, int32_t err_bytes) noexcept
{
    writeBuffer(err, err_bytes, {});
    if (!handle) {
        writeBuffer(err, err_bytes, "DP100 handle is NULL");
        return IR_INVALID_HANDLE;
    }
    std::string msg;
    const int32_t rc = ir_dp100::dp100ClrClose(handle, msg);
    if (rc != IR_OK) {
        writeBuffer(err, err_bytes, msg);
    }
    return rc;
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
