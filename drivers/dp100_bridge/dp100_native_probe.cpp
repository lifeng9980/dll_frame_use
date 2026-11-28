#include "IR_power_driver_abi.h"
#include "dp100_json.h"
#include "dp100_sample_gate.h"

#include <Windows.h>
#include <cstdint>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <filesystem>
#include <iostream>
#include <string>
#include <thread>
#include <vector>

namespace {

// dp100_bridge_internal.h is intentionally not included here: the probe only exercises the
// public power-driver ABI plus the shared self-contained JSON helper.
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

    // 4. Post-timeout resync must FAIL CLOSED: the timeout from step 3 armed one outstanding
    //    late reply, so an empty drain cannot prove the stream is synchronized.
    if (!gate.needsResync()) return fail("Timeout did not arm the post-timeout resync latch");
    if (gate.pendingLateReplies() != 1) return fail("Timeout did not count exactly one late reply");
    if (gate.deliver(8888, 8888)) return fail("Late callback after timeout was accepted");
    if (!gate.needsResync()) return fail("Orphan late callback cleared the resync latch");
    if (gate.resync(50)) return fail("Empty drain reported success without receiving the reply");
    if (!gate.needsResync()) return fail("Empty drain cleared the latch (must stay desynchronized)");
    if (gate.pendingLateReplies() != 1) return fail("Empty drain dropped the outstanding reply debt");
    // A confirmed drain (the missing reply actually arrives and is discarded) clears the latch.
    std::thread tLate([&]() {
        Sleep(5);
        gate.deliver(8888, 8888);
    });
    const bool lateDrained = gate.resync(500);
    tLate.join();
    if (!lateDrained) return fail("Confirmed late-reply drain did not report success");
    if (gate.needsResync()) return fail("Confirmed late-reply drain did not clear the latch");
    if (gate.pendingLateReplies() != 0) return fail("Confirmed drain left reply debt behind");
    gate.beginWait();
    std::thread tFresh([&]() {
        Sleep(10);
        gate.deliver(12005, 510);
    });
    const bool okFresh = gate.wait(500, mv, ma);
    tFresh.join();
    if (!okFresh || mv != 12005 || ma != 510) {
        return fail("Fresh sample after a confirmed resync was rejected");
    }
    if (gate.needsResync()) return fail("resync latch still set after a successful cycle");

    // 5. Several consecutive timeouts each owe one reply: every one of them must be drained before
    //    the gate may accept a measurement again.
    gate.beginWait();
    if (gate.wait(10, mv, ma)) return fail("Expected timeout #1 in the multi-debt scenario");
    gate.beginWait();
    if (gate.wait(10, mv, ma)) return fail("Expected timeout #2 in the multi-debt scenario");
    if (gate.pendingLateReplies() != 2) return fail("Two timeouts did not accumulate two replies");
    // Only one late reply arrives: the drain is still unconfirmed, so the latch must stay armed.
    std::thread tOne([&]() {
        Sleep(5);
        gate.deliver(7777, 7777);
    });
    const bool partial = gate.resync(120);
    tOne.join();
    if (partial) return fail("Partial drain reported success with one reply still outstanding");
    if (!gate.needsResync()) return fail("Partial drain cleared the latch");
    if (gate.pendingLateReplies() != 1) return fail("Partial drain miscounted the remaining replies");
    // The second reply arrives: now every debt is settled in a single confirmed drain.
    std::thread tTwo([&]() {
        Sleep(5);
        gate.deliver(7778, 7778);
    });
    const bool complete = gate.resync(500);
    tTwo.join();
    if (!complete) return fail("Full drain of two replies did not report success");
    if (gate.needsResync()) return fail("Full drain left the latch armed");
    gate.beginWait();
    if (gate.wait(20, mv, ma)) return fail("A drained stale reply leaked into the next wait");
    gate.beginWait();
    std::thread tFresh2([&]() {
        Sleep(10);
        gate.deliver(12010, 511);
    });
    const bool okFresh2 = gate.wait(500, mv, ma);
    tFresh2.join();
    if (!okFresh2 || mv != 12010 || ma != 511) {
        return fail("Fresh sample after the multi-debt drain was rejected");
    }

