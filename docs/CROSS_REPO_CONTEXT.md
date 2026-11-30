# 跨仓研发上下文与演进基线（内部研发文档）

> **隔离声明**：本文件为内部跨仓研发上下文，存放于 `dll_frame_use/docs/`。`dll_frame` 仓库遵循 4 份单一真相源文档策略，且其打包校验脚本 `tools/package_sdk.py` 的 `FORBIDDEN_PATTERNS` 严禁在 `dll_frame` 中出现 `optmeas-usb`、`D:\`、`C:\Users\`、`feat/plugin-arch` 等跨仓或本机路径字样；**切勿将本文件或跨仓关联引用合入 `dll_frame` 客户交付包**。

---

## 1. 文档定位与更新基线

- **更新基线日期**：`2026-11-27`
- **文档定位**：沉淀 `dll_frame`（IR SDK）、`dll_frame_use`（工位应用与外部驱动）、`optmeas-usb` / `FPA测试上位机-v1.1.3`（量产台架现役上位机）以及 `fw_ref`（开源架构参考）之间的模块映射、架构契约、在环硬件（HIL）实测基线、工具链命令与未闭环事项，作为下一步编写**可交接开发文档**的单一事实输入源。

---

## 2. 跨仓目录拓扑与职责边界

| 仓库 / 目录 | 本机路径 | 分支 / 版本基线 | 定位、职责与工程边界 |
|---|---|---|---|
| **IR SDK（`dll_frame`）** | `D:\ProjectFile\ProjectFile_QDL\sln\module\dll_frame` | `feat/plugin-arch` @ `1c5c7a3`（领先 `origin` 2 个提交：`8228898`、`1c5c7a3`，工作区干净） | **纯 C ABI 双动态库框架**（`IR_analysis` 无状态纯数学/图像算子 + `IR_station` 仪器控制、原始采集与 `schemav` JSON 配方引擎）。C++20 实现，Windows x64 / Linux x86_64 源码可移植；零 Qt、零 OpenCV、零第三方运行时 DLL（Asio `1.36.0` 与 nlohmann/json `3.12.0` 仅作私有编译期头依赖，严禁进入 `include/`）。<br>**公共 C ABI 头文件（9 个）**：`IR_status.h`、`IR_types.h`、`IR_analysis.h`、`IR_station.h`、`IR_device.h`、`IR_recipe.h`、`IR_plugin_abi.h`、`IR_plugin_cxx.hpp`、`IR_power_driver_abi.h`。<br>**近期核心演进**：新增 `IR_UDP6730 = 9`、`IR_EXTERNAL_POWER = 10`、`IR_power_driver_abi.h`（`IR_POWER_DRIVER_ABI_VERSION = 1`、`IR_POWER_CAP_READ \| OUTPUT \| SET`）、`PowerSupply` 统一电源抽象、`recipe_parse.cpp` 按能力与通道静态预检、DMM6500 可选 NI-VISA 通道、`mock_power_driver.cpp` CTest 覆盖。<br>**红线**：严格维护 4 份 SSOT 文档（`AGENTS.md`、`SDK.md`、`docs/客户接入说明.md`、`docs/研发与算法指南.md`）；禁止引入 UI/工单/特定产品寻优流、禁止拆微库、严禁破坏 `package_sdk.py` 打包卫生。 |
| **工位应用与外部驱动（`dll_frame_use`）** | `D:\ProjectFile\ProjectFile_QDL\sln\module\dll_frame_use` | `main` @ `a99d75f`（领先 `origin` 1 个提交，工作区干净） | 消费 `dll_frame` 的上层工位工程，承担产品特定初始化顺序、PySide6 组态与保电重测界面、以及将厂商闭源依赖隔离在 core SDK 之外的外部驱动桥接。<br>**`drivers/dp100_bridge/`**：`build_dp100_bridge.ps1`、`dp100_bridge_c.cpp`、`dp100_bridge_clr.cpp`、`dp100_bridge_internal.h`、`dp100_sample_gate.h`、`dp100_native_probe.cpp`。编译为 Windows x64 C++/CLI 混合模式桥接 DLL `ir_dp100_bridge.dll`，隔离厂商 `.NET Framework 4.0 x64` 程序集 `ATK-DP100DLL(x64).dll`。<br>**`python/station/`**：`app.py`（PySide6 界面与工作线程状态机）、`bench.py`（`IR_station` / `IR_analysis` ctypes 绑定 + 单批缓冲复用 + 黑体 C ABI）、`powers.py`（`PowerObservation` 新鲜度语义 + `PowerRoleBinding` 角色与命令计数）、`hil_accept_step4.py`（实机 HIL 验收脚本）、`test_app.py`、`test_bench.py`、`requirements.txt`（含 PySide6 / NumPy / json5，已移除 `pyserial` / `pythonnet`）。<br>**根目录**：`station.json`（`power_devices` 物理设备 + `power_roles` 业务角色双层绑定）、`README.md`、`runs/`（已 `.gitignore` 不入库）。 |
| **现役上位机源码（`optmeas-usb`）** | `D:\ProjectFile\ProjectFile_QDL\sln\optmeas-usb` | `2967a4e`（`FPA测试上位机-v1.1.3` 源码仓） | 量产台架现役 Qt5/C++20 桌面上位机（依赖 Qt Widgets/Concurrent、OpenCV、Qwt 6.3、QtPropertyBrowser、NI-VISA，可选 NI-IMAQ/DirectShow/FFmpeg），是老系统硬件接入、扫描流程与配置格式演进的来源。 |
| **现役台架发布包（`FPA测试上位机-v1.1.3`）** | `D:\ProjectFile\ProjectFile_QDL\sln\FPA测试上位机-v1.1.3` | `v1.1.3`（`version.txt` 记录 Commit `5e7b812139d4a0aefb844bf97c501ed77689434c`） | 现场台架实际部署的可执行包。其 `config/` 目录是当前在环探测器配置与台架参数事实源：如 `detector_profiles/current_detector.jsonc`（TC002A 等 17 型号推荐配置）、`blackbody.json`（DCN1000 COM8）、`oven.json`（GWS STEN COM6）、以及漂移/扫积分时间 `test_plan_*.json`。 |
| **开源参考仓（`fw_ref`）** | `D:\ProjectFile\ProjectFile_QDL\sln\module\fw_ref` | — | 包含 `opentap`、`epics-base`、`areaDetector`、`openhtf-1.6.3`、`udp6730_probe.py`。仅作架构与状态机设计参考，不搬运运行时。 |
| **业务流程参考** | `D:\ProjectFile\ProjectFile_QDL\sln\module\二类生产测试程序流程.xlsx` | — | 含 `FPA`、`组件` 两个 Sheet；仅作生产业务背景对照，不据此在 `dll_frame` 内新增专属控制流。 |

### `optmeas-usb` → `dll_frame` / `dll_frame_use` 模块演进映射

| 领域 | `optmeas-usb` 原有模块 | 新架构落点 | 演进说明 |
|---|---|---|---|
| **原始帧采集** | `camera/`（`USB_DIRECTSHOW`、`USB_FFMPEG`、`CAMERA_LINK` NI-IMAQ、`RawReplaySource`）+ `imaging/`（`FrameQueue`、`FrameDispatcher`） | `dll_frame/station/acquisition/` | DirectShow（Windows）、V4L2（Linux）及 RAW16/RAW32_LE 回放，有界 `FrameQueue`；NI-IMAQ 预留枚举 `IR_NI_IMAQ = 4`（暂返回 `IR_UNSUPPORTED`）。 |
| **仪器控制** | `blackbody/`（PCN7-LT TCP、DCN1000 串口）、`oven/`（GWS STEN）、`power/`（IT6332A）、`device/serial/`（0xCC 探测器串口）、`device/visa/`（DMM6500） | `dll_frame/station/instruments/` | 统一收口至 Asio + 可选 NI-VISA（DMM6500），并新增原生 `IR_UDP6730` 与外部电源驱动加载器 `IR_EXTERNAL_POWER`（DP100 经 `dll_frame_use` 桥接 DLL 接入）。 |
| **图像与指标算法** | `processing/`（GB/GJB、Noise3D、FlickerPixelTest、BlindPixelMap）、`spectral_analysis/` | `dll_frame/analysis/` | 剥离 OpenCV 依赖，纯 C++20 无状态实现，同时保留 `IR_plugin_abi.h` 动态扩展外部算子能力。 |
| **流程与产线扫描** | `autotest/`（`LiveTestPlan`、`StabilityPolicy`、`BurstRecorder`）、`phase_scan/`、`rms_scan/`、`gpol_scan/`、`power_consumption_test/`、`voltage_monitor/`、`detector_config/`（`DetectorProfile` JSONC） | `dll_frame_use` 上层工位（通用配方部分由 `dll_frame/station/procedures/` 承载） | 通用稳态/采集/保存流程由 `schemav` JSON 配方承载；产品特定寻优、交互式重测、工位状态机与 `DetectorProfile`（直接复用 `FPA测试上位机-v1.1.3/config/detector_profiles/current_detector.jsonc`）留在 `dll_frame_use`。 |

---

## 3. 参考开源框架（`fw_ref`）的借鉴与克制边界

遵循 **「复杂度只会转移，优秀设计在于做减法与恰当约束 — 只借设计约束，不搬运行时」**：

| 开源参考 | 本项目已借鉴并落地的设计 | 明确不借（防过度工程） |
|---|---|---|
| **OpenTAP**（`opentap`） | **资源实例与测试步骤解耦**：`station.json` 拆分物理设备实例 `power_devices` 与业务角色 `power_roles`（`detector_power`、`cooler_power`）；资源具显式 `Open/Close` 生命周期并在跨测点/保电重测期间复用。 | 插件反射自动发现、复杂资源依赖图、OpenTAP 整套执行引擎。 |
| **EPICS / areaDetector**（`epics-base`、`areaDetector`） | **设定值（setpoint）与回读值（readback）分离**、`PowerObservation` 新鲜度与有效性语义（超时保留历史读数并将当前状态标 `unknown`、记录 `stale_ms` 与成功时间戳）；单批像素/统计图**缓冲复用**（按 `(count, height, width)` 复用同一块内存）。 | IOC 进程、Channel Access / PVAccess 网络协议栈、数据库记录运行时。 |
| **OpenHTF**（`openhtf-1.6.3`） | **测量阶段边界、有界重试与尝试级归档**：`Station.run()` 在所有预检前先建独立尝试目录并在 `finally` 落盘 `result.json`；写寄存器失败立即进入 `AWAITING_RETEST_DECISION` 不盲目重试，读数/采集瞬态失败最多自动重试 1 次。 | 完整 OpenHTF 框架、Web 前端与重型插件体系。 |

---

## 4. 关键架构决策与工程红线（已冻结契约）

1. **双层设备 / 角色绑定**
   - `station.json` 将物理设备（`power_devices`: driver + connection）与业务角色（`power_roles`: `detector_power` / `cooler_power` → device + channel + 额定值）解耦。
   - 办公点（DP100 + UDP6730）与实验室台架（IT6332A 单机双通道 / UDP6730）只需切换工位配置文件，不修改工位流程与配方逻辑。
2. **纯 C 外部电源驱动 ABI 隔离 CLR**
   - `dll_frame/include/IR_power_driver_abi.h`（`IR_POWER_DRIVER_ABI_VERSION = 1`）与算法插件 `IR_plugin_abi.h` 各自独立装载。
   - `dll_frame` 核心双库严禁直接链接 `.NET` / CLR；未配置外部电源的纯 SCPI 宿主进程零 CLR 加载（`clr.dll` / `mscoree.dll` 不加载）。
   - `ir_dp100_bridge.dll` 通过 `Dp100SampleGate`（`epoch` + `waiting` 门控）与 `Dp100Receiver` 托管 `Monitor` 锁隔离超时后迟到的异步事件回调，并在关闭前先解绑 `ReceBasicInfoEvent` 再 `Detach()`，消除 UAF 竞态。
3. **双执行入口清晰分离与设备独占**
   - 原生 CLI（`ir_run_recipe.exe`）独立执行整份配方并按配方规则收尾；交互式工位（`dll_frame_use`）持有跨测点长连接。
   - 当前 App 的 Step4 通过 Station 执行只读 Case A，汇总字段为 `case_a_station`。原生 CLI 由 SDK 独立交付，App 的当前执行路径无需该可执行文件。
   - 原生 CLI 与 Python 工位 GUI 实机验收需分时运行，交接前释放设备；运行 `dll_frame_use` 前需先在原 `FPA测试上位机-v1.1.3` 释放 `COM5` 和 `FX3`。
4. **安全上下电顺序与保电重测红线**
   - **保电重测**：连续测点/重测期间电源关断命令计数增量必须为 `0`。
   - **主动双路切电**：严格遵循「**关断**：先释放 `COM5` / `FX3` → 关 `detector_power` → 关 `cooler_power`；**上电**：先开 `cooler_power` 并核对 → 开 `detector_power` → 等待 `detector_boot_wait_sec = 4 s` → 执行完整初始化」。
   - **唯一收尾与不盲试**：尝试目录在预检前创建并保证 `finally` 写诊断 `result.json`；写寄存器失败产生 `write_uncertain` 时停止后续自动写入并等待人工确认（GUI 可通过 `acknowledge_uncertain=True` 在不断电下恢复）。
5. **数值口径兼容红线**
   - `temporal_noise` 输出 `temporal_noise_dn` 固定采用逐像元**样本标准差**（`sample_std = 1`，分母 `N - 1`）；GB/GJB 噪声图 `vn` 采用**总体标准差**（`sample_std = 0`，分母 `N`），二者通过独立指标名区分，不得静默篡改。
   - `valid_bits` 不得自动推导 `digital_full`、ADC 满量程或探测器饱和点；`valid_bits > 16` 时 GB/GJB 指标预检拒绝执行。
   - `IR_analysis` 与 NumPy 复算精度基线：`TC002A (640×512, 100 帧)` 最大误差 `6.86e-13 DN`；`S07-H1A (1280×1024, 1000 帧)` 最大误差 `2.08e-11 DN`。

---

## 5. 本机在环硬件（HIL）拓扑与实测基线

### 在环硬件清单（当前办公点台架）

| 业务角色 / 器件 | 物理连接 / 标识 | 协议与基线参数 |
|---|---|---|
| **探测器（TC002A）串口** | `COM5`（CP210x，`115200`） | `IR_DETECTOR_SERIAL (7)` `0xCC` 协议；6 步 25 条命令（`voltage / clock / config / timing / sample / phase`），配置来源 `FPA测试上位机-v1.1.3/config/detector_profiles/current_detector.jsonc`，`detector_boot_wait_sec = 4` |
| **采图卡（FX3）** | `USB\VID_04B4&PID_00F9`（DirectShow `FX3`） | `640×512` U16 RAW16，过渡弃帧 `discard = 12`（有效消除同值帧） |
| **`detector_power`（DP100）** | USB HID `2E3C:AF01`，SN `1427A905` | `IR_EXTERNAL_POWER` → `ir_dp100_bridge.dll` → `ATK-DP100DLL(x64).dll`（.NET 4.0 x64）；声明能力 `READ \| OUTPUT`，额定 `12.00 V / 2.000 A` |
| **`cooler_power`（UDP6730）** | `COM6`（PL2303GT，`9600`），SN `AWP7325240003` | `IR_UDP6730` 原生串口 SCPI；声明能力 `READ \| OUTPUT`，额定 `12.00 V / 2.000 A` |
| **万用表（DMM6500）** | `USB0::0x05E6::0x6500::04642754::INSTR` | `IR_DMM6500` NI-VISA 二极管档电压读取（稳态约 `0.962 V`） |
| **黑体（未接实机）** | TCP 模拟器 `dll_frame/simulators/ir_sim_devices.py`（DOC058 TCP） | 仅用于验证通信、失稳故障注入与连续稳定窗口顺序；归档报告显式标明模拟来源 |

### 实机 HIL 验收实证（`runs/hil_step4_20261127-141809/hil_summary.json`，总耗时 `57.5 s`）

> 注：该次完整 10×100 HIL 运行于代码审查修复前的 `bf22202-dirty` / `07f78fa-dirty` 基线；后续审查修复完成后在 `1c5c7a3` / `a99d75f` 基线上已补跑全套 Release CTest、单测与实机只读 `--probe-live`。

- **Case A（原生 CLI 与能力拦截，只读）**：`ir_run_recipe.exe` 对不支持 `power_set` 的 DP100 / UDP6730 均在静态预检返回 `status=10 (IR_UNSUPPORTED)`；`--run` 只做 `power_read`/`dmm_read`/`capture`（**不**下发 `power_output`/`power_set`，前后产品电源状态不变）并返回 `cleanup_status = IR_OK`。产品上下电只经受控 `Station`（Case B）。通用 native 电源写验收改在开发构建下用 `plugins/ir_test_power_driver.dll` 纯模拟进行。
- **Case B1（双路主动上下电恢复）**：严格按顺序完成关断 → 上电 → 等待 4 s → 初始化恢复全 ACK。
- **Case B2（模拟黑体失稳与重达稳顺序）**：注入失稳触发 `IR_WaitBlackbodyStable (7)` 超时；恢复达稳后实测首帧采集时间戳（`74845921000000 ns`）严格晚于稳定窗口完成时刻（`74845625000000 ns`，间隔 ~`296 ms`）。
- **Case B3（10 批 × 100 帧实采与保电重测）**：
  - 测点序列：`B01_A_1000us` → `B02_B_5000us` → `B03_A_retest_1000us` → `B04..B10_B_5000us`；
  - 交付结果：**`10/10` 批次、`1000` 帧有效交付**（共 `655,360,000 B` = `625 MiB` RAW16），`reused_pixel_buffer_count = 1`；
  - 实测统计：`1000 µs` 均值 `~59548 DN`、时域噪声 `~9.65 DN`；`5000 µs` 均值 `~55561 DN`、时域噪声 `~11.38 DN`；
  - 保电约束：期间 `power_off_commands_delta_during_b3` 为 `{'detector_power': 0, 'cooler_power': 0}`。
- **Case B4（收尾初态恢复）**：`restore_errors: []`；终态回读 DP100 `11.997 V / 0.369 A (ON)`、UDP6730 `12.000 V / 0.226 A (ON)`、DMM `0.9620651 V`。

### 审查修复后的最新回归基线（`1c5c7a3` / `a99d75f`）

- **`dll_frame` Windows Release 验收**（`verify_windows.ps1 -Configuration Release`）：**`21/21` CTest**（含新增 `ir_test_power_driver`）、`dumpbin` 导出与依赖、版本元数据、打包卫生、中文空格路径解压冒烟全部通过。
- **`dp100_bridge` 门禁与实机只读探测**：`--check-no-clr`、`--test-gate`、`--test-validate` 与实机只读 `--probe-live`（`ATK-DP100 1427A905 V1.1`，`11.998 V / 0.313 A`）全部通过。
- **`dll_frame_use` 回归**：`15/15` 单元测试与 `app.py --smoke` 全部通过。

---

## 6. 工具链、构建与常用验证命令速查

### 本机工具链
- **编译器与构建**：Visual Studio Community 2026（`C:\Program Files\Microsoft Visual Studio\18\Community`，MSVC `14.52.37025`，含 x64 C++/CLI 与内置 `cmake` / `ninja`）、`.NET Framework v4.0–v4.8` Reference Assemblies。
- **Python 环境**：`D:\CS\py\.venv_3_12\Scripts\python.exe`（含 PySide6、NumPy）。

### 常用命令

```powershell
# 1. dll_frame: Windows Debug 构建与 CTest
cmake --preset windows
cmake --build --preset windows
ctest --preset windows --output-on-failure

