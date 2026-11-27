#include "IR_power_driver_abi.h"
#include "dp100_sample_gate.h"

#include <nlohmann/json.hpp>
#include <Windows.h>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <filesystem>
#include <iostream>
#include <string>
#include <thread>
#include <vector>

namespace {
using Json = nlohmann::json;

std::wstring utf8ToWide(const std::string &text)
{
    if (text.empty()) return {};
    const int needed = MultiByteToWideChar(CP_UTF8, MB_ERR_INVALID_CHARS, text.data(),
                                           static_cast<int>(text.size()), nullptr, 0);
    if (needed <= 0) {
        return std::wstring(text.begin(), text.end());
    }
    std::wstring out(static_cast<size_t>(needed), L'\0');
    MultiByteToWideChar(CP_UTF8, MB_ERR_INVALID_CHARS, text.data(),
                        static_cast<int>(text.size()), &out[0], needed);
    return out;
}

bool hasClrLoaded()
{
    return GetModuleHandleW(L"clr.dll") != nullptr ||
           GetModuleHandleW(L"mscoree.dll") != nullptr;
}

int fail(const std::string &msg)
{
    std::cerr << "[FAIL] " << msg << "\n";
    return 1;
}

int testNoClr(const std::string &sdkStationPath)
{
    if (hasClrLoaded()) return fail("CLR already loaded at process startup");

    HMODULE missing = LoadLibraryW(L"nonexistent_dp100_bridge_12345.dll");
    if (missing != nullptr) {
        FreeLibrary(missing);
        return fail("Unexpectedly loaded nonexistent bridge DLL");
    }
    if (hasClrLoaded()) return fail("CLR loaded after failed LoadLibrary");

    if (!sdkStationPath.empty()) {
        const std::wstring widePath = utf8ToWide(sdkStationPath);
        const std::wstring dir = std::filesystem::path(widePath).parent_path().wstring();
        SetDllDirectoryW(dir.c_str());
        HMODULE station = LoadLibraryW(widePath.c_str());
        SetDllDirectoryW(nullptr);
        if (!station) {
            return fail("Failed to load IR_station.dll from: " + sdkStationPath);
        }
        const bool clrAfter = hasClrLoaded();
        FreeLibrary(station);
        if (clrAfter) return fail("Loading IR_station.dll unexpectedly pulled in CLR");
    }

    std::cout << "[PASS] check-no-clr: pure native host and IR_station.dll load without CLR\n";
    return 0;
}

int testGate()
{
    ir_dp100::Dp100SampleGate gate;

    // 1. Orphan callback when not waiting must be dropped.
    if (gate.deliver(12000, 2000)) return fail("Orphan callback was unexpectedly accepted");

    // 2. Normal delivery succeeds.
    gate.beginWait();
    std::thread t1([&]() {
        Sleep(15);
        gate.deliver(12010, 450);
    });
    uint16_t mv = 0, ma = 0;
    const bool ok1 = gate.wait(500, mv, ma);
    t1.join();
    if (!ok1 || mv != 12010 || ma != 450) {
        return fail("Normal gate delivery failed");
    }

    // 3. Timeout closes gate; late callback from timed-out call must be dropped and
    //    must not poison the subsequent wait.
    gate.beginWait();
    mv = 0;
    ma = 0;
    const bool okTimeout = gate.wait(20, mv, ma);
    if (okTimeout) return fail("Expected gate wait to time out");

    if (gate.deliver(9999, 9999)) {
        return fail("Late callback after timeout was accepted instead of dropped");
    }

    gate.beginWait();
    std::thread t2([&]() {
        Sleep(15);
        gate.deliver(12005, 510);
    });
    const bool ok2 = gate.wait(500, mv, ma);
    t2.join();
    if (!ok2 || mv != 12005 || ma != 510) {
        return fail("Subsequent gate wait after late callback failed");
    }

    std::cout << "[PASS] test-gate: normal, orphan, timeout, and late-callback isolation verified\n";
    return 0;
}

const IRPowerDriverDescriptor *loadBridgeDescriptor(const std::string &bridgePath, HMODULE &outMod)
{
    outMod = LoadLibraryW(utf8ToWide(bridgePath).c_str());
    if (!outMod) {
        std::cerr << "[FAIL] LoadLibrary failed for " << bridgePath
                  << " (err=" << GetLastError() << ")\n";
        return nullptr;
    }
    auto queryFn = reinterpret_cast<IRPowerDriverQueryFn>(
        GetProcAddress(outMod, IR_POWER_DRIVER_QUERY_SYMBOL));
    if (!queryFn) {
        std::cerr << "[FAIL] Missing symbol " << IR_POWER_DRIVER_QUERY_SYMBOL << "\n";
        FreeLibrary(outMod);
        outMod = nullptr;
        return nullptr;
    }
    const IRPowerDriverDescriptor *desc = nullptr;
    char err[512]{};
    const int32_t rc = queryFn(&desc, err, sizeof(err));
    if (rc != IR_OK || !desc) {
        std::cerr << "[FAIL] ir_power_driver_query failed (" << rc << "): " << err << "\n";
        FreeLibrary(outMod);
        outMod = nullptr;
        return nullptr;
    }
    return desc;
}

int testValidate(const std::string &bridgePath)
{
    HMODULE mod = nullptr;
    const auto *desc = loadBridgeDescriptor(bridgePath, mod);
    if (!desc) return 1;

    if (desc->abi_version != IR_POWER_DRIVER_ABI_VERSION ||
        desc->struct_size < sizeof(IRPowerDriverDescriptor) ||
        !desc->driver_id || std::string(desc->driver_id) != "dp100" ||
        (desc->capabilities & (IR_POWER_CAP_READ | IR_POWER_CAP_OUTPUT)) !=
            (IR_POWER_CAP_READ | IR_POWER_CAP_OUTPUT) ||
        (desc->capabilities & IR_POWER_CAP_SET) != 0 ||
        desc->min_channel != 1 || desc->max_channel != 1 ||
        !desc->validate_config || !desc->open || !desc->read ||
        !desc->set_output || desc->set_channel != nullptr || !desc->close) {
        FreeLibrary(mod);
        return fail("Descriptor fields/capabilities mismatch");
    }

    char err[512]{};
    const std::string validCfg = Json{
        {"dll_path", "C:/dummy/ATK-DP100DLL(x64).dll"},
        {"serial", "1427A905"},
        {"timeout_ms", 1500}
    }.dump();
    if (desc->validate_config(validCfg.c_str(), err, sizeof(err)) != IR_OK) {
        FreeLibrary(mod);
        return fail(std::string("Valid config rejected: ") + err);
    }

    const std::vector<std::string> badCfgs{
        "",
        "{",
        "[]",
        Json{{"serial", "1427A905"}}.dump(),
        Json{{"dll_path", "x.dll"}, {"serial", ""}}.dump(),
        Json{{"dll_path", "x.dll"}, {"serial", "1427A905"}, {"timeout_ms", 10}}.dump(),
        Json{{"dll_path", "x.dll"}, {"serial", "1427A905"}, {"extra", 1}}.dump(),
    };
    for (const auto &cfg : badCfgs) {
        if (desc->validate_config(cfg.c_str(), err, sizeof(err)) != IR_BAD_ARGUMENT) {
            FreeLibrary(mod);
            return fail("Bad config was not rejected with IR_BAD_ARGUMENT: " + cfg);
        }
    }

    FreeLibrary(mod);
    std::cout << "[PASS] test-validate: descriptor ABI & static precheck verified (no HID opened)\n";
    return 0;
}

int probeLive(const std::string &bridgePath, const std::string &vendorDll,
              const std::string &serial, int32_t timeoutMs)
{
    HMODULE mod = nullptr;
    const auto *desc = loadBridgeDescriptor(bridgePath, mod);
    if (!desc) return 1;

    char err[512]{};
    char identity[256]{};
    IRPowerDriverHandle handle = nullptr;

    // 1. Wrong serial must fail cleanly and release HID.
    const std::string wrongCfg = Json{
        {"dll_path", vendorDll},
        {"serial", "WRONG_SN_TEST"},
        {"timeout_ms", timeoutMs}
    }.dump();
    const int32_t wrongRc = desc->open(wrongCfg.c_str(), &handle, identity, sizeof(identity),
                                       err, sizeof(err));
    if (wrongRc == IR_OK || handle != nullptr) {
        if (handle) desc->close(handle, err, sizeof(err));
        FreeLibrary(mod);
        return fail("Wrong serial unexpectedly succeeded");
    }
    std::cout << "[INFO] wrong-serial rejected as expected: " << err << "\n";

    // 2. Open #1 -> read #1 -> check invalid channel -> close #1.
    const std::string goodCfg = Json{
        {"dll_path", vendorDll},
        {"serial", serial},
        {"timeout_ms", timeoutMs}
    }.dump();
    if (desc->open(goodCfg.c_str(), &handle, identity, sizeof(identity),
                   err, sizeof(err)) != IR_OK || !handle) {
        FreeLibrary(mod);
        return fail(std::string("Open #1 failed: ") + err);
    }

    IRPowerReading r1{};
    if (desc->read(handle, 1, &r1, err, sizeof(err)) != IR_OK) {
        desc->close(handle, err, sizeof(err));
        FreeLibrary(mod);
        return fail(std::string("Read #1 failed: ") + err);
    }
    if (desc->read(handle, 2, &r1, err, sizeof(err)) != IR_BAD_ARGUMENT) {
        desc->close(handle, err, sizeof(err));
        FreeLibrary(mod);
        return fail("Channel 2 was not rejected with IR_BAD_ARGUMENT");
    }
    if (desc->close(handle, err, sizeof(err)) != IR_OK) {
        FreeLibrary(mod);
        return fail(std::string("Close #1 failed: ") + err);
    }
    handle = nullptr;

    // 3. Reopen #2 -> read #2 -> close #2.
    char identity2[256]{};
    if (desc->open(goodCfg.c_str(), &handle, identity2, sizeof(identity2),
                   err, sizeof(err)) != IR_OK || !handle) {
        FreeLibrary(mod);
        return fail(std::string("Reopen #2 failed: ") + err);
    }
    IRPowerReading r2{};
    if (desc->read(handle, 1, &r2, err, sizeof(err)) != IR_OK) {
        desc->close(handle, err, sizeof(err));
        FreeLibrary(mod);
        return fail(std::string("Read #2 failed: ") + err);
    }
    if (desc->close(handle, err, sizeof(err)) != IR_OK) {
        FreeLibrary(mod);
        return fail(std::string("Close #2 failed: ") + err);
    }

    std::printf("[PASS] probe-live: identity='%s' | clr_loaded=%d\n",
                identity, hasClrLoaded() ? 1 : 0);
    std::printf("       read#1: enabled=%d set_v=%.3f set_a=%.3f meas_v=%.3f meas_a=%.3f\n",
                r1.output_enabled, r1.setpoint_v, r1.current_limit_a,
                r1.measured_v, r1.measured_a);
    std::printf("       read#2: enabled=%d set_v=%.3f set_a=%.3f meas_v=%.3f meas_a=%.3f\n",
                r2.output_enabled, r2.setpoint_v, r2.current_limit_a,
                r2.measured_v, r2.measured_a);

    FreeLibrary(mod);
    return 0;
}

} // namespace