    // 6. ``poison()`` latches permanently (until the session is reopened) and never reports success.
    gate.poison();
    if (!gate.poisoned()) return fail("poison() did not latch the gate");
    if (!gate.needsResync()) return fail("poisoned gate does not report needsResync()");
    if (gate.resync(0)) return fail("poisoned gate reported a successful resync");
    gate.beginWait();
    if (gate.wait(10, mv, ma)) return fail("poisoned gate delivered a sample");

    // 7. ``cancelWait()`` (and teardown) must close the gate WITHOUT erasing reply debt or poison:
    //    a reply still on the wire can never become a "fresh" sample after a close.
    gate.cancelWait();
    if (!gate.needsResync()) return fail("cancelWait erased the resync latch/poison");
    if (!gate.poisoned()) return fail("cancelWait cleared the poisoned state");
    if (gate.deliver(1, 1)) return fail("Callback after cancelWait was accepted");

    // 8. Ambiguous submission failure (``GetBasicInfo`` returned false / threw after ``beginWait``):
    //    the session is poisoned while its reply is still on the wire.  The delayed callback must be
    //    discarded and the gate must stay fail-closed for both resync() and wait().
    {
        ir_dp100::Dp100SampleGate ambiguous;
        uint16_t amv = 0, ama = 0;
        ambiguous.beginWait();
        std::thread tDelayed([&]() {
            Sleep(20);
            ambiguous.deliver(4242, 4242);
        });
        ambiguous.poison();  // what poisonSession() does on an ambiguous submit failure
        tDelayed.join();
        if (!ambiguous.poisoned()) return fail("ambiguous-failure gate is not poisoned");
        if (!ambiguous.needsResync()) return fail("ambiguous-failure gate reports no resync need");
        if (ambiguous.resync(200)) return fail("poisoned gate reported a successful resync");
        ambiguous.beginWait();
        if (ambiguous.wait(50, amv, ama)) {
            return fail("Delayed callback satisfied a poisoned gate after an ambiguous failure");
        }
        if (ambiguous.deliver(1, 1)) return fail("poisoned gate accepted a new callback");
        if (ambiguous.wait(10, amv, ama)) {
            return fail("poisoned gate produced a sample from a late callback");
        }
    }

    // 9. Reply debt survives a close (``cancelWait``): the next session must drain it, not accept it.
    {
        ir_dp100::Dp100SampleGate debt;
        uint16_t dmv = 0, dma = 0;
        debt.beginWait();
        if (debt.wait(10, dmv, dma)) return fail("Expected a timeout while arming the debt probe");
        debt.cancelWait();
        if (debt.pendingLateReplies() != 1) return fail("cancelWait erased the outstanding reply debt");
        if (!debt.needsResync()) return fail("cancelWait cleared the resync latch");
        if (debt.resync(30)) return fail("Empty drain after close reported success");
        if (!debt.needsResync()) return fail("Empty drain after close cleared the debt");
    }

    std::cout << "[PASS] test-gate: normal, orphan, timeout, late-callback isolation, fail-closed "
                 "post-timeout resync (empty drain latches, confirmed drain clears, multi-timeout "
                 "debt, ambiguous-submit poison, debt survives teardown) verified\n";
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
    const std::string validCfg = dp100_json::ObjectBuilder()
                                     .setString("dll_path", "C:/dummy/ATK-DP100DLL(x64).dll")
                                     .setString("serial", "1427A905")
                                     .setInteger("timeout_ms", 1500)
                                     .build();
    if (desc->validate_config(validCfg.c_str(), err, sizeof(err)) != IR_OK) {
        FreeLibrary(mod);
        return fail(std::string("Valid config rejected: ") + err);
    }
    {
        // The builder must emit strict RFC 8259 JSON and keep timeout_ms an exact integer.
        dp100_json::Value roundTrip;
        std::string parseErr;
        if (!dp100_json::parseObject(validCfg, roundTrip, parseErr)) {
            FreeLibrary(mod);
            return fail("Object builder emitted unparsable JSON: " + parseErr);
        }
        const dp100_json::Value *timeout = roundTrip.find("timeout_ms");
        if (!timeout || !timeout->isInteger() || timeout->int_value != 1500) {
            FreeLibrary(mod);
            return fail("Object builder lost the integer timeout_ms value");
        }
    }