# 2. dll_frame: Windows Release 全量验收与打包卫生校验
powershell -NoProfile -ExecutionPolicy Bypass -File .\tools\verify_windows.ps1 -Configuration Release -PythonExe "D:\CS\py\.venv_3_12\Scripts\python.exe" -RequireClean

# 3. dll_frame_use: 构建 DP100 C++/CLI 桥接 DLL 与执行门禁（需在 dll_frame_use 根目录执行）
powershell -NoProfile -ExecutionPolicy Bypass -File .\drivers\dp100_bridge\build_dp100_bridge.ps1
.\drivers\dp100_bridge\build-release\dp100_native_probe.exe --check-no-clr --sdk-station (Resolve-Path -LiteralPath '..\dll_frame\实验\build-release\bin\IR_station.dll').Path
.\drivers\dp100_bridge\build-release\dp100_native_probe.exe --test-gate
.\drivers\dp100_bridge\build-release\dp100_native_probe.exe --test-validate .\drivers\dp100_bridge\build-release\ir_dp100_bridge.dll
.\drivers\dp100_bridge\build-release\dp100_native_probe.exe --probe-live .\drivers\dp100_bridge\build-release\ir_dp100_bridge.dll --dll "D:/Download/Compressed/【正点原子】DP100数控电源/2，上位机/ATK-DP100DLL(x64).dll" --serial 1427A905 --timeout-ms 1500