std::string wideToUtf8(const wchar_t *text)
{
    if (!text || !*text) return {};
    const int needed = WideCharToMultiByte(CP_UTF8, 0, text, -1, nullptr, 0, nullptr, nullptr);
    if (needed <= 1) return {};
    std::string out(static_cast<size_t>(needed - 1), '\0');
    WideCharToMultiByte(CP_UTF8, 0, text, -1, &out[0], needed, nullptr, nullptr);
    return out;
}

int wmain(int argc, wchar_t **wargv)
{
    SetConsoleOutputCP(CP_UTF8);
    std::vector<std::string> args;
    args.reserve(static_cast<size_t>(argc));
    for (int i = 0; i < argc; ++i) {
        args.push_back(wideToUtf8(wargv[i]));
    }
    if (argc < 2) {
        std::cerr << "Usage: dp100_native_probe [--check-no-clr [--sdk-station <path>]] | "
                     "[--test-gate] | [--test-validate <bridge.dll>] | "
                     "[--probe-live <bridge.dll> --dll <vendor.dll> --serial <sn> [--timeout-ms 1500]]\n";
        return 2;
    }

    const std::string mode = args[1];
    if (mode == "--check-no-clr") {
        std::string stationPath;
        for (int i = 2; i + 1 < argc; ++i) {
            if (args[i] == "--sdk-station") stationPath = args[++i];
        }
        return testNoClr(stationPath);
    }
    if (mode == "--test-gate") {
        return testGate();
    }
    if (mode == "--test-validate" && argc >= 3) {
        return testValidate(args[2]);
    }
    if (mode == "--probe-live" && argc >= 3) {
        const std::string bridge = args[2];
        std::string vendorDll;
        std::string serial;
        int32_t timeoutMs = 1500;
        for (int i = 3; i + 1 < argc; ++i) {
            const std::string &arg = args[i];
            if (arg == "--dll") vendorDll = args[++i];
            else if (arg == "--serial") serial = args[++i];
            else if (arg == "--timeout-ms") timeoutMs = std::atoi(args[++i].c_str());
        }
        if (vendorDll.empty() || serial.empty()) {
            return fail("--probe-live requires --dll and --serial");
        }
        return probeLive(bridge, vendorDll, serial, timeoutMs);
    }

    return fail("Unknown arguments");
}