    // Escape handling that must be accepted: escaped backslash, escaped quote, BMP \uXXXX,
    // a UTF-16 surrogate pair, and arbitrary whitespace / key order.
    const std::vector<std::string> escapedCfgs{
        R"({"dll_path":"C:\\dummy\\ATK-DP100DLL(x64).dll","serial":"1427A905","timeout_ms":1500})",
        "{\"dll_path\":\"\\u0041\\u00e9\\\"quoted\\\".dll\",\"serial\":\"1427A905\"}",
        "{\n\t \"timeout_ms\" : 50 ,\r\n \"serial\":\"1427A905\",\t\"dll_path\":\"x.dll\"\n}",
        // Valid raw multi-byte UTF-8 (2-, 3- and 4-byte sequences) must be accepted verbatim;
        // only *malformed* sequences are rejected (see the invalidUtf8 negatives below).
        "{\"dll_path\":\"C:/dummy/\xE6\xB5\x8B\xE8\xAF\x95-\xC3\xA9-\xF0\x9F\x98\x80.dll\","
        "\"serial\":\"1427A905\",\"timeout_ms\":1500}",
    };
    for (const auto &cfg : escapedCfgs) {
        if (desc->validate_config(cfg.c_str(), err, sizeof(err)) != IR_OK) {
            FreeLibrary(mod);
            return fail("Escaped/whitespace config rejected: " + cfg + " -> " + err);
        }
    }

    // Recursion guard: exactly kMaxDepth nested arrays parse, kMaxDepth + 1 must fail with an
    // error that names the cap (exercised directly on dp100_json::parse, no HID involved).
    {
        const auto nested = [](int depth) {
            return std::string(static_cast<size_t>(depth), '[') + "1" +
                   std::string(static_cast<size_t>(depth), ']');
        };
        dp100_json::Value atLimit;
        dp100_json::Value overLimit;
        std::string depthErr;
        if (!dp100_json::parse(nested(dp100_json::kMaxDepth), atLimit, depthErr)) {
            FreeLibrary(mod);
            return fail("dp100_json rejected a document at kMaxDepth: " + depthErr);
        }
        if (dp100_json::parse(nested(dp100_json::kMaxDepth + 1), overLimit, depthErr)) {
            FreeLibrary(mod);
            return fail("dp100_json accepted nesting beyond kMaxDepth");
        }
        if (depthErr.find("kMaxDepth") == std::string::npos) {
            FreeLibrary(mod);
            return fail("depth-limit error does not name kMaxDepth: " + depthErr);
        }
    }

    // Exact int64_t range (uint64_t accumulation): INT64_MIN must fit, INT64_MAX + 1 must not.
    {
        dp100_json::Value number;
        std::string numberErr;
        if (!dp100_json::parse("-9223372036854775808", number, numberErr) ||
            !number.isInteger() || number.int_value != INT64_MIN) {
            FreeLibrary(mod);
            return fail("dp100_json rejected INT64_MIN as an integer: " + numberErr);
        }
        if (!dp100_json::parse("9223372036854775807", number, numberErr) ||
            !number.isInteger() || number.int_value != INT64_MAX) {
            FreeLibrary(mod);
            return fail("dp100_json rejected INT64_MAX as an integer: " + numberErr);
        }
        if (!dp100_json::parse("9223372036854775808", number, numberErr) ||
            number.isInteger()) {
            FreeLibrary(mod);
            return fail("dp100_json accepted INT64_MAX + 1 as an integer");
        }
        if (!dp100_json::parse("-9223372036854775809", number, numberErr) ||
            number.isInteger()) {
            FreeLibrary(mod);
            return fail("dp100_json accepted INT64_MIN - 1 as an integer");
        }
    }