# 4. dll_frame_use: 工位单元测试、无界面冒烟、GUI 启动与全量 HIL 验收
& D:\CS\py\.venv_3_12\Scripts\python.exe -m unittest discover -s python/station -v
& D:\CS\py\.venv_3_12\Scripts\python.exe python/station/app.py --smoke
& D:\CS\py\.venv_3_12\Scripts\python.exe python/station/app.py
& D:\CS\py\.venv_3_12\Scripts\python.exe python/station/hil_accept_step4.py
```

---

## 7. 未闭环项与已知边界（面向下一步交接）

1. **远端仓库同步**：`dll_frame`（`feat/plugin-arch` @ `1c5c7a3`，ahead 2）与 `dll_frame_use`（`main` @ `a99d75f`，ahead 1）目前仅提交到本地，尚未推送远端。
2. **最新提交的全量 HIL 复跑**：审查修复并提交（`1c5c7a3` / `a99d75f`）后，已执行全部 CTest、单测与实机只读 `--probe-live`，尚未在该提交上重跑一遍完整的 `hil_accept_step4.py`（10×100 + 双路切电）。
3. **尚未实机验收的硬件与平台**：
   - 实验室真实黑体（DCN1000 / PCN7-LT）；
   - 实验室 IT6332A 单机双通道实机共享会话；
   - Linux x86_64 实机编译、V4L2 采集与串口联调；
   - PCIe-1433 NI-IMAQ（当前预留枚举，返回 `IR_UNSUPPORTED`）。
4. **待按需迁移的上层产线能力**：对比 `optmeas-usb` 与 `二类生产测试程序流程.xlsx`，`phase_scan`、`rms_scan`、`gpol_scan`、`power_consumption_test` 以及 5 小时温漂逐点归档等产线专属流程，目前尚未全部迁移至 `dll_frame_use`（规划原则仍为：通用采集/分析/仪器控制走 `dll_frame` C ABI，产品特定寻优与试验编排留在 `dll_frame_use`）。

---

## 8. 下一步「可交接开发文档」建议目录结构

基于本文档基线，下一阶段可直接生成面向接手研发与测试工程师的正式交接手册，建议包含以下章节：
1. **系统架构与双仓职责分工**（`dll_frame` C ABI vs `dll_frame_use` 工位/外部驱动 vs 原 `optmeas-usb` 能力对照）
2. **开发环境搭建与编译发布手册**（VS 2026、C++/CLI、Python venv、Release 打包与卫生红线）
3. **硬件接线、配置与双层绑定指南**（`station.json` 办公点 DP100 模板 vs 实验室 IT6332A/UDP6730 模板、`current_detector.jsonc` 复用说明）
4. **二次开发与扩展指南**（如何新增电源/黑体协议、外部电源驱动 DLL、外部算子插件、PySide6 工位测点流程）
5. **实机调试、安全操作规程与故障排查**（原上位机释放 `COM5`/`FX3`、上下电顺序、常见错误码与 `result.json` 诊断）
6. **回归验证与交付验收清单**（CTest、单测、桥接门禁、HIL 10×100 验收步骤）