    // Same cap through the public callback: the object prefix stays valid, only the value of
    // ``extra`` exceeds the limit, so the rejection message must name kMaxDepth.
    std::string deepCfg = R"({"dll_path":"x.dll","serial":"1427A905","extra":)";
    deepCfg += std::string(static_cast<size_t>(dp100_json::kMaxDepth + 6), '[');
    deepCfg += '1';
    deepCfg += std::string(static_cast<size_t>(dp100_json::kMaxDepth + 6), ']');
    deepCfg += '}';

    // Raw (unescaped) non-ASCII bytes must be well-formed UTF-8: on Windows the config string
    // originates from UTF-8 JSON, so stray/invalid bytes indicate corruption and are rejected.
    const auto invalidUtf8 = [](const std::string &bytes) {
        return std::string(R"({"dll_path":"x)") + bytes + R"(.dll","serial":"1427A905"})";
    };

    const std::vector<std::string> badCfgs{
        "",                                                    // empty input
        invalidUtf8("\xFF"),                                   // F5..FF lead byte
        invalidUtf8("\xC3\x28"),                               // 2-byte lead + ASCII
        invalidUtf8("\xC0\xAF"),                               // overlong '/'
        invalidUtf8("\xED\xA0\x80"),                           // UTF-8-encoded surrogate
        invalidUtf8("\xE2\x82"),                               // truncated 3-byte sequence
        invalidUtf8(std::string("\x80", 1)),                   // stray continuation byte
        invalidUtf8("\xF4\x90\x80\x80"),                       // above U+10FFFF
        "{",                                                   // truncated object
        "[]",                                                  // non-object root
        "null",                                                // non-object root
        R"({"dll_path":"x.dll","serial":"1427A905"} trailing)",          // trailing garbage
        R"({"dll_path":"x.dll","serial":"1427A905",})",                 // trailing comma
        R"({'dll_path':'x.dll','serial':'1427A905'})",                       // single quotes
        R"({"dll_path":"x.dll","dll_path":"y.dll","serial":"1427A905"})", // duplicate key
        R"({"dll_path":"x\u0000y.dll","serial":"1427A905"})",             // embedded NUL
        R"({"dll_path":"x\ud800.dll","serial":"1427A905"})",              // lone high surrogate
        R"({"dll_path":"x\udc00.dll","serial":"1427A905"})",              // lone low surrogate
        R"({"dll_path":"x\ud800\u0041.dll","serial":"1427A905"})",        // high + non-low
        R"({"dll_path":"x\u12.dll","serial":"1427A905"})",                // truncated \u
        "{\"dll_path\":\"x\ty.dll\",\"serial\":\"1427A905\"}",           // raw TAB
        R"({"dll_path":"x\q.dll","serial":"1427A905"})",                  // unknown escape
        R"({"dll_path":01500,"serial":"1427A905"})",                       // leading zero
        R"({"dll_path":"x.dll","serial":"1427A905","timeout_ms":1500.5})",  // float
        R"({"dll_path":"x.dll","serial":"1427A905","timeout_ms":1500.0})",  // float form
        R"({"dll_path":"x.dll","serial":"1427A905","timeout_ms":1e3})",     // exponent
        R"({"dll_path":"x.dll","serial":"1427A905","timeout_ms":true})",    // bool
        R"({"dll_path":"x.dll","serial":"1427A905","timeout_ms":"1500"})",  // string
        R"({"dll_path":"x.dll","serial":"1427A905","timeout_ms":null})",    // null
        R"({"dll_path":"x.dll","serial":"1427A905","timeout_ms":49})",      // below range
        R"({"dll_path":"x.dll","serial":"1427A905","timeout_ms":60001})",   // above range
        R"({"dll_path":"x.dll","serial":"1427A905","timeout_ms":-1})",      // negative
        R"({"dll_path":"x.dll","serial":"1427A905","timeout_ms":99999999999999999999})",
        R"({"dll_path":["x"],"serial":"1427A905"})",                     // array, not string
        R"({"dll_path":{"a":1},"serial":"1427A905"})",                    // object, not string
        R"({"serial":"1427A905"})",                                        // missing dll_path
        R"({"dll_path":"x.dll"})",                                         // missing serial
        R"({"dll_path":"x.dll","serial":"   "})",                        // blank serial
        // Non-ASCII / whitespace-padded / control-char serials: the registry key and the vendor
        // identity match must never disagree on equivalent serials, so they are rejected upfront.
        R"({"dll_path":"x.dll","serial":"\u4e2d\u65871427A905"})",           // non-ASCII serial
        "{\"dll_path\":\"x.dll\",\"serial\":\"1427A905\u00a0\"}",            // NBSP padding
        R"({"dll_path":"x.dll","serial":"1427A905\u0000"})",              // embedded NUL
        "{\"dll_path\":\"x.dll\",\"serial\":\"1427\tA905\"}",                // inner control char
        R"({"dll_path":"x.dll","serial":"1427 A905"})",                     // inner space
        R"({"dll_path":"x.dll","serial":"1427A905","extra":1})",        // unsupported key
        R"({"dll_path":"x.dll","serial":"1427A905","extra":{"a":[1,2,{"b":null}]}})",
    };
    for (const auto &cfg : badCfgs) {
        if (desc->validate_config(cfg.c_str(), err, sizeof(err)) != IR_BAD_ARGUMENT) {
            FreeLibrary(mod);
            return fail("Bad config was not rejected with IR_BAD_ARGUMENT: " + cfg);
        }
    }
    err[0] = '\0';
    if (desc->validate_config(deepCfg.c_str(), err, sizeof(err)) != IR_BAD_ARGUMENT) {
        FreeLibrary(mod);
        return fail("Over-deep nested JSON was not rejected with IR_BAD_ARGUMENT");
    }
    if (std::string(err).find("kMaxDepth") == std::string::npos) {
        FreeLibrary(mod);
        return fail("Over-deep rejection does not name kMaxDepth: " + std::string(err));
    }

    FreeLibrary(mod);
    std::cout << "[PASS] test-validate: descriptor ABI & " << (1 + escapedCfgs.size())
              << " accepted (UTF-8/escape/whitespace) + " << (badCfgs.size() + 1)
              << " rejected (malformed JSON/UTF-8/semantics/depth) configs verified"
                 " (no HID opened)\n";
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
    const std::string wrongCfg = dp100_json::ObjectBuilder()
                                     .setString("dll_path", vendorDll)
                                     .setString("serial", "WRONG_SN_TEST")
                                     .setInteger("timeout_ms", timeoutMs)
                                     .build();
    const int32_t wrongRc = desc->open(wrongCfg.c_str(), &handle, identity, sizeof(identity),
                                       err, sizeof(err));
    if (wrongRc == IR_OK || handle != nullptr) {
        if (handle) desc->close(handle, err, sizeof(err));
        FreeLibrary(mod);
        return fail("Wrong serial unexpectedly succeeded");
    }
    std::cout << "[INFO] wrong-serial rejected as expected: " << err << "\n";

    // 2. Open #1 -> read #1 -> check invalid channel -> close #1.
    const std::string goodCfg = dp100_json::ObjectBuilder()
                                    .setString("dll_path", vendorDll)
                                    .setString("serial", serial)
                                    .setInteger("timeout_ms", timeoutMs)
                                    .build();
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
