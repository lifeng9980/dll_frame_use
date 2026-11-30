# IR SDK 与红外探测器工位可交接开发文档

> **文档基线**：`2026-11-27` · **适用对象**：接手本项目的 C++ SDK 研发、Python 工位开发与测试/HIL 联调工程师
> **仓库基线**：`dll_frame`（`feat/plugin-arch` @ `1c5c7a3`） · `dll_frame_use`（`main` @ `088d867`） · `optmeas-usb`（`2967a4e` / `FPA测试上位机-v1.1.3`）
> **前置背景文档**：跨仓拓扑、开源框架参考（`fw_ref`）与项目演进历史见 [CROSS_REPO_CONTEXT.md](CROSS_REPO_CONTEXT.md)。
>
> **隔离红线**：本手册属于内部跨仓工程交接文档，仅存于 `dll_frame_use/docs/`。**严禁**将本文件或跨仓关联路径（`optmeas-usb`、`D:\`、`C:\Users\`、`feat/plugin-arch` 等）带入 `dll_frame` 仓库或其客户交付包。

---

## 目录

- [第 1 章：系统架构与双仓调用链](#第-1-章系统架构与双仓调用链)
- [第 2 章：SDK 与外部驱动二次开发扩展指南](#第-2-章sdk-与外部驱动二次开发扩展指南)
- [第 3 章：工位配置与双层绑定实战指南](#第-3-章工位配置与双层绑定实战指南)
- [第 4 章：工位状态机、容错策略与 `optmeas-usb` 业务迁移指南](#第-4-章工位状态机容错策略与-optmeas-usb-业务迁移指南)
- [第 5 章：开发环境搭建与构建部署手册](#第-5-章开发环境搭建与构建部署手册)
- [第 6 章：实机联调 SOP、安全操作规程与故障排查表](#第-6-章实机联调-sop安全操作规程与故障排查表)
- [第 7 章：回归验证与交接验收 Checklist](#第-7-章回归验证与交接验收-checklist)

---

# 第 1 章：系统架构与双仓调用链

## 1.1 `dll_frame` 六层单向依赖架构

`dll_frame`（IR SDK，C++20）采用**纯 C ABI 双动态库架构**（`IR_analysis.dll` + `IR_station.dll`，Linux 对应 `libIR_analysis.so` + `libIR_station.so`），零 Qt、零 OpenCV、零第三方运行时 DLL（`Asio 1.36.0` 与 `nlohmann/json 3.12.0` 仅作私有编译期头依赖，严禁进入 `include/`）。

```text
  L5 绑定与工具    examples/ · simulators/ · tools/          (仅调用 L0 纯 C ABI)
        ▼
  L4 插件适配实现  station/plugins/                          (PluginMetricProvider；仅由组合根 recipe_json.cpp 注入)
        ▼
  L3 流程抽象编排  station/procedures/                       (依赖 L0、L1、L2 与 ExternalMetricResolver)
        ▼
  L2 硬件与采集    station/instruments/ | station/acquisition/ (互不依赖；同层驱动/后端严禁互调)
        ▼
  L1 纯数学计算    analysis/ (IR_analysis)                   (仅依赖 L0，零硬件/串口/文件 IO)
        ▼
  L0 公共纯 C ABI  include/ (IR_status.h ← IR_types.h ← IR_plugin_abi.h / IR_station.h ← [IR_device.h ← IR_power_driver_abi.h | IR_recipe.h])
```

**分层红线（见 `dll_frame/AGENTS.md`）**：
1. `analysis/` 严禁引用 `station/` 任何头文件；`include/` 严禁包含 `shared/`、`station/` 或 `third_party/`。
2. `station/instruments/` 与 `station/acquisition/` 保持扁平，严禁互调或反向依赖 `procedures/`、`plugins/`。
3. `station/procedures/` 严禁直接包含 `station/plugins/`（仅组合根 `recipe_json.cpp` 可注入 `PluginMetricProvider`）。
4. 不为单个仪器或内置算子拆微库；唯一允许的独立动态库边界是外部算子插件（`IR_plugin_abi.h`）与外部电源驱动（`IR_power_driver_abi.h`）。

## 1.2 L5 → L0 源码调用链追踪

### 原生配方执行链路（CLI / 客户应用）
```text
examples/ir_recipe_cli.cpp
  └─ include/IR_recipe.h (IR_CheckRecipeJson / IR_RunRecipeJson)
       └─ station/procedures/recipe_json.cpp          [组合根：注入 PluginMetricProvider]
            ├─ station/procedures/recipe_parse.cpp    [静态解析与能力/通道预检，不打开硬件]
            ├─ station/procedures/recipe_instruments.cpp + recipe_runner.cpp
            │    ├─ station/instruments/device_api.cpp + power_drivers.cpp  [设备打开/分派/安全收尾]
            │    └─ station/acquisition/frame_source + frame_queue          [DirectShow / V4L2 / RAW 回放]
            └─ station/procedures/recipe_metrics.cpp + metrics_{basic,standard}.cpp
                 └─ analysis/*.cpp (IR_analysis.dll) / station/plugins/plugin_runtime.cpp
```

### 工位交互式调用链路（`dll_frame_use`）
```text
python/station/app.py（薄向后兼容壳：re-export station_core + gui）
  └─ python/station/gui.py（L3.5 薄 PySide6 壳：预览/曲线/手动控制/目的入口/人工复核面板）
       ├─ python/station/purposes/（L4 二类测试目的 + RestartPoint 重测契约 + 人工判定写回）
       └─ python/station/station_core.py（L3 零 Qt 核心：安全状态机/采集归属/attempt 归档）
            ├─ python/station/powers.py (PowerRoleBinding + PowerObservation)
            ├─ python/station/detector_adapter.py（L2 特性描述符驱动的探测器编码器）
            │    └─ config/features/{tc002a,s07_h1a}.jsonc（GenICam-lite 描述符 + detector_encoding）
            └─ python/station/bench.py（L1 台架工作流；寄存器协议已委托 detector_adapter）
                 └─ python/station/sdk_binding.py（re-export 官方 irsdk 绑定 + 追溯字段）
                      ├─ IR_OpenDevice(IR_DETECTOR_SERIAL=7)  ──→ COM5 探测器 0xCC 协议
                      ├─ IR_OpenDevice(IR_DMM6500=6)          ──→ NI-VISA USBTMC 万用表
                      ├─ IR_OpenDevice(IR_UDP6730=9)          ──→ COM6 原生串口 SCPI 电源
                      ├─ IR_OpenDevice(IR_EXTERNAL_POWER=10)  ──→ ir_dp100_bridge.dll (C++/CLI) ──→ ATK-DP100DLL(x64).dll ──→ DP100 HID
                      ├─ IR_OpenFrames / IR_ReadFrames        ──→ FX3 DirectShow (640×512 U16 RAW16)
                      ├─ IR_GetCaptureStats                   ──→ FrameQueue 计数/丢帧/估算 fps
                      └─ IR_FrameStatistics / IR_BuildTwoPointNucF64 / IR_ApplyAffineMapF64
                         / IR_FlickerDetect / IR_Noise3DBuildCalibDn ──→ IR_analysis.dll
```

**`dll_frame_use` 四层职责划分（严禁跨层回写）**：

| 层 | 模块 | 职责 | 禁止事项 |
|---|---|---|---|
| L1 | `sdk_binding.py` + `bench.py` | 官方 `irsdk` 绑定 re-export（零重复 ABI 声明与签名表）、设备句柄/批次缓存、采集批次 | 不含业务判定、不含 GUI、不含寄存器换算公式 |
| L2 | `detector_adapter.py` + `config/features/*.jsonc` | 面阵特性描述符（寄存器码/DAC/位域/时序帧宽/响应极性）驱动的线协议编码 | 不打开设备、不写 IO、不依赖 Qt |
| L3 | `station_core.py` | 安全锁、单线程采集归属、上下电依赖链、`run()` 状态机、`write_uncertain` 恢复守卫、追溯字段落盘 | **严禁 import PySide6/Qt** |
| L3.5 | `gui.py` | 预览/曲线/手动控制/目的入口/人工复核面板（仅挂接，不持状态机） | 不直接调用 IR_* C ABI |
| L4 | `purposes/` | 13 条二类测试目的、`RestartPoint` 重测契约、`record_manual_review` 人工判定写回 | 不改写 `station_core` 状态机语义 |

> `app.py` 仅做向后兼容 re-export（`app.Station is station_core.Station`、`app.Window is gui.Window`），因此旧脚本、`test_app.py`、`test_phase1.py` 无需修改；需要零 Qt 的 CLI/目的/测试请直接 import `station_core` 或 `purposes.common`。

## 1.3 `ir_dp100_bridge.dll` 如何将 .NET CLR 隔离在核心双库之外

正点原子 DP100 的厂商库 `ATK-DP100DLL(x64).dll` 为 `.NET Framework 4.0 x64` 托管程序集。若直接接入 `IR_station.dll`，会令所有纯 C++/SCPI 工位被迫依赖 CLR。本项目通过三层隔离彻底规避污染：

1. **进程级按需动态加载（`dll_frame/station/instruments/power_drivers.cpp`）**：
   - 仅当配置 `kind == IR_EXTERNAL_POWER (10)` 且给出 `driver_path` 时，`loadExternalDriver()` 才加载外部 DLL（Windows 上绝对路径用 `LoadLibraryExW(..., LOAD_LIBRARY_SEARCH_DLL_LOAD_DIR | LOAD_LIBRARY_SEARCH_DEFAULT_DIRS)`，相对路径用 `LoadLibraryW`；Linux 用 `dlopen(..., RTLD_NOW | RTLD_LOCAL)`），并按规范化路径缓存于进程级 `externalDrivers`。
   - 未配置外部电源的纯 SCPI 宿主永不装载 `ir_dp100_bridge.dll`；在门禁验证中，原生探测进程加载指定 `IR_station.dll` 后未检测到 `clr.dll` / `mscoree.dll`（注：`--check-no-clr` 门禁本身未实际打开 SCPI 设备）。
2. **混合模式桥接分层（`dll_frame_use/drivers/dp100_bridge/`）**：
   - `dp100_bridge_c.cpp`（纯原生 `/std:c++20 /EHsc`）：用自带 `dp100_json.h`（严格 RFC 8259 解析/序列化，零外部头文件、零 `third_party/nlohmann_json`）解析 `driver_config` JSON（`dll_path`、`serial`、`timeout_ms`）、导出 `ir_power_driver_query` 与全部纯 C 回调。该头文件对字符串内的原始非 ASCII 字节做严格 UTF-8 校验（拒绝过长编码、UTF-8 代理对、截断序列、`F5..FF`），整数按 `uint64_t` 累加覆盖完整 `int64_t` 范围（含 `INT64_MIN`），嵌套深度上限 `kMaxDepth = 64`；`parseConfig` 不再 `noexcept`，由 `guardFailures` 在 catch 内零分配地把 `std::bad_alloc` 转为固定文案的 `IR_COMPUTATION_FAILED`，向调用方零异常泄漏。
   - `dp100_bridge_clr.cpp`（托管混合模式 `/clr /EHa`）：通过反射 `Assembly::LoadFrom(managedDllPath)` 加载 `ATK_DP100DLL.ATKDP100API`，校验型号含 `DP100` 且序列号匹配，并通过 `msclr::gcroot` 持有托管对象。
3. **迟到异步回调隔离与托管锁防 UAF**：
   - **回调门控（`dp100_sample_gate.h` — `Dp100SampleGate`）**：基于 Win32 `CRITICAL_SECTION` + `CONDITION_VARIABLE` 维护单调 `epoch_` 与 `waiting_` 标志。门控关闭期间到达的回调会被丢弃；`wait()` 超时后立即置 `waiting_ = false` 并递增 `epoch_`。注意 `deliver()` 无请求标识且不比对 `epoch_`，下一次 `beginWait()` 之后到达的旧回调仍可能被接收；`--test-gate` 覆盖的是门控关闭期间的迟到回调。
   - **托管锁（`dp100_bridge_clr.cpp` — `Dp100Receiver`）**：`OnBasicInfo()` 与 `Detach()` 共享同一托管对象锁（`System::Threading::Monitor::Enter/Exit`）。正常路径先尝试解绑 `ReceBasicInfoEvent = nullptr`，再调用 `rx->Detach()`（锁内将 `gate_ = nullptr`），随后关闭连接并释放会话；`Detach()` 返回后回调无法再访问 `gate_`（注：若反射解绑抛异常，当前实现可能跳过 `Detach()` 仍继续释放会话）。

---

# 第 2 章：SDK 与外部驱动二次开发扩展指南

## 2.1 新增内置仪器协议（`dll_frame`）

适用场景：开放协议（TCP / 串口 SCPI、Modbus RTU 等），无闭源运行库依赖，需跨 Windows/Linux 编译。

1. 在 `include/IR_device.h` 的 `IRDeviceKind` 枚举追加新设备编号（当前已用 `2..10`：`IR_PCN7LT=2`、`IR_DCN1000=3`、`IR_IT6332A=4`、`IR_OVEN_GWS_STEN=5`、`IR_DMM6500=6`、`IR_DETECTOR_SERIAL=7`、`IR_COOLER_MODBUS=8`、`IR_UDP6730=9`、`IR_EXTERNAL_POWER=10`）。
2. 在扁平目录 `station/instruments/` 中实现驱动类（声明并入 `drivers.h`），复用 `asio_link.cpp` 做超时与有限重连；若为电源类设备，继承统一基类 `PowerSupply` 并声明 `capabilities()` 与 `[minChannel, maxChannel]`。
3. 在 `station/instruments/device_config.h` 与 `device_api.cpp` 注册配置解析、端点去重键与句柄分派。
4. 若需在 `schemav` JSON 配方中使用，同步更新 `station/procedures/recipe_config.h`、`recipe_parse.cpp`（按能力与通道预检，勿硬编码型号）。
5. 在 `sdk_tests/` 与 `CMakeLists.txt` 归口补充 CTest 回归（严禁按单函数新增独立可执行目标）。

## 2.2 开发并加载外部电源驱动 DLL（`IR_power_driver_abi.h`）

适用场景：厂商专有 SDK、USB HID 或含托管/闭源运行库依赖的电源设备。

### 核心纯 C ABI 契约（`dll_frame/include/IR_power_driver_abi.h`）
- **版本与导出符号**：`IR_POWER_DRIVER_ABI_VERSION = 1u`，必须导出 `extern "C" IR_POWER_DRIVER_EXPORT int32_t ir_power_driver_query(const IRPowerDriverDescriptor **out_desc, char *err, int32_t err_bytes)`。
- **能力位（`IRPowerCapabilities`）**：
  - `IR_POWER_CAP_READ = 1u << 0`（支持读取，要求 `read != NULL`）
  - `IR_POWER_CAP_OUTPUT = 1u << 1`（支持开关输出并回读，要求 `set_output != NULL`）
  - `IR_POWER_CAP_SET = 1u << 2`（支持修改电压/限流并回读，要求 `set_channel != NULL`）
- **描述符结构（`IRPowerDriverDescriptor`）**：
  - 必填元信息：`abi_version`（必须为 `1`）、`struct_size`（`>= sizeof(IRPowerDriverDescriptor)`）、非空 `driver_id`、`capabilities` 至少置一个宿主已知位（`IR_POWER_CAP_READ` / `IR_POWER_CAP_OUTPUT` / `IR_POWER_CAP_SET`）、`min_channel >= 1`、`max_channel >= min_channel`。
  - 必填回调：`validate_config`（静态预检，**严禁打开硬件或改变输出**）、`open`（返回驱动自有 `IRPowerDriverHandle` 与设备身份 `identity_utf8`）、`close`（释放私有句柄）。
  - 能力对应回调：声明某能力时对应回调必填（`read` / `set_output` / `set_channel`）；未声明能力的回调可置 `NULL`（宿主未强制其为空）。
- **宿主加载与安全规则（`power_drivers.cpp`）**：
  - 所有回调必须 `noexcept`、全捕获异常，状态码使用 `IRStatus`（`IR_OK=0`、`IR_UNSUPPORTED=10` 等），UTF-8 错误写入调用方 `err` 缓冲（宿主读取前会自动在末尾写 `'\0'`）。
  - 宿主调用 `inspectExternalPowerDriver()` 时仅做加载、描述符校验与 `validate_config()`，不打开设备；`ExternalPowerSupply::setPowerChannel()` 额外校验电压非负有限、限流正值有限。
  - `IR_OpenDevice(IR_EXTERNAL_POWER, config_json, &handle, ...)` 接受的 JSON 字段：`driver_path`（必填）、`driver_config`（必填对象）、`driver_id`（可选校验标识）。
  - 参考实现：`dll_frame_use/drivers/dp100_bridge/dp100_bridge_c.cpp`（实机驱动）与 `dll_frame/sdk_tests/plugins/mock_power_driver.cpp`（CTest 模拟驱动）。

## 2.3 开发外部算子插件（`IR_plugin_abi.h`）

适用场景：免重编 `IR_analysis` / `IR_station` 核心双库，在 `schemav` 配方中以 `plugin:<ns>.<name>` 扩展新指标。

- **版本与导出符号**：`IR_PLUGIN_ABI_VERSION = 2u`，必须导出 `ir_plugin_query(const IRMetricPlugin **out_list, uint32_t *out_count)`。
- **描述符 `IRMetricPlugin`**：声明 `abi_version`、`plugin_id`、`method_name`、`default_input_key` 与两个生命周期回调：
  - `prepare(const IRPrepareCallbacks *prep, const char *params_json, char *err, int32_t err_bytes)`：通过 `require_input_slot`、`bind_output_slot`、`declare_scalar_output` 声明槽位契约与标量输出；槽位类型涵盖 `IR_PLUGIN_SLOT_BATCH (1)`、`IR_PLUGIN_SLOT_DOUBLE_MAP (2)`、`IR_PLUGIN_SLOT_BYTE_MASK (3)`、`IR_PLUGIN_SLOT_DRIFT_CONTEXT (4)`。
  - `execute(const IRHostCallbacks *host, IRGeometry geometry, const char *params_json, char *err, int32_t err_bytes)`：先用 `has_slot()` 探测可选槽位，已绑定再调 `get_slot()`（就地零拷贝 `IRSlotView`），通过 `alloc_double_map` / `alloc_byte_mask` / `emit_scalar` 输出结果，可调用 `is_cancelled()` 响应取消。
- **跨 DLL 异常守卫**：C++ 插件必须包含 `include/IR_plugin_cxx.hpp` 并用 `ir_plugin_guard` 包裹 `extern "C"` 回调；宿主在进程级缓存已加载插件及辅助库，替换插件 DLL 后需重启进程。

## 2.4 数值口径、位宽与打包卫生红线

1. **标准差口径（严禁静默修改）**：
   - `dll_frame` JSON 配方指标 `temporal_noise`（`temporal_noise_dn`）：调用 `IR_FrameStatistics(..., sample_std = 1)`，输出逐像元**样本标准差（分母 `N - 1`）**的空间均值。
   - `dll_frame_use/python/station/bench.py`（`capture()` 调用 `IR_FrameStatistics(..., 0, ...)`）的 `temporal_noise_dn` 为逐像元**总体标准差（分母 `N`）**的空间均值；`dll_frame` 的 GB/GJB 评价接口接收调用方提供的 `vn_map`（推荐按总体标准差 `N` 计算）。
   - 新口径必须使用独立指标名或外部插件，不得覆盖已发布指标语义。
2. **高位宽与物理量模型**：
   - `IR_analysis` 通用算子支持 U16 / U32（`> 65535 DN`）；但 GB/GJB **配方指标**在 `valid_bits > 16` 或 U32 位宽未知时由预检阶段拒绝执行。**严禁**将 `valid_bits` 自动视作 `digital_full`、ADC 满量程或探测器饱和点。
   - 复算精度基准：`TC002A (640×512, 100 帧)` 与 NumPy 最大误差 `6.86e-13 DN`；`S07-H1A (1280×1024, 1000 帧)` 最大误差 `2.08e-11 DN`。
3. **`dll_frame/tools/package_sdk.py` 打包卫生约束**：
   - **必含客户文件（`REQUIRED_CUSTOMER_FILES`）**：`include/IR_types.h`、`include/IR_plugin_abi.h`、`include/IR_plugin_cxx.hpp`、`include/IR_power_driver_abi.h`、`SDK.md`、`docs/客户接入说明.md`。
   - **禁入客户包路径（`FORBIDDEN_PACKAGE_FILES`）**：按脚本显式列出的相对路径检查并拒绝内部文件和目录（如 `AGENTS.md`、`tools`、`sdk_tests`、`examples/data/{tc002a_640,s07_1280}`、`docs/研发与算法指南.md` 等）。
   - **禁含文本模式（`FORBIDDEN_PATTERNS`）与 Debug CRT 检查**：`FORBIDDEN_PATTERNS` 扫描指定扩展名文本（跳过 `third_party`），禁止个人盘符路径（`D:\`、`C:\Users\`、`H 盘`）、内部关联仓名（`optmeas-usb`、`oden_sln`）、内部分支名（`codex/`、`windows-iter`、`feat/plugin-arch`）与内部调试目录（`实验/build-debug` 等）；Windows 二进制的 Debug CRT 导入（`ucrtbased.dll` / `vcruntime*d.dll` 等）由独立的 `DEBUG_CRT_DLL_RE` 检查。

---

# 第 3 章：工位配置与双层绑定实战指南

## 3.1 设计思路

`dll_frame_use/station.json` 将「物理设备」与「业务角色」分为两层，使办公点与实验室台架共用同一套工位代码：

| 层 | 配置键 | 回答的问题 | 消费模块 |
|---|---|---|---|
| **物理设备层** | `power_devices` | 设备用什么驱动、怎样连接 | `bench.py` — `Bench.open_power_device()` |
| **业务角色层** | `power_roles` | 探测器供电、制冷机供电各用哪台设备的哪个通道及额定值 | `app.py` — `Station.supply()` 创建 `PowerRoleBinding` |

## 3.2 `power_devices` 字段

键名为自定义设备 ID（如 `dp100_main`），值为连接配置对象：

| 字段 | 必填 | 说明 |
|---|---|---|
| `driver` | 是 | 仅允许 `it6332a`、`udp6730`、`external-power`，经 `bench.py` 的 `POWER_DRIVER_KINDS` 映射为 SDK 枚举 `4`、`9`、`10`；未知值抛 `未知电源驱动`。 |
| `driver_path` | 仅 `external-power` | 外部电源驱动 DLL 路径（相对路径基于 `station.json` 所在目录解析）。 |
| `driver_id` | 可选，仅 `external-power` | 期望驱动类型（DP100 为 `dp100`），SDK 在打开设备前与驱动描述符比较。 |
| `driver_config` | 仅 `external-power` | 透传给外部驱动的配置对象；其中 `dll_path` 亦按相对路径解析，DP100 另含 `serial` 与 `timeout_ms`（整数 `[50, 60000]`，默认 `1500`）。 |
| 其余连接字段 | 视驱动而定 | 除 `driver` 外的所有键原样序列化为 JSON 传给 `IR_OpenDevice`（如 `port`、`baud_rate`、`timeout_ms` 或 `host`/`tcp_port`）。 |

关键特性：
- 同一 `device_id` 只打开一次，句柄缓存在 `Bench.power_handles[device_id]`；两个角色指向同一 `device_id` 不同通道时共享单一物理会话。
- `IT6332A` 支持通道 `1..3`；`UDP6730` 与 `DP100` 均仅支持通道 `1`。

设备别名用于配置引用和 BenchHub 租约，角色另行指定通道。显式配置 `driver_id: "dp100"` 时，App 在加载配置时检查 `driver_config.serial` 为非空可打印 ASCII（`0x21..0x7e`）。同一配置内，DP100 序列号大小写不同或使用不同桥接 DLL 路径，均按同一个端点判重。其他外部驱动负责校验各自的配置。

SDK 的驱动描述符确认驱动类型，DP100 桥接在设备打开时通过厂商接口核验物理序列号，并在同一加载实例内限制重复接入。独立配置、Hub 进程或桥接 DLL 副本之间的物理设备互斥尚无保证。

## 3.3 `power_roles` 字段与静态校验

`load_station()` 强制要求同时定义 `detector_power` 与 `cooler_power`：

| 字段 | 必填 | 说明 |
|---|---|---|
| `device` | 是 | 必须引用 `power_devices` 中已定义的设备 ID。 |
| `channel` | 是 | 整数且 `>= 1`（显式拒绝 `bool` 类型）。 |
| `label` | 否 | GUI 显示标签，缺省回退为 `<device> CH<n>` 或角色名。 |
| `expected_voltage_v` | 否 | 额定电压期望值，默认 `12.0`。 |
| `expected_current_a` | 否 | 额定限流期望值，默认 `2.0`。 |
| `stale_ms` | 否 | 读数新鲜期阈值，默认 `5000` ms。 |

`load_station()` 启动校验规则：
1. `power_devices` 非空且每项声明 `driver`；
2. `power_roles` 含 `detector_power`、`cooler_power` 且引用设备均存在；
3. 禁止两个角色绑定同一 `(device, channel)`，否则报 `电源物理通道重复绑定`；
4. `steps` 必须存在、非空、无重复且为 `STEPS`（`voltage / clock / config / timing / sample / phase`）子集。

`expected_*` 安全核对：`PowerRoleBinding.set_output(True)` 开输出前后，以及 `Station.run()` 带写入步骤的预检，都会调用 `expect_rating()`；若仪器面板设定值偏离超过 `±0.05 V` 或 `±0.02 A` 即拒绝执行。

## 3.4 路径与格式约定

- `sdk_dir`、`profile`、`output_dir`、`raw_source`、各设备的 `driver_path` 与 `driver_config.dll_path` 的相对路径均以 `station.json` 所在目录为基准；绝对路径原样保留。
- `station.json` 由标准库 `json.loads` 解析，**不可含注释与尾逗号**。
- 探测器配置文件由 `json5` 解析（支持 `//` 与 `/* */` 注释，设置 `allow_duplicate_keys=False`），要求 `schema_version == 1`。

## 3.5 示例 ①：办公点配置（DP100 + UDP6730，已实机验收）

```json
{
  "sdk_dir": "../dll_frame/实验/build-release/bin",
  "profile": "../../FPA测试上位机-v1.1.3/config/detector_profiles/current_detector.jsonc",
  "output_dir": "runs",
  "camera": "FX3",
  "detector_port": "COM5",
  "detector_baud": 115200,
  "detector_boot_wait_sec": 4,
  "visa_resource": "USB0::0x05E6::0x6500::04642754::INSTR",
  "power_devices": {
    "dp100_main": {
      "driver": "external-power",
      "driver_path": "drivers/dp100_bridge/build-release/ir_dp100_bridge.dll",
      "driver_id": "dp100",
      "driver_config": {
        "dll_path": "D:/Download/Compressed/【正点原子】DP100数控电源/2，上位机/ATK-DP100DLL(x64).dll",
        "serial": "1427A905",
        "timeout_ms": 1500
      }
    },
    "udp6730_main": {
      "driver": "udp6730",
      "port": "COM6",
      "baud_rate": 9600,
      "timeout_ms": 1500
    }
  },
  "power_roles": {
    "detector_power": {
      "device": "dp100_main",
      "channel": 1,
      "label": "DP100 · 探测器供电",
      "expected_voltage_v": 12.0,
      "expected_current_a": 2.0
    },
    "cooler_power": {
      "device": "udp6730_main",
      "channel": 1,
      "label": "UDP6730 · 制冷机供电",
      "expected_voltage_v": 12.0,
      "expected_current_a": 2.0
    }
  },
  "steps": ["voltage", "clock", "config", "timing", "sample", "phase"],
  "settings": {
    "clock_mhz": 10,
    "sample": 3,
    "phase_ns": 70,
    "integration_us": 5000,
    "frame_hz": 50,
    "empty_us": 15000,
    "frames": 8,
    "discard": 12
  }
}
```

## 3.6 示例 ②：实验室配置（IT6332A 单机双通道共享会话，待实机验收）

两个业务角色指向同一 `it6332a_main` 设备 ID 的 CH1 与 CH2，工位进程仅维护一条物理串口句柄（端口 `COM7` 与额定值为占位示例，部署前按现场仪器改写）：

```json
{
  "sdk_dir": "../dll_frame/实验/build-release/bin",
  "profile": "../../FPA测试上位机-v1.1.3/config/detector_profiles/current_detector.jsonc",
  "output_dir": "runs",
  "camera": "FX3",
  "detector_port": "COM5",
  "detector_baud": 115200,
  "detector_boot_wait_sec": 4,
  "visa_resource": "USB0::0x05E6::0x6500::04642754::INSTR",
  "power_devices": {
    "it6332a_main": {
      "driver": "it6332a",
      "port": "COM7",
      "baud_rate": 115200,
      "timeout_ms": 1200
    }
  },
  "power_roles": {
    "detector_power": {
      "device": "it6332a_main",
      "channel": 1,
      "label": "IT6332A CH1 · 探测器供电",
      "expected_voltage_v": 12.0,
      "expected_current_a": 2.0
    },
    "cooler_power": {
      "device": "it6332a_main",
      "channel": 2,
      "label": "IT6332A CH2 · 制冷机供电",
      "expected_voltage_v": 12.0,
      "expected_current_a": 2.0
    }
  },
  "steps": ["voltage", "clock", "config", "timing", "sample", "phase"],
  "settings": {
    "clock_mhz": 10,
    "sample": 3,
    "phase_ns": 70,
    "integration_us": 5000,
    "frame_hz": 50,
    "empty_us": 15000,
    "frames": 8,
    "discard": 12
  }
}
```

> **提示**：该双通道共享会话逻辑已由 `test_app.py` 单元测试验证（单次 Open / 双路读回 / 单次 Close），但**尚未在实验室真机 IT6332A 上实测**。首次上台架请先用 `app.py` 点击「刷新设备读数」核对两路设定，再做单次通断确认。

## 3.7 复用 `FPA测试上位机-v1.1.3` 的探测器配置（`current_detector.jsonc`）

- 默认 `profile` 指向 `../../FPA测试上位机-v1.1.3/config/detector_profiles/current_detector.jsonc`（当前为 TC002A；同目录另有 17 型号 `*_RECOMMEND.jsonc`）。
- 工位**只读**该文件，绝不写回；每次 `Station.run()` 解析后会将快照落盘至尝试目录的 `detector.json` 供追溯。
- `bench.py` 的 `commands()` 现为瘦兼容委托，真实编码由 `detector_adapter.DetectorAdapter` 根据 `config/features/<fpa>.jsonc` 执行，校验语义不变：
  - `voltage_config`：分组数量与寄存器码由描述符 `detector_encoding.voltage_groups` 决定（TC002A：`fine` 4 路、`normal` 4 路、`bias` 11 路），均为 `0–5 V` 有限数值；
  - `config_data`：`command` 必须等于描述符的 commit 命令（TC002A 为 `0x52`）、`byte_length` 为 `1..255`、`fields[].value` 仅含 `'0'/'1'`、长度等于 `bit_length` 且位区间不重叠（位序约定：`value` 首字符对应 `start_bit`，不反转）。
- 描述符缺口/漂移会 fail-fast：`detector_encoding` 缺失 `response_slope_sign`、`config_blob.command` 与 feature 绑定不一致、缺少 `clock_mhz/sample/phase_ns/integration_us/empty_us` 任一寄存器绑定，均在构建 `DetectorAdapter` 时抛错。
- 如需脱离原上位机目录独立部署，可复制所需 JSONC 到 `dll_frame_use` 内并在 `station.local.json` 修改 `profile` 路径。

---

# 第 4 章：工位状态机、容错策略与 `optmeas-usb` 业务迁移指南

## 4.1 `Station` 状态机

状态由 `station_core.py` 中 `Station.state` 维护（GUI 只读展示，不持状态机），初值为 `READY`：

| 状态 | 进入条件 | 退出条件 |
|---|---|---|
| `READY` | 初始化时；`run()` 的 `finally` 中若仍为 `RUNNING` 则恢复；`release_detector()` 若处于 `AWAITING_RETEST_DECISION` 则复位 | `run()` 开始时进入 `RUNNING` |
| `RUNNING` | `run()` 启动后置位 | 除步骤 `apply()` 写入失败外，其余所有退出均回到 `READY`（包括被 `write_uncertain` 拒绝或 `steps=[]`）；仅 `apply()` 失败转入 `AWAITING_RETEST_DECISION` |
| `AWAITING_RETEST_DECISION` | 某步骤 `bench().apply()` 抛异常，同时置 `write_uncertain = True` | 任意后续 `run()` 开始即离开该状态（先置 `RUNNING`，结束若未再次触发 `apply()` 失败则回到 `READY`），也可由 `release_detector()` 复位 |
| `TEARDOWN` | `close()` 开头 | `close()` 结束进入 `CLOSED` |
| `CLOSED` | `close()` 的 `finally`（即使句柄关闭报错也保证进入） | 终态 |

> **关键设计**：`AWAITING_RETEST_DECISION` 仅表示最近一次写入失败后的瞬时状态；判断能否续写与排查是否需要人工确认，一律以 `write_uncertain` 标志为准，不可仅凭 `station_state` 判断（被 `write_uncertain` 拒绝的那次 `result.json` 中 `station_state` 会回到 `"READY"`，但 `write_uncertain` 仍为 `true`）。GUI 的 `closeEvent` 若后台线程仍在运行，会置 `closing = True` 并等待任务完成后再安全退出。

## 4.2 `PowerObservation` 新鲜度语义与命令计数

每个 `PowerRoleBinding`（`powers.py`）持有一个 `PowerObservation`，吸收 EPICS「设定值与回读值分离 + 数据有效性」思想：

- **字段**：`stale_ms`（默认 `5000`）、`last_ok_utc`、`last_ok_mono`、`last_reading`、`last_error`、`valid_for_decision`。
- **三态 `status()`**：
  - `ok`：`valid_for_decision == True` 且距上次成功未超过 `stale_ms`；
  - `stale`：`valid_for_decision == True` 但超过 `stale_ms`；
  - `unknown`：`valid_for_decision == False` 或从未成功（`unknown` 优先于 `stale`）。
- **失败不抹历史**：`record_failure()` 保留 `last_reading` 与 `last_ok_utc`，仅将 `valid_for_decision` 置 `False`，确保诊断可回溯最后一次可信读数。
- **有界读回重试**：`Station.read_role_with_retry(role, max_retries=1)` 最多尝试 2 次，必须成功且 `is_fresh()` 才放行。
- **电源命令计数**：`power_on_commands` 在额定值预检通过、即将发 `set_output(True)` 时递增；`power_off_commands` 在 `set_output(False)` 发命令前递增。计数器写入 `result.json` 的 `power_commands`，作为保电重测期间「关断命令增量为 `0`」的机器判据。

## 4.3 `Station.run()` 执行顺序与容错策略

1. 递增 `attempt_counter`，**在所有预检前创建唯一尝试目录**并初始化 `report`（初始 `status = "error"`）。
2. 置 `state = "RUNNING"`，解析探测器配置，写 `detector.json` 并生成命令帧 `wire`。
3. 若 `wire` 非空（需要下发探测器命令）：检查 `write_uncertain` → 检查 RAW 回放只读限制 → 逐角色读电源并核对额定值与输出开启 → 等满 `detector_boot_wait_sec` → 设置 `pending_discard`。（若 `steps=[]`，即 `wire` 为空仅纯采图，则跳过本步，不执行电源预检与上电启动等待。）
4. 若传入 `blackbody_target`，调用 `stabilize_blackbody()` 等待黑体达稳并记录 `stabilized_mono_ns`。
5. 逐步调用 `apply()` 发送命令并记录 ACK（**写失败零自动重试**，立即置 `write_uncertain = True` 与 `state = "AWAITING_RETEST_DECISION"`）。
6. 采集批次帧（**读/采瞬态失败最多自动重试 `max_capture_retries = 1` 次**，重试前受保护地 `close_camera()` 后重开）。
7. 先落盘 `frames.raw`（`<u2` 小端）与 `frames.csv`，再按需读取 DMM6500 并计算统计量更新 `report`。
8. `finally` 阶段**总是**写出 `result.json`。

| `failure_category` | 触发原因 |
|---|---|
| `write_uncertain` | 进入写入前上次写入状态未知且未传入 `acknowledge_uncertain=True` |
| `raw_replay_readonly` | 配置了 `raw_source` 且未设 `allow_simulated_capture`，却请求下发命令 |
| `power_precheck` | 电源回读失败/陈旧、额定值超差或输出未开 |
| `blackbody_unstable` | 黑体等待稳定超时或失败 |
| `detector_write_uncertain` | 某步骤 `apply()` 下发命令失败 |
| `capture_failed` | 采集及重试用尽后仍失败 |
| `unexpected_error` | 其他异常（含探测器 JSONC 解析失败） |

## 4.4 `write_uncertain` 恢复路径

```text
apply() 写入失败
  └─ write_uncertain = True, state = AWAITING_RETEST_DECISION
     result.json 记录 write_uncertain=true, failure_category="detector_write_uncertain"

恢复路径 A（保电恢复，不切电）：
  └─ 人工确认后执行完整初始化：run(full_steps, acknowledge_uncertain=True)
     清空 applied、复位 write_uncertain=False 并重放全套步骤（GUI 仅在覆盖全部 config["steps"] 时弹出确认框）

恢复路径 B（主动切电恢复）：
  └─ 关断 detector_power（或遥测发现已断电）触发 release_detector()
     清空 applied / pending_discard / write_uncertain，释放 COM5 与 FX3，状态回 READY
```

> 仅采图（`steps=[]`）不触发写入检查，允许在 `write_uncertain` 下只做只读采图诊断。

## 4.5 尝试目录结构与 `result.json` 关键字段

每次尝试在 `output_dir` 下创建 `YYYYmmdd-HHMMSS-<8位uuid>` 目录：
- `result.json`：总是写入（`finally`）；
- `detector.json`：探测器 JSONC 解析成功后写入的配置快照；
- `frames.raw` / `frames.csv`：采集成功后落盘（`frames.csv` 表头：`frame_index, width, height, stride_bytes, pixel_format, bit_depth, endianness, sequence, timestamp_ns, time_origin, lost_frames`）。

`result.json` 核心字段：`run_id`、`point_id`、`attempt_index`、`started_utc`、`finished_utc`、`steps`、`settings`、`profile`、`detector`、`events`、`status`（`ok`/`error`）、`command_ok`、`failure_category`、`error`、`write_uncertain`、`power_telemetry`、`power_commands`、`power_observations`、`acknowledged_commands`、`station_state`、`blackbody`、`dmm_voltage_v`、`capture_started_mono_ns`、`valid_frames`、`metrics_available`、`shape`、`mean_dn`、`temporal_noise_dn`、`min_dn`、`max_dn`、`uniform_frame_indices`。

> **口径注意**：`dll_frame_use/python/station/bench.py` 中 `capture()` 调用 `IR_FrameStatistics(..., 0, ...)`，因此工位 `result.json` 中的 `temporal_noise_dn` 当前为**总体标准差（分母 `N`）**（与 `dll_frame_use/README.md` 一致），区别于 `dll_frame` 原生 JSON 配方 `temporal_noise` 的样本标准差（分母 `N - 1`）。跨系统比对数值时务必留意两者口径。

## 4.6 从 `optmeas-usb` 迁移产线业务指南

**分层铁律**：通用设备/采集/算法走 `dll_frame` 纯 C ABI；产品特定寻优、扫描循环与工单编排留在 `dll_frame_use`（如新增 `python/station/scans.py`），**严禁**将 `optmeas-usb` 专属流程或名称写入 `dll_frame`。

| 待迁移业务（当前未迁入） | `optmeas-usb` 参考目录 | `dll_frame_use` 推荐落地方案 | `dll_frame` 复用能力 |
|---|---|---|---|
| **相位扫描（`phase_scan`）** | `phase_scan/PhaseScan.cpp` | 外层循环修改 `settings["phase_ns"]` 调用 `Station.run(["phase"], ...)`，按 `point_id` 独立归档 | 已有 `IR_SetDetectorRegister`、`IR_FrameStatistics` |
| **噪声扫描（`rms_scan`）** | `rms_scan/RmsScan.cpp` | 外层扫描积分时间/采样点，以 `temporal_noise_dn` 为目标量在 Python 侧寻优 | 已有 |
| **Gpol 扫描（`gpol_scan`）** | `gpol_scan/GpolScan.cpp` | 在 `bench.py` 增加单路偏压覆盖入口或直接调用 `IR_SetDetectorGpol` | 已有 `IR_SetDetectorGpol` / `IR_SetDetectorRegister` |
| **5 小时温漂归档** | `autotest/` 与 `config/test_plan_fixed_condition_drift_*.json` | 首次稳定黑体后，按周期调用 `Station.run([])` 仅采图落盘，每次尝试独立目录；注意 `PowerObservation` 默认 5 s 陈旧，每次预检会自动重读 | 已有黑体与采集 |
| **功耗监测** | `power_consumption_test/` | 周期调用 `PowerRoleBinding.read()` 或 `Station.telemetry()` 记录 CSV | 已有 `IR_ReadPower` |

## 4.7 探测器特性描述符与多面阵支持（L2）

寄存器协议不再是 Python 常量，而是台架/面阵数据：

| 文件 | 说明 |
|---|---|
| `config/features/tc002a.jsonc` | TC002A：`valid_bits 16`、commit `0x52`/32 B、`response_slope_sign: -1`（实测 mean_dn 随积分时间增大而减小）、clock `0x65`、phase `35.84 ns/code`、timing 3 B 小端、DAC 换算 `(v-1.41)*204.8 / (v-1.488)*1e6/3906 / v*65535/5` |
| `config/features/s07_h1a.jsonc` | S07-H1A：1280×1024、commit `0x53`/16 B（填充值 1）、`response_slope_sign: +1`、clock `0x60`（divider 240）、sample `0x63`（0..63）、phase `0x67`（`20 ns/code`，无尾字节）、timing `0x54/0x55` 4 B |

- 描述符分两半：`features[]`（GenICam-lite 节点，`binding.transport=detector_cmd` 提供寄存器码与位域）与 `detector_encoding`（GenICam 无对应词汇的公式：DAC 换算、相位码刻度、时钟分频基、时序帧宽、响应极性）。两者由 `config_loader.load_feature_table()` 统一读取，`detector_adapter` 构建时做一致性校验。
- 新增面阵：复制一份 `.jsonc`、修改寄存器码/DAC/帧宽/`response_slope_sign` 即可，无需修改 Python；`detector_adapter.load_adapter("<stem>")` 自动解析。
- 扫描辅助函数 `purposes.common.find_integration_for_target(..., slope_sign="auto")`：`auto` 先探测端点（≤3 次采集）判定极性，再做正确方向的二分；显式传 `+1/-1` 时跳过探针。故正斜率模拟器与负斜率真实 TC002A 均能收敛。

## 4.8 `RestartPoint` 显式重测契约（L4）

失败后重测**不假定硬件可逆回退**：`purposes.common.RestartPoint` 声明重测入口的全部前置条件，`retest_purpose()` 在重新采集前逐项重放。

```python
point = common.RestartPoint(purpose_id="p01", step_name="capture", reason="RMS 超差重测",
                            blackbody_c=20.0, gpol_v=1.5, integration_us=1200, frame_hz=50,
                            require_power_cycle=True, notes="黑体+GPOL+timing 全部重写")
summary = common.retest_purpose(ctx, "p01", "室温测试", run_fn, point, retest_of="p01#7")
```

| 声明 | 行为 |
|---|---|
| `require_power_cycle=True` | 走严格上下电包装（`detector_power`→`cooler_power` 顺序、`detector_boot_wait_sec`、完整 6 步初始化），然后重放黑体/GPOL/timing |
| `require_power_cycle=False` | 保持当前供电（审计记 `reuse_power_state`），但仍释放探测器链路并重放完整初始化，不信任任何寄存器残留状态 |
| `blackbody_c` | `set_blackbody` → `wait_blackbody` 达稳（不达稳则拒绝采集） |
| `gpol_v` / `integration_us`+`frame_hz` | 重写 GPOL 与 timing（`integration_us` 与 `frame_hz` 必须成对声明） |

追溯：`summary.json` 与 `state.json` 均写入 `restart_point`、`retest_of`、`restart_applied`（`state.json` 额外维护 `restart_history` 与 `last_restart`），审计链追加 `retest_start` / `restart_blackbody_set` / `restart_blackbody_stable` / `restart_gpol` / `restart_timing` / `restart_preconditions`；即使目的本身报错，这两份追溯字段仍会落盘。

## 4.9 操作员人工判定写回

p01（室温）/p02（关断）需要目视与 RMS 人工复核：

- 函数：`purposes.common.record_manual_review(summary_path, decision=..., operator=..., note=None)`，`decision ∈ ("pass", "fail", "inconclusive")`。
- 写回：`summary.json` 的 `manual_review`（当前判定，含 `reviewed_utc`）与 `manual_review_history`（最多 50 条），原子替换写入（`.tmp` → `os.replace`）。
- 校验：非法 `decision`、空 `operator`、非字符串 `note` 一律在落盘前抛错；`summary.json` 不存在抛 `FileNotFoundError`。
- GUI：`gui.py` 右侧「人工判定复核」面板可选 `summary.json`、选择判定、填写操作员与说明，提交后异步写回并回显时间戳；「二类测试目的」面板可勾选/运行单条目的或套件（`live`/`hil` 目标需二次确认）。

## 4.10 黑体测量契约与 `live`/`hil`/`sim-fpa` 目标

**目标语义（无隐式仿真）**

| 目标 | 探测器/FX3/电源 | 黑体 | 记录 |
|---|---|---|---|
| `sim-fpa` | 虚拟台架（合成 RAW） | 虚拟 | `measurement_class=simulation` |
| `hil` | **真实** | 进程内 DOC058 仿真（显式 `--target hil`） | `measurement_class=hil`、`counts_as_live_measurement=false` |
| `live` | **真实** | 仅 `source=real` 或 `mode=manual`（人工确认） | `measurement_class=live` |

- 不带 `--target` 时默认 `sim-fpa`；`live` 在无真实/人工黑体时**不会**自动降级为仿真。
- `purposes.BLACKBODY_DEPENDENCY` 是目的依赖的唯一真相源：`required`（p01–p07、p09、p12）、`analysis`（**p08**、p10、p11）、`maintenance`（p13）。
- `common.purpose_preflight(ctx, purpose_id)` 在 `execute_purpose` 之前（即任何电源/串口/采集动作之前）执行：
  - `maintenance` 先判定：停机永远允许，即使黑体缺失或标记为 `simulated`/`replay`；p13 跳过非实时黑体设定，仍按先探测器后制冷机关断。
  - `live` + `source ∈ {simulated, replay}` 一律拒绝（配置显式标注为仿真的设备也不得参与正式测量）。
  - `live` + `analysis`：调用目的自身的 `preflight`（p10/p11）**现在**校验归档；通过则以 `offline_analysis` 复算（不上下电、不采集），失败直接拒绝，不先上下电再报错，也不静默现场补采。
- `--target hil` 时工位若已配置真实黑体，HIL 目标仍使用进程内仿真（不驱动真实黑体），并写入 HIL 记录；避免同一批产物语义含糊。
- `operating_point.npz` / `v1_frames_u16.npz` 的 `meta_json` 追加 `measurement_class`、`blackbody_source`，p10/p11 结果回填 `cache_measurement_class`，旧归档仍可读取（新增键不参与必填校验）。

## 4.11 执行所有权与硬件入口（APP-B）

**单一执行所有者（短锁预约，测量期间不持锁）**

| API | 语义 |
|---|---|
| `Station.begin_measurement(label)` | 短锁内登记 `token/thread/run_id/phase`；同线程可嵌套（depth），异线程立即 `RuntimeError`；`require_operable`/`enter_running` 供“直接调用只取排他、不改状态”使用 |
| `Station.enter_teardown(token)` | 进入安全收尾：保留所有权，拒止迟到停止请求 |
| `Station.end_measurement(token)` | 幂等释放（异常/取消的 `finally` 必走）；未解决的 `write_uncertain` 保持为 `AWAITING_RETEST_DECISION` |
| `Station.execution_state()` | 只读快照（run_id/thread/label/phase/depth），不改状态、不清 `write_uncertain` |
| `Station.request_stop()` | 在状态锁内把 `IR_RequestStop` 送达**当前**所有者，绝不关句柄；teardown 阶段或运行结束后返回 `False` |

- **直接公开调用自持排他**：`output` / `initialize_detector` / `set_gpol` / `apply_timing` / `capture_measurement` / `set_blackbody` 内部经 `_control_scope` 自动预约（无 owner 时新建、已有同线程 owner 时嵌套，`finally` 必释放）。因此 GUI 直调、`Station.preview`/`_safe_off` 与目的引擎走同一门禁，直接调用期间异线程写被拒、`request_stop` 可达；**不**改变状态机（`PAUSED` 下的安全断电语义不变）。
- `Station.run()` 也使用同一预约（`enter_running=True`，进出统一走 `end_measurement`），所以 `execution_state`/`request_stop` 能识别运行中的原生采集，异线程写被拒；`run()` 自己的 ACK/重试/报告路径未改。

- 写入口（电源输出、GPOL、timing、采集、黑体设定、句柄释放、`safe_shutdown`、`close`、`run`）统一经 `_require_control`：**先**做跨线程快速拒绝（不等 owner 释放），**再**在状态锁内复核。
- owner 豁免**只**覆盖它自己的 `RUNNING` 子操作；`HANDOFF_PENDING`/`TEARDOWN`/`PAUSED`/`CLOSED` 与角色隔离仍生效（`output` 保留 PAUSED 下的安全断电能力，`clear_write_uncertain` 保留 PAUSED 下的重测决策）。
- 读操作（`telemetry`/power/`read_dmm`/`read_blackbody`/`execution_state`）在 `RUNNING` 期间**任意线程**可用；原生采集调用在锁外执行，因此状态查询与取消不会被长采集阻塞（回归：`test_execution_state_and_stop_are_reachable_while_native_capture_blocks`）。
- `LiveProvider` 只调用当前 `Station` 接口（已删除 `getattr`/`bench()` 旁路）；测试替身必须实现同一接口，否则显式 `AttributeError`。
- `run_with_power_cycle` 与 `Station.run()` 共用电源预检 `Station.verify_power_on()`（模式感知的 ON 证据，不套用冷启动电流门槛），保电重测不再维护第三套判定。

**回放工位的预检**：`live`/`hil` 目标下配置了 `raw_source` 时，`purpose_preflight` 在**任何上下电/串口写之前**拒绝需硬件的目的（RAW 回放只提供离线采集/复算）；`maintenance`（p13 停机）与已判为 `offline_analysis` 的 p10/p11 不受影响。

**`write_uncertain` 的唯一豁免**：仅 `power_off_only=True`（p13 停机）可用 `check_write_uncertain=False` 进入有序安全关断；普通运行仍被 `write_uncertain` 在上下电前拒绝，且经核验的断电会按既有设计（`verified_power_off` 账本条目）清除该标志。

**取消与重试（owner 作用域）**：`IR_RequestStop` 只中止**当前**原生操作作用域，下一次 `IR_ReadFrames` 不会继承——因此 `request_stop()` 同时在 owner 记录上置 `stop_requested`，由 `Station.raise_if_cancelled()` 在以下边界消费：寄存器写入每一步之前、每次采集尝试（含重试）之前、**原生调用成功返回后**。取消（或 SDK 返回 `IR_CANCELLED`）**不**走 `close_camera` + 重试，而是归档 `status=cancelled` / `failure_category=cancelled`；普通瞬时取图失败仍按原策略重试一次。

**成功的线性化**：`Station.commit_measurement(token)` 在**同一个短锁**内完成「检查未消费的 stop → 置 `phase=teardown`」；它就在 `report.update(status="ok")` 之前调用。因此：（a）提交前被接受的 stop → 提交抛取消，绝不写 `ok`；（b）提交（或 `enter_teardown`）之后 `request_stop()` 返回 `False`，调用方不会拿到「已停止」却又能看到 ok 结果的歧义。`Station.run` 在归档之前的 `finally` 仍会幂等 `enter_teardown`，归档/收尾期间的 stop 一律拒收；cancel 标记随 owner 退场消亡，下一次运行不受影响。

**直接调用的成功承诺**：`_control_scope` 告知本次调用是否**创建了最外层 owner**。最外层直调（`capture_measurement`/`output`/初始化/GPOL/timing/黑体）在返回结果前经 `_finish_control(created, token)` → `commit_measurement`（同锁「检查 stop + 切 teardown」），因此“已接受 stop + 返帧/返值”不可能共存，提交后的 stop 返回 `False`；**嵌套在外层执行（Purpose/`run()`）里的调用绝不提交、绝不切外层 `phase`**，只消费 stop（后续外层续跑与外层 stop 仍有效）。

## 4.12 收尾与关断契约（APP-C 第一批）

**唯一的受控断电动作**：`Station.power_off_action(role, force=False, threshold=None)`

| 场景 | 行为 |
|---|---|
| 共享电源 + 本客户端持租约 | 按租约权限退役（`release_role_leases(..., handoff_to="software")`），由 Hub 执行并核验物理断电；本机**不得**越过租约自行写 |
| 共享电源 + 无租约 | `output(False)` → 严格断电谓词核验（可选阈值）→ 不通过则保留状态并返回未证实证据 |
| 独立电源 | `output(False)` + 严格核验（由 `_safe_off` 的重试/阈值循环收口） |
| `cooler_power` | **先** `_require_detector_power_off_for_cooler_off()`（enabled=False + 残余电流或新鲜人工确认）；未证实 / 读回失败 / 隔离 → 抱错且制冷机保持上电，**不**走 attach/manual 旁路 |

- 目的层的 `common._safe_off` 仍保留审计链（`read_before_off` / `safe_off_cmd` / `safe_off`）、残余电流阈值与重试，但实际的 OFF/租约动作统一走上述动作；`Station.safe_shutdown()` 也调用同一动作，因此 GUI 手动收尾与目的收尾是**同一条路径**。
- **对称 ON 门禁**：`output("detector_power", True)` 前必须能证明制冷机可信 ON（managed/attach 回读，或新鲜的人工确认），否则不写探测器轨。
- **同次收尾的探测器失败必须阻断制冷机**：`Station.safe_shutdown()` 内只要 detector 阶段报错（写入失败 / OFF 未证实 / 租约退役结果未知），本次收尾即**不再尝试** cooler（无 release、无 OFF），把 `blocked_by_detector_power: …` 记入 `skipped` 与错误列表并保留 cooler 租约；仅其余独立角色继续 best-effort。Purpose 层的 `run_with_power_cycle` 早已用 `cleanup_error is None` 门禁 + `safe_off_blocked` 审计实现同一语义，无需改动。
- **双共享租约故障注入（真实 BenchHub）**：`test_phase1.Phase1.test_dual_shared_shutdown_orders_detector_then_cooler_with_lease_retirement` 与同组 4 例用真实 `BenchHub` + `HubInstrumentPort` + 模拟仪表验证：探测器 OFF 成功且读回确认 → 探测器租约按权限退役 → 再关制冷机（仪器级 OFF 与租约退役**双顺序**均有断言）；探测器读回失败、租约丢失、release 阶段失败一律**不关制冷机**、保留制冷机租约可恢复，并可从异常定位。本地未经验证的 OFF 现在会直接抛错（不再返回“疑似成功”证据）。
- **Purpose 的成功承诺**：`run_with_power_cycle` 在 `body()` 返回后、归档 `ok` 前调用 `ctx.commit_measurement()`；已接受的 stop → 抛取消（仍执行有序关断、`cleanup_error=None`、summary `status=cancelled`），已承诺后的 stop → `False`。保电重测（`require_power_cycle=False`）仍为零额外 OFF/ON。

## 4.16 归档与最新指针（APP-D2 第二小批）

- **唯一测量证据**：`attempts/attempt_NNN/`（`summary.json` / `report.md` / `curves.csv` / `<purpose>.npz`）。运行**不再**生成根目录镜像副本；旧镜像仅作兼容读取。
- **发布资格**：只有 `status ∈ {ok, skipped}` 且无 `cleanup_error`/`error` 的运行才推进指针；取消/失败/`write_uncertain` 的 attempt 仍完整归档（`published: false`）作为诊断证据，**不**覆盖上一有效指针；首次失败不创建 `latest.json`（调用方仍可用 `_artifacts_dir`/attempt 目录定位诊断）。
- **实质校验**：发布前除 `summary` 可解析/`attempt_id` 一致/report 非空外，NPZ 用 `zipfile` **流式**校验：成员名必须与**实际 payload 键**一致（`<key>.npy`）、`testzip()` 逐成员 CRC、并从有界前缀解析每个 `.npy` 头（magic/版本/`descr`/`shape`），声明长度必须等于存储长度且**拒绝 object/pickle**（数值/Unicode 等保持支持），全程不把数组解压进内存；CSV/报告做有界 UTF-8 可读性检查。CRC 正常但成员错误、或成员名正确但内容不是 NPY 的归档都会被拒。
- **summary 只记资格**：不可变 `summary.json` 写 `publication_eligible`（由运行状态决定），**不写**「已发布」声明；是否真的成为 latest 由原子指针文件决定（指针写失败时证据里不会留下成功声明）。
- **指针自洽（schema 2）**：必须是 `attempts/<attempt_id>` 相对路径、无 `..`/绝对路径、summary 位于该 attempt 内且 `attempt_id`/`purpose_id` 与目录/清单一致；不自洽的指针**不跟随**（返回 `invalid_manifest`），不会回读其他 attempt/样件的证据。旧格式（schema 1/绝对指针/根镜像）仅兼容读取。
- **人工复核 sidecar** 读取时校验 `attempt_id`：身份不符的 sidecar 被忽略，不向其他 attempt/样件泄漏判定。
- **原子最新指针**：`latest.json`（`schema_version: 2`）只含**相对**指针（`attempt_dir` / `summary_json` / `report_md` / 可选 `curves_csv` / `npz`）。写入顺序：attempt 全部文件 → 重新读取校验（summary 可解析、`attempt_id` 一致、report 非空、payload 存在）→ 才原子替换 `latest.json`。数据/指针写失败、取消或残缺 attempt **不推进**指针，`.tmp` 不残留。
- **统一读取**：`common.resolve_latest(purpose_dir)`（manifest → 目录存在性 → 旧根镜像兼容）与 `latest_summary_path()`；GUI 的 `latest_summary_path` 直接复用；套件/单目的结果里的 `_artifacts_dir` 始终是该 attempt。
- **人工判定**：写同 attempt 的独立 `manual_review.json`（`attempt_id` / 判定 / 操作者 / `reviewed_utc` / 历史），**不**改写 `summary.json`/`report.md`/payload，**不**移动 `latest.json`；读取时由 `common.load_manual_review()` 组合展示。历史 `manual_reviews.json` 聚合文件仅用于历史种子兼容。

## 4.22 F03 首片：租约退役与安全收尾归口

**两条独立证据**：硬件 OFF（按 `off_current_max_a` 核验的读回）与软件租约退役是两个事实，
`power_off_action()` 现在分别记录（`verified`/`verified_by` 与 `lease_retired`），不再由退役推断 OFF。

- `_safe_off()`（`purposes/execution.py`）：读回已 OFF 且残余电流可信、但 `power_lease_held(role)`
  为真时**仍然执行** `power_off_action`，先退役租约；`lease_retired` 分支不再伪造 `passed=True`，
  而是要求退役后的读回通过阈值，否则继续重试/失败（制冷机保持阻断）。
- `Station.power_off_action()`：
  * 持租约 → 退役（Hub 侧调度并执行 OFF），随后用本端读回核验；证据 `verified_by="hub_retire+readback"`。
  * 无租约且需要写（`force` 或读回 ON）→ 走 `_output_locked` 写，写完若本次写过程中被
    `ensure_lease` 取得租约，则**立即退役**并记录 `lease_acquired_by_off=True`，不遗留新租约。
- `Station.safe_shutdown()`：移除整段 `_op_lock`，改为入口短锁 + `_control_scope("执行安全收尾")`
  覆盖收尾；`close_detector_connections()` 的异常被记录为 `close_detector: …` 而**不再跳过电源处理**；
  探测器关断失败/不确定仍阻断制冷机，其余独立角色 best-effort（原逻辑保留）。
- `_output_locked()`：探测器角色关断前的 `release_detector` 改为 best-effort（仅 OFF 方向），
  通信关闭失败不得跳过可证实安全的电源关断；ON 方向仍失败即止。

**红绿**（真实 `BenchHub` + 真实 `Station`；见 `test_station_layers.SharedLeaseRetirement`、
`SafeShutdownLockBoundary`）：修复前——已 OFF＋可信残余电流＋持租约时租约**未退役**、无租约 `force`
关断后**遗留新租约**、关闭通信异常**跳过全部电源处理**、`safe_shutdown` 关闭阻塞时
`execution_state` 被卡 **20.03 s**；修复后四条全绿，制冷机仅在探测器 OFF 已证实且租约已退役后关断。

**联合复核再修正（F03 首片内）**：
- `power_off_action()` 的 `threshold` 默认取角色 `off_current_max_a`（`validate_power_off_limit` 归一），
  因此 `already_off` / `lease_retired` / `output_off` **每条路径**都必须过同一电流判据；显式阈值语义保留。
  失败信息带实测电流，绝不再把仍拉流的轨道计入 `shutdown`。
- 租约身份可追踪：`ports.current_lease_id()`（direct 端口为 `None`）。共享写失败时只退役**本次新取得**
  的那个租约（`lease_retired_after_failed_off`），写/退役前失败则不动既有租约；退役响应丢失（超时/503）
  一律视为"结果不确定"并抛错，不 sleep 掩盖 Hub pending；`cleanup_pending` 单独记录。
- `_safe_off()`：动作抛错时**重试动作本身**，绝不把后续读回当作成功；重试用尽后错误信息同时带动作异常与
  最后一次读回。审计保留 `safe_off_cmd` 失败记录。
- 实测/回归：新增 3 例丢响应（写成功丢响应、退役响应丢失、退役请求未送达）与 3 例
  `ShutdownOffCurrentCriterion`（0.15 A > 0.02 A 不算关断、合格关断、显式阈值覆盖）；修复前分别表现为
  `RuntimeError not raised`、`租约未退役`、`遗留新租约`。

**丢响应三态与"未知即失败"（F03 首片第二轮修正）**：
- `_safe_off()`：一旦某次动作抛错，`action_error` 会**强制后续每次尝试都执行动作**；纯读回（本地无租约、
  轨道读回 OFF）不得把未知的 acquire/retire 解析成成功。动作重试成功并核验通过时记
  `safe_off_recovered`，重试用尽仍失败则报错（`关断未通过电流门槛 … 动作异常`）。
- `power_off_action()`：退役必须拿到**肯定确认**（`{"released": true}`），`None`/缺失一律视为未确认并抛错；
  关断失败后的租约回收若也失败，抛出同时包含**两条错误**的 `RuntimeError`（不再 `except: pass`）。
- Hub 完成语义：`/lease/release` 在 `pending` 存在时返回 `{"released":true,"cleanup_pending":true}` 并在
  `dispatch` 等清理 Future（超时→503）；客户端据此区分"已受理/清理进行中/超时/失败"，
  `hub_cleanup_pending` 单独留证，不盲等、不提前报成功。
- 回归：`SharedLeaseRetirement.test_lost_acquire_response_cannot_be_resolved_by_a_later_readback`
  （Hub 真实 acquire 后丢回包 → 客户端无本地租约、Hub 仍持租约；修复前 `RuntimeError not raised`，
  修复后 fail closed 且审计含 `safe_off_cmd`）。

**telemetry 过期链路关闭（F02/F03 末片）**：`Station._release_stale_detector_link(snapshot)` 取代锁内
`release_detector` 调用——① owner 忙（其它线程持有测量/直接动作）时直接跳过，**保留真实读回**，权限冲突
不再写成读回错误；② 先取既有 `_control_scope` 预约，再在预约内**重新读回**（快照不是证据），轨道已 ON 或
状态进入 RUNNING/HANDOFF_PENDING/TEARDOWN/CLOSED 时不做关闭；③ 关闭本身在锁外，`execution_state`/
`request_stop` 保持可达，外线程写被 owner 拒绝。红绿：`TelemetryStaleLinkClose` 3 例——修复前分别表现为
"陈旧 OFF 快照跨过新一轮 ON 仍 `close_camera`"、"owner 忙时 `detector_power` 变成错误字符串"、
"`execution_state` 被关闭阻塞 10.0 s"。

**末片补充（同片）**：
- 只有**显式** `enabled is False` 的样本才可能触发关闭；复读缺 `enabled`/异常属 unknown，保留原采样并记
  `[warn] 陈旧探测器链路释放失败（保留读回）`，不把 unknown 当 OFF。
- 触发条件携带**角色世代**（`(mode, epoch, shutdown_owner)`）：样本与关闭之间发生真实 `degrade_role`
  移交时世代不等，直接放弃该陈旧观测（`test_real_handoff_between_sample_and_close_prevents_a_stale_close`
  用真实 handoff 断言）。
- owner 冲突改为**结构化判定**（`_measure_owner` / `PermissionError` / 竞争后复查），不再用中文字符串匹配。
- `read_dmm()` / `read_blackbody()`：状态锁只做读门禁，仪器读在锁外；句柄生命期由
  `Bench._device_lock(device_id)`（`close_device` 同锁）与 Hub 侧串行保证；读不取 owner。
  红绿：`ReadQueryLockBoundary` 3 例——修复前 `execution_state` 被卡 10.0/10.016 s，且监控读在测量
  期间保持可用、owner 不变。

**读查询去锁已撤回（复核并发实证）**：`read_dmm`/`read_blackbody` 恢复为锁内执行。原因：
`DirectInstrumentPort` 绑定 `self.bench`（**迟绑定**），`Bench.close()` 只枚举**快照**中的句柄，读在锁外
可能在关闭枚举之后新开句柄或重建 Bench；`_device_lock(device_id)` 只保护单个句柄的生命期。要安全去锁
需为 `close`/`release_all_handles`/handoff 引入统一的句柄生命期预约（不新增框架），当前不做。
实测：仪器读阻塞时 `execution_state` 被卡 **10.0–10.016 s**（DMM/黑体同机制），已列入剩余长锁。

**F04 首片：owner 覆盖归档与发布**：`execute_purpose` 的 `finally` 先调用新增的
`_publish_purpose_result(...)`（构建 summary → 写 attempt → 发布指针），**最后**才
`end_measurement(token)`；归档失败/取消/异常同样在 `finally` 释放。回归
`PurposeExecutionOwnership`：归档屏障期间 `execution_state().owner` 仍非空、迟到 `request_stop()` 返回
False、外线程 `begin_measurement` 被拒；归档抛 `OSError` 后 owner 与 `ctx.execution_token` 均释放。
修复前归档期间 owner 已被释放（"unexpectedly None"）。

**F04 纵切（P07 先行）：state.json 作为每个状态域唯一可变提交事实**
- `StateFile.commit(patch, purpose_id=…, record=…)`：一次 `os.replace` 同时发布 DUT 工作参数、同一
  attempt/payload 引用与每目的 `published.<purpose>` 索引（含 `attempt_id`/`measurement_id`/`status`/
  `dut_id`/`committed_utc`），并打 `state_schema: 2` 标记（旧文件按 legacy 读，首次提交即升级）。
- `execute_purpose` 顺序固定为 **归档(不发布) → state 提交 → latest locator**：`write_artifacts(publish=False)`
  只写不可覆盖 attempt；`StateFile.commit` 成功后才 `artifacts.publish_latest(...)`。提交失败则状态与
  latest 都不前进，异常上抛（不吞错）。
- 失败/取消/`cleanup_error`/归档异常/提交写失败**一律不写共享状态**：已移除 `last_<purpose>_status` 的
  无条件 `state.save()`；`published.<purpose>.status` 就是唯一状态标记。
- P07 只**提议**提交：body 返回 `state_commit={"patch":…, "record":…}`，不再直接 `state.update/save`；
  候选 payload 仍写入 `state/<name>_<measurement_id>.npz`（独立、不可覆盖）。
- 故障矩阵：`PurposeStateCommitFact` 7 例——成功同一次提交可见（patch+索引+同 attempt）、body 异常、
  取消（候选 payload 保留但不发布）、`cleanup_error`、归档异常、提交异常（latest 不前进、attempt 保留）、
  legacy state 读取并一次升级。

**F04 提交事实（本轮收口）**：`resolve_committed()` 为新域唯一读者（空索引也拒绝回落旧指针；attempt 必须
是 `purpose_dir/attempts/<attempt_id>`，summary 的 purpose/attempt/DUT 身份必须与记录一致）；`StateFile.commit`
为单一临界区（重读→revision 校验→构造→替换→内存更新；文件被删同样冲突），进程内按路径串行，跨进程仍单写者。
普通发布不再写每目的 `latest.json`；`latest_summary_path(state_path=…)` 与 GUI 读同一提交事实，旧指针仅
legacy 兼容。P07 载荷**仍**在 `out_dir/state/`（随 attempt + CRC/NPY 引用列为本纵切最后一步）。
**队列（不触碰当前 P07）**：F06 重测归口——`retest_purpose` 绕过 `purpose_preflight`（live/replay 与
live 无权威 DUT 两组已复现：正式入口拒绝、重测返回 ok 并完整上下电），迁移时复用同一预检（含分析离线策略）、
零状态发布与硬件动作，见 `审查意见/11-29/F06-P01-P13-依赖矩阵.md §9`。

**P07 载荷随 attempt（本纵切最后一片）**：`write_artifacts(..., npz_payloads={name: payload})` 让一个 attempt
同时容纳多份 NPZ，并逐份走现有 streaming NPY/CRC 校验；P07 只**提议** `npz_payloads` 与 `state_commit.paths`，
执行器在归档校验通过后才把 `attempts/<id>/<name>.npz` 写入提交 patch/记录（同时把 `summary.cache` 指向该
路径），payload 不再写共享 `out_dir/state/`。`resolve_committed` 现要求 `attempt_id` 是单个 `attempt_NNN`
段，并对 attempt 与 summary 做 resolved containment（覆盖 `..` 与 symlink/junction）；坏载荷/提交失败保留上一
提交与读者，诊断 attempt 全部保留。回归：`test_attempt_id_with_path_segments_is_rejected`、
`test_illegal_attempt_named_record_is_rejected`、`test_bad_payload_at_commit_time_keeps_the_previous_cache`、
`test_p07_writes_measurement_scoped_immutable_caches`（载荷在 attempt、`state/` 不再产生）。

**P07→P08/P10/P11 消费验收（本片）**：真实 P07 提交（`op_npz`/`v1_frames_npz` 均在 attempt）→ 新 Context
走正式入口：P08/P10 命中 `source=state_npz`、`capture_calls=0`、`op_measurement_id` 与 P07 提交一致；P11 单独
上下文最后运行（其当前会移除 frames 引用），消费同一份归档 frames。坏载荷/提交失败后，P08 仍读到上一份有效
缓存与同一 measurement id。证据簇收紧：`write_artifacts` 返回**已验证** `payload_paths` 映射（含重名拒绝），
执行器只接受该映射中的引用（不再用 `is_file()` 自证）；持久 summary 保留两个可解析引用。

**P08/P11 写者迁移（本片）**：`state_commit` 改为**通用 refs**（`{state_key: 归档名}` + 可选
`summary_keys`），执行器不再硬编码 `op_npz`/`v1_frames_npz` 列表；引用只能取自 `write_artifacts` 返回的
已验证 `payload_paths`。
- P08：NUC 载荷 `kb_nuc2.npz` 随本次 attempt 归档并校验，提交后才写 `kb_npz`/`kb_k_mean`（失败不覆盖旧缓存）。
- P11：消费后**保留** `v1_frames_npz` 引用（有效性由 `op_measurement_id` 身份决定，不由"用过即失效"决定），
  同一证据可重复复算；指标/最少帧数/物理条件未改。
- 验收：新增 `test_p07_to_consumers_through_the_official_preflight`（`run_purpose` → `purpose_preflight`
  分类，非手设 verdict）：P08/P10/P11 均 `source=state_npz`、`capture_calls=0`，P11 命中同一归档 frames；
  坏载荷仅在 P07 作用域注入（不污染消费者自身保存），失败后 P08 仍读上一份缓存与同一 measurement id。

**预检驱动的消费验收 + P03–P06 参数写者（本片）**：
- `test_p07_to_consumers_preflight_hil_classifies_offline_with_no_hardware`：`--target hil`（非 `sim-fpa`，
  预检真实分类）经 `run_purpose` 判定三个消费者 `offline_analysis=True`，并断言 `output_order` 为空、
  `blackbody_calls`/`init_calls`/`capture_calls` 均为 0；P11 同一已验证 frames 引用连续两次复算成功。
- `test_p08_bad_npz_and_state_failure_keep_the_previous_evidence`：P08 第二次坏 NPZ、以及 state 替换失败，
  分别保留旧 `published.p08`/`kb_npz`/字节证据与读者索引（专用定向，不复用通用矩阵）。
- P03/P04/P05/P06 参数写者改为**body 候选**：`state_commit.patch`（`Tint3/Gpol3/high_temp_c`、
  `Gpol0/Gpol1/Tint_gpol`、`half_well_dn/tint_scan_knees`、`Tint0/Tint1`）随统一 commit 发布，失败/取消不发布。
  其他副作用（曲线/复核/retest）留后续片。

**F04/F06 重测入口归口（本片）**：`retest_purpose` 先跑与正式运行**同一个** `purpose_preflight`——live+replay、
live 无权威 DUT 两类拒绝都发生在任何状态写/硬件动作之前（零采集、零上下电、零黑体、零 `state.json`）。
进入/退出不再直接 `save`：重测审计（`restart_point`/`retest_of`/`restart_applied`）进入 attempt 的 summary trace；
`restart_point`/`restart_history`/`last_restart` 作为 `state_commit_extra.patch` 与 run_fn 自己的候选合并后**只由**
同一次状态提交发布（run_fn 的 refs/字段不被覆盖）。离线分析 verdict 下不重放黑体/GPOL/timing/上下电，仅记
`restart_skipped_offline` 审计。`PurposeContext` 的 DUT 变更改为**暂存**（`dut_state_pending`），随合法提交写入，
拒绝路径零写；换件策略未改。

**预检 verdict 刷新 + fast 隔离（本片）**：`purpose_preflight` 每次调用先重置
`offline_analysis/offline_analysis_status`，同一 Context 先离线再转维护/重测不会继承旧 verdict（回归：
`test_preflight_refreshes_the_offline_verdict_on_a_reused_context`，p13 返回 None 且 flag 归 False）。
`last_restart` 的 `status`/`finished_utc` 改为在**提交时刻**定稿（构建期只留 rest 字段）。fast 隔离（§11.1）：
`counts_as_live_measurement = (class=="live" and not fast)` + `meta.diagnostic_only`；live+fast 运行由发布门禁
判为诊断（不提交 state、不写可复用 cache/工作参数，attempt 仍可查看）；严格现场复算/重采拒绝 `--fast`
（`BlackbodyPreflightError`），既有 sim/HIL fast 链与来源契约保留。DUT 换件参数隔离留下一片。

**快测质量证据（本片）**：`build_operating_point_meta` 在 **meta 顶层**记录 `fast_mode` 与
`quality_level`（`formal` / `diagnostic_fast`）；`load_operating_point` 新增质量门禁
（`_cache_quality_problem`）：`fast_mode=True` 的缓存只允许 fast 消费者读取，正式消费者返回
`cache_quality_rejected`（reason 含 "fast"）；缺少该字段的历史档按"身份可验证的 legacy"接受并置
`status["legacy_unknown_quality"]=True`（不自动回退现场补采）。回归：
`test_fast_cache_is_rejected_for_a_formal_consumer`（正式拒绝 + 快测链自身可读）。
严格质量规则（stage gate）：`_cache_quality_problem` 仅在 **strict live**（`target=live` 且非 fast）下强制——
`fast_mode` 必须是真布尔（字符串/整数→拒绝），`True`→拒绝，**缺失→拒绝（质量不可证明）**，
`fast_mode=False` 但 `quality_level=diagnostic_fast`→拒绝；HIL/仿真/快测链保持原行为，历史文件不改写、
不自动补采。回归 `test_strict_live_quality_matrix_rejects_unproven_and_contradictory_caches`：
P08/P10/P11 × {formal 接受, fast_true / unknown / string_bool / contradictory 拒绝} 全部零设备 I/O。
端到端回归：`test_live_fast_run_does_not_replace_a_formal_p07_cache`（真实 live 非离线 fake bench）——
正式 P07 先发布并记录 `published.p07`，随后 fast P07 为诊断：`diagnostic_only=True`、
`counts_as_live_measurement=False`、`published=False`、**state 与旧 NPZ 字节均不变**、诊断 attempt 可查看。
DUT 换件参数隔离、严格消费端对"质量未知旧档"的时序验证留下一片。

**DUT 换件参数隔离（修订）**：`DUT_MEASURED_KEYS` 是全量清单，`DUT_INHERITED_PARAM_KEYS` 是**屏蔽/删除**子集
（归档引用 `op_npz/v1_frames_npz/op_measurement_id/kb_npz` 属证据，保留可读）。**无主 legacy**（state 无 `dut_id`）
同样视为不可继承；提交成功后同一 Context 立即 `unmask()` 并清空 `dut_drop_on_commit`/`dut_state_pending`，
因此连续第二次提交不会删掉刚发布的新参数；失败/替换异常保留旧字节。回归改为真实入口：
`test_dut_change_isolates_measured_parameters`（`--dut-id DUT-B` + 真实 `p07.run`，断言实际 capture 参数
`integration_us=1000/gpol_v=1.0/frame_hz=25`、磁盘 `dut_id`/`Tint_op`、旧键被清除、重开不继承、同 Context 二次提交
不删新值）、`test_same_dut_keeps_measured_parameters`、`test_dut_swap_with_a_failing_commit_keeps_the_old_evidence_bytes`。

原说明：**DUT 换件参数隔离（本片）**：`DUT_MEASURED_KEYS` 统一声明"属于某一只样件"的实测字段（P04/P06 的
`Gpol*/Tint*`、P05 `half_well_dn/tint_scan_knees`、P07 工作点与 `op_npz/v1_frames_npz/op_measurement_id`、
P08 `kb_npz/kb_k_mean`、P03 `high_temp_c`）；可配置的工位/profile 输入（`blackbody_c`、几何、epoch）不在其中。
Context 构造时若权威身份与 `state.dut_id` 不同：`StateFile.mask()` 让本次运行（含预检与硬件前）读不到旧参数，
`dut_drop_on_commit` 在同一 `StateFile.commit` 里**显式删除**（因为 commit 会 `update(on_disk)`，只删内存会复活）；
同时把权威 `dut_id` 写入同一提交（首次登记也记录）。拒绝/失败/取消/归档或替换失败不改旧状态字节；同一 DUT 保留
参数；state-only 离线历史仍可读。回归：`test_dut_change_isolates_measured_parameters`（默认参数 + 旧键清除 +
重开 StateFile 不继承）、`test_same_dut_keeps_measured_parameters`、`test_dut_change_refusal_and_failure_leave_old_state_and_evidence_bytes`。

## 4.23 F04 联合验证记录（11-29 阶段）

**差分来源**（`审查意见/11-29/`，按序 `git apply`，未提交）：
- `F07-testfix-app-tests.patch` — sha256 `c89bfeb1…213e3d`（10288 B），测试修正；
- `F05-G1-app-archive-roundtrip.patch` — sha256 `6f78e6b1…6cdd4e`（5612 B），新增
  `test_bench.ArchiveRoundTripAgainstReplay`（App 产 RAW16 归档 → 同包 replay 读取）。

**G1 命中真实 replay（核对结论）**：producer 是 `Station.run(archive_raw=True)` 写出的
`frames.raw`+`frames.csv`（attempt 目录实测仅 `detector.json/frames.csv/frames.raw/result.json`）；
consumer 用同一 SDK 包以 `raw_source=<该 attempt>` 打开 `IR_RAW_REPLAY` 后端读取，像素与帧数逐值相等，
CSV 由 App 生成、测试不重写。

**F04 已完成**：单一状态提交事实（`StateFile.commit`：DUT 参数 + attempt/payload 引用 + 每目的索引，
单一临界区 + revision 冲突守卫）；归档→提交→读者一致（`resolve_committed` 严格 containment/身份、普通发布
不再写 per-purpose latest）；P07/P08/P11/P03–P06 写者迁移；重测与正式运行共用预检、审计入 attempt；
fast 隔离（`counts_as_live_measurement`/`diagnostic_only`、快测不发布、严格 live 质量门禁）；
DUT 换件参数隔离（无主 legacy 同样不可继承、swap 后解除 mask、失败保旧字节）。

**后续 gate（按计划未做）**：保电恢复（reuse/Recover 语义与步骤游标）、Power Epoch 与 ownership epoch 区分、
RAW32、温箱/环境设备、`read_dmm`/`read_blackbody` 长锁（实测 10 s）、GUI 历史文件视图与跨 profile 失效。
SDK 侧由 SDK Pi 刷新开发安装幅，联合验收以双库同一 Build ID 对齐。

**S04/S07 保电复测首片：健康 Reacquire**（ADR-02 / codex-1 §9）：
- 证据来源改为**成功完整受控初始化**产生：`_initialize_detector_locked` 成功后记录
  `_init_evidence{config_hash, profile_hash, detector_device, steps, dut_id}`（DUT 由本次 run 通过
  `note_session_dut()` 盖章；`timing/gpol` 等局部写不创建证据）；`close_detector_connections`、
  detector 断电、`_mark_write_uncertain`、`degrade_role` handoff 均使证据失效。健康检查不再按每次
  `begin_measurement` 绑定配置。
- 判据（修订）：`RUNNING` **仅对 measuring
  owner 线程**放行（外线程/teardown 拒绝）；无隔离、无 `write_uncertain`、`applied` 覆盖配置步骤、启动窗口已过、
  **探测器句柄仍开**、**会话配置 hash 未变**、两路读回 `enabled is True`（严格 bool，拒 `"true"`）、
  `current` 为**非 bool 的有限数值**（拒 inf/nan/True）、模式属 `managed/attach/manual`、共享 roles 必须仍持 Hub 租约。
  证据还在完整初始化内绑定 **共享租约世代**（`power_lease_id(role)`；健康要求当前 lease id 与初始化时一致，
  租约换代即视为新会话，不把"当前有租约"或 ownership epoch 当连续性），以及 **handle 世代**（`bench.handle_epoch()`，缺失则退化为实例 `id`）与 **DUT**
  （`initialize_detector(..., dut_id=…)`，由 `LiveProvider`/ctx 传入；**无公开重标入口**）；
  必需两路 `detector_power`/`cooler_power` 必须出现在**实时 `power_roles()`** 结果里（配置键不算）；
  还需 `sdk` 存在且 `handles` 可读、探测器句柄世代一致、配置 hash 与 profile hash 与那次初始化一致、
  `expected_dut_id` 与证据一致、**必需两路角色 `detector_power`/`cooler_power` 均已配置**、共享 rail 既持本地租约
  又经 `hub_port().verify_leases_active(...)` 由 Hub 确认。任一不可证 → `healthy=False` + `reason`。
  **不用** `skip_detector_on_initially`/布尔开关/`ownership_epoch` 作为证据。
- 健康检查**先于 `provider.prepare()`**（SimProvider.prepare 可能写限值），并在 `execution` 里追加"同一 DUT"
  （`state.dut_id` vs 本次）与配置/profile 一致性；不匹配即拒绝且无任何 provider 写动作。
- `run_with_power_cycle(healthy_reacquire=True)` / `retest_purpose(..., healthy_reacquire=True)`：先记录
  `reacquire_health` 证据，拒绝即抛错（走受控 Recover/正常上下电）；通过则**不 OFF/ON、不 close/reopen、
  不重复全量初始化**，只重建明示测量条件（`apply_restart_point` 的 gpol/timing），审计含 `reacquire_skip_init`。
- 三类入口边界：Recompute（离线 verdict，无硬件）、健康 Reacquire（本文，需全部证据）、Recover（
  `healthy_reacquire=False` 的受控路径，保留原 `reuse_power_state` 语义）；已知 `write_uncertain`/读回失败/
  失租/隔离一律不得进入普通测量，沿用既有联锁，不降阈值、不自动越权关电。
- 回归：`HealthSessionEvidence`（真实 Station，11 例）：健康判据、未知拒绝、失效点、替换句柄/缺一路 rail/DUT 不可改标、
  **拒绝零副作用**（丢世代 → 抛错、归档 error、state 字节不变、owner=None、无电源/寄存器写）、
  **owner 取消**（真实 capture 屏障 + `request_stop` → `PurposeCancelledError`、归档 cancelled、旧 state 字节不变、
  owner=None、`_init_evidence=None`、零 OFF/ON）、
  **真实 Station + LiveProvider → `retest_purpose` → `ctx.capture` 贯穿**（fake 帧源，无 OFF/ON、无 close、
  无重复 init、`set_power_output` 零次）；正文旧述、`RestartReplay`
  （健康复用无 OFF/ON/close/init、只重放 gpol/timing；未知立即拒绝且零条件重放）。
- 未做（另片）：P07 20°C 检查点级恢复、物理 Power Epoch 与 ownership epoch 分离。

**P07 20°C 单点健康重采（S07，已实现）**
- `RestartPoint.temperature_c`：在 `__post_init__` 统一校验并随 `to_dict/from_dict` 往返：只接受
  `float 20.0`（拒 bool/NaN/inf/整数/字符串/其它温度）、必须 `require_power_cycle=False`、
  `blackbody_c` 若显式给出必须等于 20.0、不接受额外 `settings`。`None` 表示完整运行。
- `retest_purpose` 单点模式下先做正式 `purpose_preflight`，再用 `resolve_committed` + 工作点 loader 验证前序：
  记录必须来自本状态域（`state_commit`）；**测量身份必须跨 record/state/summary/NPZ 四处一致**（不得从被校验的 NPZ
  自证），NPZ 路径 resolve 必须落在所验证 attempt 内；summary 为成功且非 partial、**NPZ 真实存在且通过
  meta/几何/测量身份校验**、
  三温点齐全、profile/DUT 与本次一致；声明的 `gpol_v/integration_us/frame_hz` 必须与归档条件一致。不满足即拒绝。
- 单点参数通过**本次调用的** `ctx.single_point_request`（温度 + 已验证前序记录）传给复用的 P07 采集逻辑，
  并在 `retest_purpose` 的 `finally` 中清除；发布门禁改用本次调用的显式 `archive_only=True`，不再读 ctx 残留状态。
  P07 只跑 20 °C 一次（set → 等稳 → 采集），采集条件**取自冻结快照**（非当前 `Tint0/Gpol0`）；**不调用**
  `apply_restart_point`；单点 NPZ 必须含 `frames`+maps+meta（缺帧即拒绝）；下一次正常 P07 仍是 35→27.5→20
  且正常发布（回归已用真实全量 P07 验证采集 3 点、发布推进 `published.p07`）。
- 单点运行按 `diagnostic_only` 处理：**不产生 `StateFile.commit`**（无 retest patch、无 DUT 推进、无 revision），
  `published.p07` 与旧完整 NPZ 字节不变；新证据写入**新的 attempt**（`p07_single20_<mid>.npz` 仅含 v1 点）。
- summary 暴露 `partial / completed_points=[20.0] / source_full_attempt / source_measurement_id / conditions / point`
  （含实际温稳与采集条件）。P08/P10/P11 继续走旧完整引用，不新增 partial 索引、不改三消费者。

## 4.23 F04 联合验证记录（11-29 阶段）

**差分来源**（`审查意见/11-29/`，按序 `git apply`，未提交）：
- `F07-testfix-app-tests.patch` — sha256 `c89bfeb1…213e3d`（10288 B），测试修正；
- `F05-G1-app-archive-roundtrip.patch` — sha256 `6f78e6b1…6cdd4e`（5612 B），新增
  `test_bench.ArchiveRoundTripAgainstReplay`（App 产 RAW16 归档 → 同包 replay 读取）。

**G1 命中真实 replay（核对结论）**：producer 是 `Station.run(archive_raw=True)` 写出的
`frames.raw`+`frames.csv`（attempt 目录实测仅 `detector.json/frames.csv/frames.raw/result.json`）；
consumer 用同一 SDK 包以 `raw_source=<该 attempt>` 打开 `IR_RAW_REPLAY` 后端读取，像素与帧数逐值相等，
CSV 由 App 生成、测试不重写。

**F04 已完成**：单一状态提交事实（`StateFile.commit`：DUT 参数 + attempt/payload 引用 + 每目的索引，
单一临界区 + revision 冲突守卫）；归档→提交→读者一致（`resolve_committed` 严格 containment/身份、普通发布
不再写 per-purpose latest）；P07/P08/P11/P03–P06 写者迁移；重测与正式运行共用预检、审计入 attempt；
fast 隔离（`counts_as_live_measurement`/`diagnostic_only`、快测不发布、严格 live 质量门禁）；
DUT 换件参数隔离（无主 legacy 同样不可继承、swap 后解除 mask、失败保旧字节）。

**后续 gate（按计划未做）**：保电恢复（reuse/Recover 语义与步骤游标）、Power Epoch 与 ownership epoch 区分、
RAW32、温箱/环境设备、`read_dmm`/`read_blackbody` 长锁（实测 10 s）、GUI 历史文件视图与跨 profile 失效。
SDK 侧由 SDK Pi 刷新开发安装幅，联合验收以双库同一 Build ID 对齐。

**S04/S07 保电复测首片：健康 Reacquire**（ADR-02 / codex-1 §9）：
- 证据来源改为**成功完整受控初始化**产生：`_initialize_detector_locked` 成功后记录
  `_init_evidence{config_hash, profile_hash, detector_device, steps, dut_id}`（DUT 由本次 run 通过
  `note_session_dut()` 盖章；`timing/gpol` 等局部写不创建证据）；`close_detector_connections`、
  detector 断电、`_mark_write_uncertain`、`degrade_role` handoff 均使证据失效。健康检查不再按每次
  `begin_measurement` 绑定配置。
- 判据（修订）：`RUNNING` **仅对 measuring
  owner 线程**放行（外线程/teardown 拒绝）；无隔离、无 `write_uncertain`、`applied` 覆盖配置步骤、启动窗口已过、
  **探测器句柄仍开**、**会话配置 hash 未变**、两路读回 `enabled is True`（严格 bool，拒 `"true"`）、
  `current` 为**非 bool 的有限数值**（拒 inf/nan/True）、模式属 `managed/attach/manual`、共享 roles 必须仍持 Hub 租约。
  证据还在完整初始化内绑定 **共享租约世代**（`power_lease_id(role)`；健康要求当前 lease id 与初始化时一致，
  租约换代即视为新会话，不把"当前有租约"或 ownership epoch 当连续性），以及 **handle 世代**（`bench.handle_epoch()`，缺失则退化为实例 `id`）与 **DUT**
  （`initialize_detector(..., dut_id=…)`，由 `LiveProvider`/ctx 传入；**无公开重标入口**）；
  必需两路 `detector_power`/`cooler_power` 必须出现在**实时 `power_roles()`** 结果里（配置键不算）；
  还需 `sdk` 存在且 `handles` 可读、探测器句柄世代一致、配置 hash 与 profile hash 与那次初始化一致、
  `expected_dut_id` 与证据一致、**必需两路角色 `detector_power`/`cooler_power` 均已配置**、共享 rail 既持本地租约
  又经 `hub_port().verify_leases_active(...)` 由 Hub 确认。任一不可证 → `healthy=False` + `reason`。
  **不用** `skip_detector_on_initially`/布尔开关/`ownership_epoch` 作为证据。
- 健康检查**先于 `provider.prepare()`**（SimProvider.prepare 可能写限值），并在 `execution` 里追加"同一 DUT"
  （`state.dut_id` vs 本次）与配置/profile 一致性；不匹配即拒绝且无任何 provider 写动作。
- `run_with_power_cycle(healthy_reacquire=True)` / `retest_purpose(..., healthy_reacquire=True)`：先记录
  `reacquire_health` 证据，拒绝即抛错（走受控 Recover/正常上下电）；通过则**不 OFF/ON、不 close/reopen、
  不重复全量初始化**，只重建明示测量条件（`apply_restart_point` 的 gpol/timing），审计含 `reacquire_skip_init`。
- 三类入口边界：Recompute（离线 verdict，无硬件）、健康 Reacquire（本文，需全部证据）、Recover（
  `healthy_reacquire=False` 的受控路径，保留原 `reuse_power_state` 语义）；已知 `write_uncertain`/读回失败/
  失租/隔离一律不得进入普通测量，沿用既有联锁，不降阈值、不自动越权关电。
- 回归：`HealthSessionEvidence`（真实 Station，11 例）：健康判据、未知拒绝、失效点、替换句柄/缺一路 rail/DUT 不可改标、
  **拒绝零副作用**（丢世代 → 抛错、归档 error、state 字节不变、owner=None、无电源/寄存器写）、
  **owner 取消**（真实 capture 屏障 + `request_stop` → `PurposeCancelledError`、归档 cancelled、旧 state 字节不变、
  owner=None、`_init_evidence=None`、零 OFF/ON）、
  **真实 Station + LiveProvider → `retest_purpose` → `ctx.capture` 贯穿**（fake 帧源，无 OFF/ON、无 close、
  无重复 init、`set_power_output` 零次）；正文旧述、`RestartReplay`
  （健康复用无 OFF/ON/close/init、只重放 gpol/timing；未知立即拒绝且零条件重放）。
- 未做（另片）：P07 20°C 检查点级恢复、物理 Power Epoch 与 ownership epoch 分离。

**P07 20°C 测点游标：只读设计盘点（不改生产语义）**

现状盘点：
- `RestartPoint(purpose_id, step_name, reason, blackbody_c, gpol_v, integration_us, frame_hz,
  settings, require_power_cycle)` 只描述"前置条件"；`apply_restart_point` 重放黑体/GPOL/timing，
  **不驱动 P07 的温度游标**（P07 body 固定按 `v2=35 → vm=27.5 → v1=20` 全扫）。
- 归档产物：P07 一次 attempt 内含 `operating_point_<mid>.npz` + `v1_frames_u16_<mid>.npz`（meta 绑定
  `measurement_id`、几何、DUT 与角色所有权世代），提交索引 `published.p07` 指向该 attempt。
- 消费者边界：P08/P10 读 `v1_mean/v2_mean/vm_mean`（要求三点齐全）；P11 读 `v1_frames_npz`（100 帧证据）。

单点恢复的最小设计（待批）：`RestartPoint` 增加 `temperature_c`（仅 P07 识别），P07 在**新 attempt**
内只跑该温度点并写 `points.json` 标注 `partial=true, completed_points=[20.0]`；提交索引新增
`published.p07.partial=true`，**不覆盖**已发布的完整工作点（`full` 记录保留在 `published.p07_full`）；
P08/P10/P11 的 loader 校验 `partial` → 默认拒绝（除非显式 `--allow-partial-operating-point`，本期不做）。
拒绝借用 `ownership_epoch` 作供电周期；物理 Power Epoch 另片。

**双错误诊断承诺收窄**：`power_off_action` 的关断失败与租约回收失败现在写进同一条消息（
`… 关断失败: <OFF 错误>; 回收租约失败: <回收错误>`），因为 `safe_shutdown`/`_safe_off` 只持久化
`str(err)`；回归 `SharedLeaseRetirement.test_failed_off_and_failed_recycle_keep_both_error_texts`
断言两条文本都出现在消息里。

**已知遗留（不本片修）**：`telemetry()` 仍在 `_op_lock` 内调用 `release_detector()`（探测器读回 OFF 时），
实测关闭阻塞时把 `execution_state` 卡住 **10.016 s**。归属：F02/F03 后续小片（把"检测到探测器已 OFF
→ 释放陈旧句柄"移出锁或改为事件化），不改 handoff 流程。

## 4.21 S01 续片：电源动作与连接关闭的锁边界

**同一原则，不加第二把锁**：`Station._op_lock` 只做短登记；电源读回、输出、依赖证明与仪器关闭在
**owner 独占段**执行（`_control_scope` 登记唯一 owner 线程）。为避免"锁不再兜底"后出现交接竞态，
`degrade_role()` 显式拒绝：只要有 owner（测量或一次直接硬件动作）就 `PermissionError`，不再依赖状态锁。

**本片改动**（`station_core.py`）：
- `_output_locked()`：状态/隔离/模式门禁留在短锁；`_require_detector_power_off_for_cooler_off()`、
  `_require_power_on("cooler_power")`、`release_detector()` 与 `set_output()` 移到锁外的 owner 段；
  写后的 `detector_ready_after` / OFF 电流核验仍在短锁。
- `power_off_action()`：整体包进 `_control_scope`（直接调用因此也持 owner，外线程立即被拒）；
  门禁与证据快照在短锁，依赖读回 / 租约退役 / 输出 / OFF 复核在锁外；**不使用 `_finish_control`**，
  因此已接受的 stop 不会中断有序关断（由上层提交点消费）。内部写改走 `_output_locked`，避免
  `output()` 的提交把安全关断变成取消异常。
- `release_detector()` / `close_detector_connections()`：句柄快照在短锁，`close_camera`/`close_detector`
  在锁外执行（仍受 owner 线程约束）。
- `degrade_role()`：新增 owner 占用拒绝（state 门禁之外）。

**验证**：`test_station_layers.PowerActionLockBoundary`（5 例，真实 Station + 阻塞假 Bench）
覆盖：电源写阻塞时 `execution_state`/`request_stop` 仍 <0.3 s 且外线程写立即被拒；关断中接受的 stop
不使关断失败、探测器真的 OFF 且 stop 保留给提交点；第二个关断被拒、后端只有一次物理写；owner 存在时
交接被拒且动作结束后对称安全态仍可正常交接；句柄关闭阻塞时状态读取不被拖住。修复前 `execution_state`
被电源写/句柄关闭各阻塞 10.0 s。

**仍持状态锁的 I/O（下一批）**：`safe_shutdown()`（整体，含 Hub `release_role_leases`）、
`read_dmm()`/`read_blackbody()`（仪器读）、`request_stop()` 内原生 `IR_RequestStop`（契约即时返回，
保留以维持 teardown 竞态保证）。`safe_shutdown` 需要与 F03（已 OFF 仍持租约的退役、OFF 异常归口）
一起设计收尾期 I/O 段，本片未动。

**联合复核修正（同一片）**：直接入口必须"先预约、后副作用"。
- `close_detector_connections()`：先 `_require_owner_thread`（外线程立即 `PermissionError`，无副作用），
  再 `_control_scope("释放探测器连接")` 覆盖**整个关闭**——直接入口（GUI/CLI 收尾）因此自己就是独占
  owner，外线程既不能 `begin_measurement` 也不能写；嵌套调用（purpose teardown、`safe_shutdown`、
  `degrade_role` 的探测器交接、`Station.run`）复用外层预约。关闭不调用 `_finish_control`，已接受的
  stop 不会中断关闭。
- `release_detector()`：同样先拒外线程，再在短锁内 `invalidate_detector_state()`，最后关闭句柄；
  被拒调用**不产生任何副作用**（`applied`/`pending_discard`/`detector_ready_after`/句柄均不动）。
- `degrade_role()` 仍保留外层状态锁与自己的一次性门禁（HANDOFF_PENDING 下完成交接时，
  `_control_scope` 以 `require_operable=False` 登记 owner，不改变交接状态语义）。

修复前实测（真实 Station + 阻塞假 Bench）：阻塞关闭期间外线程 `begin_measurement('foreign probe')`
**返回 token**；外线程 `release_detector()` 先清空 `applied` 再被拒。修复后两者均被拒且无副作用，
`execution_state` 在关闭阻塞期间仍 <0.3 s 可达。

**归属不变**：已 OFF 但持有租约时不退役（`_safe_off` 只在读回 ON/残流超限/读回异常时调
`power_off_action`）、OFF 异常与租约退役的统一，仍属 F03；本片保留原行为。

## 4.20 S01 取消与长 I/O（F02 首批：寄存器写切片）

**规则**：`Station._op_lock` 只做短登记（owner/状态/标志）；寄存器写、电源读回、启动等待与仪器关闭
不得在持锁状态执行。硬件互斥由 **owner 预约**承担：每条写路径都在 `_control_scope(...)` 内登记唯一
owner 线程，外来线程直接被拒，因此「读回—校验—写入」仍是不可交错的组，无需第二把 Station 级 I/O 锁。
`request_stop()` 因此始终能抢到状态锁并把停止送达后端。

**本批改动**（`station_core.py`）：新增 `_detector_write_target()`（短锁取 control/write_uncertain/角色
目标）；`_set_gpol_locked` / `_apply_timing_locked` / `_initialize_detector_locked` 的设备写移出 `_op_lock`；
`_require_detector_write_ready()` 在读回后、启动等待后、写前同时消费 `cancel_event` 与 owner 停止旗标；
初始化在每个步骤边界消费停止旗标，部分写入后停止仍置 `write_uncertain` 并进入
`AWAITING_RETEST_DECISION`；`_mark_write_uncertain()` 仍在短锁内。

**验证**：`test_station_layers.BlockingIoCancelLatency`（6 例，真实 Station + 阻塞假 Bench）
覆盖 GPOL 阻塞、启动等待、读回屏障后禁止开写、步骤边界停止、第二写者被独占拒绝、写失败保持
write_uncertain。修复前 `request_stop()` 被状态锁阻塞 10.0–11.1 s 且读回屏障释放后仍发出
`set_detector_gpol`；修复后停止预算 <0.3 s 且后端无该写入。

**仍持状态锁的已知长 I/O（下一批候选，本批未改）**：`_output_locked`（电源读回 + 输出 + 探测器
连接关闭）、`power_off_action`（依赖读回 + 租约退役 + 输出 + OFF 复核）、`safe_shutdown`（整体）、
`close_detector_connections`（句柄关闭）、`read_dmm`/`read_blackbody`（仪器读），以及 `request_stop`
内的原生 `IR_RequestStop`（契约上即时返回，保留以维持 teardown 竞态保证）。修改这些路径需要同时
设计收尾期 I/O 段，避免 `_op_lock`↔I/O 锁的 ABBA。

## 4.19 执行生命周期收口（CLEAN 第三小片 / §21 收尾）

**模块边界**：`purposes/execution.py`（`490` 行）拥有受控上下电、取消等待与显式重测点；`purposes/common.py` 由 `2319` 行降至 `1923` 行。

- 依赖 DAG：`common -> {artifacts, providers, execution}`，`execution -> artifacts`，`providers`/`artifacts -> 无`；`execution.py` 不 import `common`（AST 校验），仍无环。
- 迁移（原样搬迁，顺序/错误语义未变）：`POWER_ON_I_*`/`POWER_OFF_I_*`/`COOLER_*_WAIT_S`/`*_RETRIES`/`RESTART_HISTORY_LIMIT`、`evaluate_power_off`/`evaluate_power_on`、`_record`/`_residual_current`/`_wait_step`、`_safe_off`/`_safe_on`/`safe_power_on`/`_verify_reuse_power`、`run_with_power_cycle`、`check_cancelled`/`_wait_or_cancel`、`RestartPoint`/`_as_restart_point`/`apply_restart_point`。
- **保留在 `common`**：`execute_purpose`、`retest_purpose`。理由：二者编排产物/状态与策略钩子（`measurement_class`、`purpose_blackbody_dependency`、`ArtifactWriter`），`retest_purpose` 直接调用 `execute_purpose`；搬走会形成 `common <-> execution` 环，或需为单一调用点引入 callback 适配，违反"不为硬拆叠间接"。
- 执行安全不变：仍唯一经 `Station.power_off_action` 受控关断、`verify_power_on` 复用校验、`ctx.commit_measurement` 承诺语义；取消边界仍为 `check_cancelled` + `ctx.cancel_event` + 原生边界消费。
- `common` 以显式 re-export 暴露全部 25 个迁移名（`common.run_with_power_cycle is execution.run_with_power_cycle` 等），p01–p13、GUI/CLI/套件与测试 import 不变。
- 未动：`PurposeContext`、preflight、operating-point 缓存/`StateFile`、扫描辅助、`latest` 指针逻辑（仍由 `artifacts` 独占）。

## 4.18 Provider 层收口（CLEAN 第二小片）

**模块边界**：`purposes/providers.py`（`472` 行）成为 Provider 唯一 owner；`purposes/common.py` 由 `2807` 行降至 `2319` 行。

- 依赖方向固定为 `purposes.common -> purposes.providers`；`providers.py` **不 import** `common`/`artifacts`（只依赖 `bench`、`sdk_binding`、stdlib、numpy），`artifacts.py` 同理；`import purposes.common` 时两个子模块先加载，无环。
- 迁移内容（原样搬迁，行为未变）：`SimProvider`、`LiveProvider`、合成模型（`SIM_*`、`_PRNU_CACHE`、`_prnu_maps`、`sim_response_dn`、`synthesize_frames`）、采集结果 DTO（`CaptureResult`、`_result_from_maps`）、`_timing_settings`、DOC058 模拟黑体服务（`SimBlackbodyServer`、`start/stop_sim_blackbody`、`sim_blackbody_device`、`SIM_BLACKBODY_DEVICE_ID`）、`CAPTURE_SAMPLE_STD`/`SDK_RELEASE_BIN`。
- `common` 仍以显式 re-export 暴露这些名字（`common.SimProvider is providers.SimProvider` 等），p07/p08/p10/p11、GUI/CLI 与测试的 import 不变。
- **生产路径不变**：`LiveProvider` 仍只调用 `Station` 的受控方法（`initialize_detector`/`set_gpol`/`apply_timing`/`capture_measurement`），无 Bench 旁路；`SimProvider` 仍走临时 RAW 回放 + 真实 `IR_station`/`IR_analysis`。
- ctx ↔ provider 契约：provider 方法接收 `ctx`（duck typing）并只使用 `station/settings/profile_data/state/log/cancel_event/options/timing_override_for`，不反向 import 引擎；取消仍由 `ctx.cancel_event` 与 `Station.raise_if_cancelled` 承担。
- 测试 mock 对准 owner：`patch.object(providers, "start_sim_blackbody")`（原 `common.start_sim_blackbody`）。
- 未搬：`_make_station`/`PurposeContext`/流程与重测/取消、preflight、operating-point 缓存与 `StateFile`、`write_state_npz`、扫描辅助（下一片再议 `execution/restart`）。

## 4.17 归档职责收口（CLEAN 第一小片）

**模块边界（单写者）**：`purposes/artifacts.py`（`754` 行）成为归档/指针/复核的唯一 owner；`purposes/common.py` 由约 `3300` 行降至 `2807` 行，只保留 PurposeContext、Provider、流程/重测/取消、缓存校验（operating-point）、扫描辅助等职责。

- 依赖方向固定为 `purposes.common -> purposes.artifacts`；`artifacts.py` **不 import common**（仅标准库 + numpy），因此不存在循环。
- `common` 以显式 re-export 保留既有入口（`write_artifacts` / `resolve_latest` / `latest_summary_path` / `latest_manifest` / `record_manual_review` / `load_manual_review` / `render_report` / `render_summary_report` / `save_npz_atomic` / `utc_now` / `REVIEW_DECISIONS` / `MANUAL_REVIEW_HISTORY_LIMIT` 及原子写原语），GUI/CLI/测试的既有 import 不变。
- `artifacts.py` 负责原子归档、`latest.json` 与 NPY 校验、历史归档读取和复核 sidecar。旧报告镜像的私有辅助函数经确认无调用方后已移除。
- 测试 mock 改为对准真实 owner：`purposes.artifacts.save_npz_atomic` / `_atomic_write_text` / `os.replace`。
- 缓存（operating-point）与 `StateFile` 仍留在 `common`：它们被 `PurposeContext`、p07/p08/p10/p11 与缓存校验共用，且依赖 `operating_point_*`/`ctx`（依赖图上是 `common` 内部环），本片不搬。

## 4.15 本次 DUT 登记（APP-D2 第一小批）

**形式化入口**：单目的 CLI `--dut-id`、套件 `run_all_purposes --dut-id`（透传每条子目的）、GUI「二类测试目的」面板「被测样件」输入框。空值不下发（保持旧 runner 调用形状）。

**权威顺序（旧持久 state 不得静默优先）**：`--dut-id`（本次登记）→ `config.dut_id` → 探测器设备 `serial` → `state.dut_id`（离线分析唯一可用来源）→ `sim-fpa`（虚拟目标回落）。

- 当 `state.dut_id` 与更权威身份不一致时：采用权威值、**写回 state**、记录日志与 `meta.dut_state_conflict`（含 previous/adopted/source），使后续缓存写入不会绑定旧样件。
- 运行信息记录 `meta.dut_id` / `meta.dut_id_source`（`explicit|config|serial|state|simulation`）；缓存 `meta_json` 记录 `dut_id` / `dut_id_source`。
- 校验仍由 §4.14 的身份/来源/温度/几何证据决定：**同型号换样件立即拒绝旧缓存**（`dut_id` 不符），当前工位未登记 DUT 时也拒绝。
- **state-only 的边界（硬门禁）**：仅来自持久 `state.dut_id` 的身份（`dut_id_source == "state"`）**只能选择历史离线证据**；它不能授权任何现场采集，也不能给可复用的运行点缓存贴标：
  - `purpose_preflight` 在知道“是否离线复算”之后检查：`live`/`hil` 的现场采集（含 p08/p10/p11 的 `--allow-live-recapture`）若 `dut_id` 缺失或来源为 `state` → `DutIdentityError`（在任何上下电/串口/采集之前）；`maintenance`（p13）不受限；`sim-fpa` 不继承实机 state。
  - 写缓存再防御一次：`build_operating_point_meta` 对 `acquisition_source != simulation` 且身份非权威（`explicit/config/serial`）直接拒绝，避免把换样件标成旧身份。
  - 已登记（`--dut-id` / `config.dut_id` / 探测器 `serial`）的现场采集照常；历史离线复算仍可按 state 身份进行。
- 跨目的使用**本次登记**：GUI/套件/单目的都通过 `--dut-id` 透传，`state.dut_id` 仅在采用更权威身份时被同步写回（`meta.dut_state_conflict` 记录 previous/adopted/source），不存在“后台静默改写”。
- 本小批**未动**归档：`attempts/` 不可变、`latest.json` 原子指针、人工复核 sidecar 列入下一小批。

## 4.14 测量缓存的数据身份（APP-D 第一小批）

**权威输入**包括 `dut_id`（state → config → 探测器 `serial`，`sim-fpa` 回落为 `"sim-fpa"`）、DUT 型号（profile `detector.id[/revision]`）、采集来源（`sim-fpa=simulation` / `hil` / `live` / `raw_source=replay`）、黑体来源（`real/manual/simulated`）、实测黑体读数（P07 每点 `wait_blackbody` 的 `mean_c/actual_c`）、几何（拍摄 shape 或工位 `geometry`）与统计口径（`population` + `sample_std`）。

**缓存 meta_json 新增必填项**包括 `dut_id`、`dut_model`、`acquisition_source`、`blackbody_source`、`blackbody_actual_c{v1,v2,vm}`、`statistics_mode` 和 `sample_std`。若工位声明目标 `geometry`，加载缓存时会比对。

| 复用判定 | 结果 |
|---|---|
| `dut_id` 相同且非空；型号/来源/黑体来源/统计口径一致；实测温度与目标相差 ≤ `1.0 °C` | 接受 |
| **同型号换 DUT**（`dut_id` 不同）或当前工位**未登记 DUT** | 拒绝（`dut_id …`） |
| 跨来源（如 `hil`/`simulation` 缓存用于 `live`）或黑体来源不同 | 拒绝 |
| 实测温度与目标集不一致 | 拒绝（`blackbody_actual_c.*`） |
| 旧记录缺 `dut_id`/`acquisition_source`/`blackbody_actual_c`/`statistics_mode` 等证据 | 显式失效（逐项列出缺失），**不**推断为 live、**不**静默补采 |
| 工位声明 `geometry` 且与缓存不符 | 拒绝 |
| 有效离线复算 | 通过，且**零硬件 I/O**（不建 SDK 句柄、无电源/采集/关断动作） |

- 写入端：`live`/`hil` 的 p07 若无 `dut_id` 或缺实测黑体读数 → **拒绝写缓存**并给出明确错误；`sim-fpa` 用 `"sim-fpa"` 与设定值等价。
- 读取端：P08/P10/P11 共用 `validate_operating_point_cache`（含温度、几何、身份、来源、统计口径），缓存记忆化保证 preflight 与 run 使用同一份已校验数组。
- **几何（APP-D2 收紧）**：`geometry` 为**必填**正整数二元组；`load_operating_point` 逐数组核对 `shape[-2:]`（2D 地图用自身 shape，3D 帧栈用后两维）必须等于 `meta.geometry`；工位 `config.geometry` 存在时严格相等；**显式无效 geometry**（非二元/非整数/非正）直接报错，不当作“无目标”绕过。p07 按 `v1_mean.shape` 写入，产出的正常缓存不受影响。
- **离线优先（APP-D2）**：分析目的（p08/p10/p11）**默认只做离线复算**；归档缺失/失效时在上下电前拒绝，即使工位有真实/人工黑体也一样。只有显式 `--allow-live-recapture`（测试策略授权）才允许现场补采。一旦 preflight 判定为离线（`ctx.offline_analysis`），运行期若证据不可用（未命中已校验记忆）→ `require_offline_evidence` 直接拒绝，不现场采集。**P08 与 P10/P11 完全同契约**（有效缓存 → 纯离线、无上下电；缺/坏缓存 → 上下电前拒绝；只有同一 `--allow-live-recapture` 才走其原有 V1/V2 现场采集）；`execute_purpose` 对 `analysis` 目的在有效缓存时**跳过整个 power cycle**。
- **口径说明**：
  - `BLACKBODY_ACTUAL_TOL_C = 1.0 °C` 是**复用策略的粗门禁**（防止把另一温度的归档拿来复用），**不是**测量要求；真正的测量判据仍是 `wait_blackbody` 的稳定窗口（Excel：≤35 °C 尾 15 点 <0.002 °C；>35 °C <0.0004·T，见 §`evaluate_blackbody_stability`）。
  - 新归档以 `ownership_epoch` 记录采集时的角色控制权世代，供追溯使用。旧归档中的 `power_epoch` 保存的是同一种历史信息，离线复算继续按原有 DUT 与采集条件校验。两种字段都不参与缓存资格判定。
  - 记录实际供电周期需要受控的探测器 OFF 回读和随后确认的 ON 回读。Hub 退役租约只证明所有权变化。手动接管、外部动作和进程重启后的供电连续性目前不可证。
  - DUT 登记：运行前由 `state.dut_id`（优先）或工位 `config.dut_id` / 探测器设备 `serial` 提供；**state 是本次运行的权威输入**，缓存校验不会用其他来源覆盖它。运营层面换样件必须更新 state，否则旧 state 会让同一身份被复用（GUI/CLI 登记入口列入下一批，本批不做硬件探测）。
- 下一小批（未做）：`latest.json` 只指向唯一 attempt、人工复核独立追溯、提交失败保留上一有效指针；DUT 登记 GUI/CLI。

## 4.13 设备句柄关闭契约（`IR_CloseDevice` 5 码）

**支持边界**：5 码契约自 SDK 包 `verify-20261129-010208-181/package/IR-SDK-1.8.0-Windows.zip`（SHA `a7cf6e50…e487`）起生效（DLL 与 `bindings/python/irsdk` 必须在**同一前缀**）。同为 `1.8.0` 的旧包只有「释放句柄」语义（旧 57 导出）：宿主不会把新契约无声套上去。

判据只用官方数值状态（`SdkCallError.status`，即 `irsdk.abi` 的 `IR_OK/IR_BAD_ARGUMENT/IR_INVALID_HANDLE/IR_IO_ERROR/IR_BUSY`），**不解析错误文本**；拿不到数值状态（旧包 / 非 SDK 异常）一律保守：保留句柄与 payload 并报错。

| 状态 | 缓存句柄/payload | 语义 |
|---|---|---|
| `IR_OK` (0) | 淘汰 | 已关闭，端点已归还 |
| `IR_IO_ERROR` (6) | 淘汰 | 句柄已消费，但**物理状态未知**：只进既有 fail-closed/`cleanup_error` 路径，**禁止当作 OFF 证明** |
| `IR_INVALID_HANDLE` (5) | 淘汰 | 句柄已失效（已消费/从未打开/并发关闭） |
| `IR_BUSY` (9) | **保留**（同一 handle+payload） | 占用未解除，同一句柄重试 |
| `IR_BAD_ARGUMENT` (2) | **保留** | 本次无副作用，修正参数后重试 |
| 无 `status` / 其他码 | **保留** | 未知 → 保守，绝不猜「已关闭」 |

- 实现点：`Bench.close_device`（在既有每设备锁内决策）、`Bench.close()`（每个设备走同一表并聚合错误）、`Station.close_detector_connections()/release_all_handles()/close()`（错误直接进入现有收尾/cleanup 链路）。
- 验证：`test_bench.CloseDeviceContract`（五码 + 旧包文本不解析 + 未知码 + 无缓存 + `close()` 继续处理并保留 BUSY）与 `test_bench.CloseDeviceAgainstInstalledSdk`（真实新包 `IR_CloseDevice(0)==5`，无需硬件）；`test_purposes_l4.DetectorLinkCloseUncertain`（链路关闭 `IO_ERROR` ⇒ 审计可见、制冷机保持、`cleanup_error` 上报）。

---

# 第 5 章：开发环境搭建与构建部署手册

## 5.1 工具链基线（本机实测）

| 项目 | 基线配置 | 说明 |
|---|---|---|
| **编译器** | Visual Studio Community 2026（`C:\Program Files\Microsoft Visual Studio\18\Community`，MSVC `14.52.37025`） | `dll_frame` 用 x64 原生 MSVC；`dp100_bridge` 需安装 x64 **C++/CLI** 组件（构建脚本通过 `vswhere` 自动定位 `vcvars64.bat`） |
| **C++ 标准 / 构建器** | C++20，VS 内置 `cmake` / `ninja` | 需在 VS Developer 环境或脚本内调用，`CMakePresets.json` 提供 `windows` / `windows-release` |
| **.NET Framework** | v4.0–v4.8 Reference Assemblies | 用于编译 `dp100_bridge_clr.cpp`（`/clr /EHa`）及加载 `ATK-DP100DLL(x64).dll`（`.NET 4.0 x64`） |
| **Python 环境** | `D:\CS\py\.venv_3_12\Scripts\python.exe`（`Python 3.12.16`） | 依赖 `python/station/requirements.txt`：`PySide6`、`numpy`、`json5`（已移除 `pyserial`/`pythonnet`） |
| **两仓目录布局** | `…\sln\module\dll_frame` 与 `…\sln\module\dll_frame_use` 同级 | `station.json` 等按同级相对路径定位；SDK 绑定不再依赖 `dll_frame` 源码树 |
| **IR SDK 安装前缀** | `IRSDK_DIR`（或 `IR_SDK_ROOT`）指向已安装前缀 | 该前缀需含 `include/IR_*.h`、`bin/IR_station.dll`+`bin/IR_analysis.dll`、`bindings/python/irsdk`；也接受 `<prefix>/lib/cmake/IRSDK` 与 `<sdk>/bindings/python` 的 `pip install` |

```powershell
# 一次性安装工位 Python 依赖
cd D:\ProjectFile\ProjectFile_QDL\sln\module\dll_frame_use
& D:\CS\py\.venv_3_12\Scripts\python.exe -m pip install -r python/station/requirements.txt
```

## 5.2 `dll_frame` 构建与全量验收

```powershell
# 1) Windows x64 Debug 配置、构建与 CTest（需在 VS 开发者环境）
cd D:\ProjectFile\ProjectFile_QDL\sln\module\dll_frame
cmake --preset windows
cmake --build --preset windows
ctest --preset windows --output-on-failure

# 2) Windows x64 Release 全量验收（CTest 21/21 + dumpbin 导出/依赖 + 打包卫生 + 中文空格路径冒烟）
powershell -NoProfile -ExecutionPolicy Bypass -File .\tools\verify_windows.ps1 `
  -Configuration Release -PythonExe "D:\CS\py\.venv_3_12\Scripts\python.exe" -RequireClean
```

- Release 工位库在 `dll_frame/实验/build-release/bin/`。App 从该目录加载 `IR_station.dll` 和 `IR_analysis.dll`，并使用与库配套的官方 Python 绑定。`ir_run_recipe.exe` 和 `ir_capture_accept.exe` 是 SDK 独立工具。
- 本地开发调试无需洁净仓校验时，可省略 `-RequireClean`。

## 5.3 `dp100_bridge` 编译与 4 项门禁

```powershell
cd D:\ProjectFile\ProjectFile_QDL\sln\module\dll_frame_use

# 编译 Windows x64 C++/CLI 混合模式桥接 DLL 与原生探测宿主（默认 Release）
# SDK 前缀解析顺序：-SdkDir -> $env:IRSDK_DIR -> $env:IR_SDK_ROOT（缺失 include\IR_power_driver_abi.h 时报错并列出已检索路径）
powershell -NoProfile -ExecutionPolicy Bypass -File .\drivers\dp100_bridge\build_dp100_bridge.ps1 `
  -SdkDir '<IR SDK 安装前缀，例如 C:\irsdk_stage_1_8_0>'
# 编译期仅使用 /I"<prefix>\include" /I"<scriptDir>"：桥接侧不再引用 dll_frame 源码树或 third_party\nlohmann_json

# 门禁 1：原生探测进程加载指定 IR_station.dll 后零 CLR 加载校验（须传绝对路径以配合 LOAD_LIBRARY_SEARCH_DLL_LOAD_DIR 加载同目录 IR_analysis.dll）
.\drivers\dp100_bridge\build-release\dp100_native_probe.exe --check-no-clr `
  --sdk-station (Resolve-Path -LiteralPath '..\dll_frame\实验\build-release\bin\IR_station.dll').Path

# 门禁 2：Dp100SampleGate 回调门控（正常 / 孤立 / 超时 / 门控关闭期间的迟到回调丢弃）
.\drivers\dp100_bridge\build-release\dp100_native_probe.exe --test-gate

# 门禁 3：外部电源驱动描述符与静态预检校验（不打开 HID）
.\drivers\dp100_bridge\build-release\dp100_native_probe.exe --test-validate `
  .\drivers\dp100_bridge\build-release\ir_dp100_bridge.dll

# 门禁 4：实机只读探测（不改变电源输出状态；路径与序列号按本机实测填写）
.\drivers\dp100_bridge\build-release\dp100_native_probe.exe --probe-live `
  .\drivers\dp100_bridge\build-release\ir_dp100_bridge.dll `
  --dll "D:/Download/Compressed/【正点原子】DP100数控电源/2，上位机/ATK-DP100DLL(x64).dll" `
  --serial 1427A905 --timeout-ms 1500
```

> `dp100_native_probe.exe` 退出码约定：`0` = 通过，`2` = 未提供模式并打印用法，`1` = 检查失败（亦用于未知参数或 `--probe-live` 缺少 `--dll` / `--serial`）。

## 5.4 `dll_frame_use` 单测、冒烟与启动

当前测试套件按域拆分（共 **402** 个离线单测，全部零硬件）：

| 文件 | 覆盖域 |
|---|---|
| `test_sdk_binding.py` | 官方 `irsdk` re-export（`BINDING_SOURCE`、零 `ctypes.Structure`、`IRSDK_DIR` 前缀/CMake 布局发现）、结构体布局、导出函数约定、`IR_GetCaptureStats`、双点 NUC/仿射/闪元算子、追溯 5 字段哈希 |
| `test_bench.py` | 台架工作流（寄存器写入字节、批缓存复用、句柄收尾） |
| `test_detector_adapter.py` | L2 描述符驱动编码器：TC002A 与原版逐字节一致、S07-H1A 差异化编码、描述符校验、`slope_sign` 正/负/auto 收敛 |
| `test_app.py` | 角色绑定、共享设备、Qt 按钮接线、`write_uncertain` 与采集重试、保电重测 A-B-A |
| `test_phase1.py` | 配置/校验/三态模式、Hub 租约与依赖链、看门狗、隔离、黑体/DMM 人工确认 |
| `test_purposes.py` | 13 条二类测试目的离线跑通（合成 RAW → 真实 `IR_analysis.dll`） |
| `test_purposes_l4.py` | L4 `RestartPoint` 前置条件重放、`retest_purpose` 追溯落盘、`record_manual_review` 写回与校验 |
| `test_station_layers.py` | L3 零 Qt 隔离（子进程阻断 PySide6）、`app` 向后兼容 re-export、headless `gui` 目的/复核冒烟 |

```powershell
cd D:\ProjectFile\ProjectFile_QDL\sln\module\dll_frame_use

# 1) 全量离线单测（402 个，当前基线全部通过；建议带 IRSDK_DIR 指向已安装前缀）
$env:IRSDK_DIR = '<IR SDK 安装前缀>'
& D:\CS\py\.venv_3_12\Scripts\python.exe -m unittest discover -s python/station -p "test_*.py" -v

# 2) 无界面 GUI 冒烟（offscreen，不触碰硬件）
$env:QT_QPA_PLATFORM="offscreen"
& D:\CS\py\.venv_3_12\Scripts\python.exe python/station/gui.py --smoke     # L3.5 壳
& D:\CS\py\.venv_3_12\Scripts\python.exe python/station/app.py --smoke     # 兼容壳

# 3) 零 Qt 核心直跑（不加载 PySide6）
& D:\CS\py\.venv_3_12\Scripts\python.exe -c "import sys; sys.path.insert(0, 'python/station'); import station_core, purposes.common"

# 4) 启动工位 GUI（推荐使用本地副本 station.local.json，已 .gitignore）
Copy-Item station.json station.local.json
& D:\CS\py\.venv_3_12\Scripts\python.exe python/station/gui.py --station station.local.json
```

## 5.5 官方 `irsdk` 绑定、`IRSDK_DIR` 与双工位验收脚本

**绑定来源（唯一真相源在 SDK 侧）**：

- `python/station/sdk_binding.py` 不再声明任何 `ctypes.Structure` 或签名表，而是从官方 `irsdk` 包 re-export 全部结构体/枚举/常量/`EXPECTED_SIZES`/`verify_struct_sizes`/`STATION_SIGNATURES`/`ANALYSIS_SIGNATURES`/`STATION_EXPORTS`/`ANALYSIS_EXPORTS`/loader，仅保留工位应用短名（`Geometry`/`Array`/`Source`/`Stamp`/`Batch`/`Dmm`/`PowerReading`/`BlackbodyReading`/`CaptureStats`/`DRIVER_KINDS`/`_call_analysis`/`STRUCT_SIZES`）与追溯字段；`sdk_binding.BINDING_SOURCE == "irsdk"` 可用于报告自证。
- `irsdk` 发现顺序：① 已在 `sys.path` 上（推荐 `python -m pip install <sdk-prefix>/bindings/python`）；② `$IRSDK_DIR` / `$IR_SDK_ROOT`（支持 `<root>/bindings/python`、`<pkg>/cmake` 与 `<prefix>/lib/cmake/IRSDK` 两种 CMake 布局）；③ 环境变量都未设置时的兼容回退 `<本仓>/../dll_frame/bindings/python`。三者均不可用时报 `ImportError` 并提示 `IRSDK_DIR` / pip 安装。
- SDK DLL 目录解析（`sdk_binding.default_sdk_dir()`）：**单一权威 = 官方** `irsdk.resolve_sdk_library_dir()`，顺序 `IR_SDK_LIB_DIR` → `IR_SDK_BIN_DIR` → `IRSDK_DIR` → `IR_SDK_ROOT` → 官方包相对安装布局，最后才是 `dll_frame/实验/build-release/bin` 开发回退。App 只保留绑定 bootstrap、显式 `sdk_dir` 严格拒错（`_requested_library_dir`）与开发回退；**不复制** CMake 文件形状路由。`station.json` 未写 `sdk_dir` 时 `Bench` 也走同一回退，因此只要设置 `IRSDK_DIR` 即可运行。
- 显式 `sdk_dir`（`station.json` / `Bench({...})`）为权威值：若该目录不含 `IR_station`+`IR_analysis`，直接报 `FileNotFoundError`，**不会**静默改用 `IRSDK_DIR` 指向的另一个 SDK（避免追溯版本与实载 DLL 不一致）。

```powershell
$env:IRSDK_DIR = '<IR SDK 安装前缀>'
# 安装官方绑定（可选；只需一次，之后 IRSDK_DIR 可不再设置）
& D:\CS\py\.venv_3_12\Scripts\python.exe -m pip install "$env:IRSDK_DIR\bindings\python"

# 双工位虚拟 HIL 验收（先启动：simulators/ir_virtual_station.py --mode serial-map）
# 专用虚拟 HIL 配置：<virtual-hil>\station.split-pcn.json / <virtual-hil>\station.fpa-dcn.json
& D:\CS\py\.venv_3_12\Scripts\python.exe tools/verify_dual_station.py split '<virtual-hil>\station.split-pcn.json' `
  --control-port 29101 --output runs/verification.split.json
& D:\CS\py\.venv_3_12\Scripts\python.exe tools/verify_dual_station.py fpa '<virtual-hil>\station.fpa-dcn.json' `
  --control-port 29101 --output runs/verification.fpa.json

# 多系统虚拟 HIL 配置（如 <virtual-hil>\station.dual-virtual.json）同样可用 --system-id 选系统：
& D:\CS\py\.venv_3_12\Scripts\python.exe tools/verify_dual_station.py split '<virtual-hil>\station.dual-virtual.json' `
  --system-id split_station --control-port 29101

# 注意：config/bench.example.jsonc 是**实机**双系统模板（探测器 COM5 + FX3 直连），不得传给本脚本：
#   check_virtual_config 要求虚拟串口映射 COM16/COM17、COM14/COM15、COM10 与 TCP 2101。
```

> `tools/verify_dual_station.py` 默认以仓库根（`Path(__file__).resolve().parents[1]`）为应用根，从 `station_core` 导入 `Station`/`load_station`（`--system-id` 透传为 `load_station(..., system_id=...)`）、从 `sdk_binding` 导入 `PowerReading`，并对 `127.0.0.1` 控制面显式绕过 HTTP 代理（`urllib.request.build_opener(ProxyHandler({}))`）。所有校验均以 `_require(condition, message)` 抛 `RuntimeError` 实现，**不使用 `assert`**，因此 `python -O` 无法剔除虚拟 HIL / 断电安全检查。

---

# 第 6 章：实机联调 SOP、安全操作规程与故障排查表

## 6.1 启动前设备独占释放（强制）

1. 关闭现役 `FPA测试上位机-v1.1.3` 及任何残留 CLI/Python 进程，确认 **`COM5`（CP210x 探测器串口）** 与 **`FX3`（`USB\VID_04B4&PID_00F9` DirectShow 采图卡）** 均已释放。
2. 启动 `app.py` 后，先点击「刷新设备读数」，确认 `detector_power` / `cooler_power` 设定与 `station.json` 中 `expected_*` 一致（默认 `12.00 V / 2.000 A`）、DMM6500 读数约 `0.96 V`。
3. 再执行「按配置初始化并取图」。
4. 切换回原 FPA 上位机或原生 `ir_run_recipe.exe` 前，必须先关闭本工位以释放全部 SDK 与仪器句柄（GUI 与 CLI 实机分时运行）。

## 6.2 双路主动上下电顺序铁律（严禁调换）

**关断顺序**：
1. 释放探测器链路：先关闭 `FX3`，再关闭 `COM5`（`release_detector()` 自动执行）；
2. 关 `detector_power`（探测器供电）；
3. 关 `cooler_power`（制冷机供电）。

**上电顺序**：
1. 先开 `cooler_power` 并回读核对（`hil_accept_step4.py` B1 额外等待 `2.0 s` 并读 DMM）；
2. 再开 `detector_power`；
3. 等满 `detector_boot_wait_sec = 4 s`；
4. 执行完整 6 步初始化（`voltage → clock → config → timing → sample → phase`），25 条命令全部收到 ACK。

> 代码仅在切换 `detector_power` 输出时自动先执行 `release_detector()`（先关 `FX3` 再关 `COM5`）；`cooler_power` 与 `detector_power` 之间的上下电先后顺序由操作员与 `hil_accept_step4.py` 遵守，工位代码目前不做双电源硬互锁（如需强制互锁可作为后续改进项）。严禁在重新上电后跳过 4 s 等待或直接用「单步重跑」代替完整初始化。

## 6.3 保电重测检查项

- 连续测点切换（如 `1000 µs → 5000 µs → 重测 1000 µs`）期间，只修改 `settings` 并重发目标步骤，不得操作电源关断按钮。
- 机器判据：重测段前后比对 `result.json` 中的 `power_commands`（或 `station.supply(role).power_off_commands`），两路关断命令增量必须严格为 `{"detector_power": 0, "cooler_power": 0}`。

## 6.4 全量实机 HIL 验收 SOP（`hil_accept_step4.py`）

**前置条件**：
- `dll_frame/实验/build-release/bin/` 与 `dll_frame_use/drivers/dp100_bridge/build-release/ir_dp100_bridge.dll` 已构建；
- `dll_frame/examples/data/tc002a_640/`（Case A 回放用）与 `dll_frame/simulators/ir_sim_devices.py`（黑体 TCP 模拟器）存在；
- 目标磁盘可用空间 **`> 1 GiB`**（10×100 帧 RAW16 占 `655,360,000 B` = `625 MiB`）；
- 原 `FPA测试上位机-v1.1.3` 已关闭。

```powershell
cd D:\ProjectFile\ProjectFile_QDL\sln\module\dll_frame_use
& D:\CS\py\.venv_3_12\Scripts\python.exe python/station/hil_accept_step4.py
```

默认脚本依次执行初始只读快照、Station 只读 Case A（不再调用原生 Recipe CLI）和 Case B；模拟插件 `power_output`/`off_after_run`/`cleanup` 契约由 SDK CTest（`power_tcp`、`virtual_station_hil`、`recipe_flow`）覆盖，App 只在 `hil_summary.json` 中写入指针字段 `case_a_mock_power_write`（`engine=sdk-ctest`、`executed_here=false`、`covered_by=[...]`），不重复执行也不声明通过。Case B 验证双路切电与恢复、模拟黑体失稳后重新达稳，以及 10 批 × 100 帧保电实采，最后恢复初始供电并写入 `hil_summary.json`。

使用 `--case-a-it6332a` 时，只执行 Station/Bench 双通道只读验收。共享电源角色必须为 `attach`。可选 DMM 在 RAW16 回放前读回，两帧回放后再核对两路输出状态。此模式在 `hil_summary.json` 中写入 `case_a_it6332a_station`。

## 6.5 典型故障排查表

| 症状 / 报错 | 根因 | 处置措施 |
|---|---|---|
| `COM5` 打开失败 / `拒绝访问` | 原 `FPA测试上位机-v1.1.3` 或残留工位进程占用串口 | 关闭原上位机与残留 Python 进程；必要时重新插拔 CP210x 确认端口号 |
| `FX3` 打不开或采集 0 帧 | DirectShow 设备被原上位机占用 | 同上，核对 `station.json` 中 `"camera": "FX3"` |
| SDK 原生 CLI 报 `recipe check status=10 (IR_UNSUPPORTED) ... does not support power_set` | **预期静态拦截**：DP100 / UDP6730 仅声明 `READ \| OUTPUT` 能力 | 原生配方可使用 `power_read` 和 `power_output`。电压与限流在设备面板预设，工位用 `expect_rating` 核对 |
| `--probe-live` 报 `--probe-live requires --dll and --serial` | 使用了错误的位置参数写法 | 改为 `--probe-live <bridge.dll> --dll <vendor.dll> --serial <sn>` |
| `--check-no-clr` 失败 | 核心双库或原生宿主意外拉入 `clr.dll` / `mscoree.dll` | 立即排查新增 DLL 依赖，严守核心双库零 CLR 红线 |
| DP100 超时后读回旧值或偶发崩溃 | 厂商托管异步回调迟到或关闭竞态 | 执行 `--test-gate` 验证 `Dp100SampleGate` 与 `Dp100Receiver` 托管锁，确认关闭先解绑事件再 `Detach()` |
| `uniform_frame_indices` 非空（完全同值帧） | 过渡弃帧 `discard` 不足或时序参数不稳 | 将 `discard` 保持 `>= 12`，核对 `integration_us` / `frame_hz` / `empty_us` 组合 |
| `IR_WaitBlackbodyStable (7) Blackbody did not stabilize` | 温度超出 `tolerance_c`、稳定标志未置位或超时偏短 | 检查模拟器/真机 TCP 连通性与 `tolerance_c` / `stable_window_ms` / `timeout_ms` |
| 报错 `上一次寄存器写入状态未知`（`failure_category=write_uncertain`） | `write_uncertain` 已置位禁止盲试（写入失败当次 `station_state` 为 `AWAITING_RETEST_DECISION`，后续被拦截的 `run()` 中 `station_state` 会回到 `READY` 但 `write_uncertain` 仍为 `true`） | 人工确认后在 GUI 走完整初始化（`acknowledge_uncertain=True`）保电恢复，或按 6.2 切电重启 |
| `请先在设备上确认设定为 12.00 V、2.000 A` | 设备实际设定偏离 `expected_*` 超出 `±0.05 V` / `±0.02 A` | 在电源面板核对设定值或同步更新 `station.json` 中 `expected_*` |
| `detector_power 输出未开启` | 预检发现探测器供电处于关闭状态 | 按 6.2 顺序开启制冷机与探测器电源并等满 4 s |
| `Insufficient disk space` | 磁盘余量 `<= 1 GiB` | 归档或清理已 `.gitignore` 的 `runs/` 目录 |
| `CDLL` 找不到 `IR_station.dll` | 未设 `IRSDK_DIR` / `IR_SDK_BIN_DIR`，且 `sdk_dir` 指向未构建目录（默认 Release） | 设置 `IRSDK_DIR` 指向已安装前缀，或在 `station.local.json` 指向 `build-debug/bin`；显式 `sdk_dir` 不含 DLL 时故意报错而非静默切换 SDK |
| DMM6500 读数异常或为空 | NI-VISA Runtime 未装或 `visa_resource` 地址不符 | 核对 `USB0::0x05E6::0x6500::04642754::INSTR` 与二极管档状态（稳态约 `0.962 V`） |

---

# 第 7 章：回归验证与交接验收 Checklist

## 7.1 交付验收清单

### A. `dll_frame`（IR SDK 核心）
- [ ] Debug 预设 `cmake --preset windows` / `cmake --build --preset windows` / `ctest --preset windows --output-on-failure` 全绿。
- [ ] Release 全量验收 `verify_windows.ps1 -Configuration Release -PythonExe "D:\CS\py\.venv_3_12\Scripts\python.exe" -RequireClean` 通过：**21/21 CTest**（含 `ir_test_power_driver`）、`dumpbin` 导出与零 Debug CRT 依赖、版本元数据、`package_sdk.py` 卫生校验、中文空格路径解压冒烟。
- [ ] `dll_frame` 工作区完全干净，未混入任何 `optmeas-usb`、`D:\`、`C:\Users\` 等跨仓内部文档或引用。

### B. `dp100_bridge`（外部电源桥接层）
- [ ] `build_dp100_bridge.ps1 -SdkDir '<IR SDK 安装前缀>'` 成功构建 `ir_dp100_bridge.dll` 与 `dp100_native_probe.exe`（编译期只有 `-I<prefix>\include -I<scriptDir>`，无 `dll_frame` 源码树、无 `third_party/nlohmann_json`）。
- [ ] 4 项门禁全绿：`--check-no-clr --sdk-station (Resolve-Path -LiteralPath '..\dll_frame\实验\build-release\bin\IR_station.dll').Path`、`--test-gate`、`--test-validate …`（含转义/`\uXXXX`/`\u0000`/尾部垃圾/浮点或布尔 `timeout_ms`/前导零/重复键等负例）、`--probe-live … --dll … --serial 1427A905`。

### C. `dll_frame_use`（工位应用）
- [ ] `IRSDK_DIR`（或 `pip install <sdk>/bindings/python`）可用，`sdk_binding.BINDING_SOURCE == "irsdk"` 且 `sdk_binding.py` 内零 `ctypes.Structure`。
- [ ] `python -m unittest discover -s python/station -p "test_*.py" -v` **402/402** 通过（见 5.4 表：L1/L2/L3/L3.5/L4 分域套件）。
- [ ] `python/station/gui.py --smoke` 与 `python/station/app.py --smoke` 退出码均为 `0`（`QT_QPA_PLATFORM=offscreen`）。
- [ ] GUI 实机启动后「刷新设备读数」正常显示双路 `12.00 V / 2.000 A` 与 DMM `~0.96 V`。
- [ ] `runs/`、`station.local.json`、`drivers/*/build*/`、`.vscode/` 均被 `.gitignore` 排除。

### D. HIL 实机全量验收（`hil_accept_step4.py`）
- [ ] Case A：Station 先完成两路输出状态与 DMM 只读采样，再回放两帧 RAW16。核对前后两路 `enabled` 一致和 `case_a_station.capture.status == "ok"`。
- [ ] Case A-mock（SDK CTest 归属）：纯模拟 `power_output(off_after_run)` 的 `COMPLETED/0`、`command_ok=true`、取消/清理与产品生命周期拒绝由 SDK `power_tcp` / `virtual_station_hil` / `recipe_flow` 覆盖；App Step4 只写指针字段，不重复执行。
- [ ] Case B1：双路切电全序恢复后 8 帧有效、`uniform_frame_indices == []`。
- [ ] Case B2：黑体失稳必超时；重达稳后 `capture_started_mono_ns >= blackbody.stabilized_mono_ns`，`blackbody.source == "simulated"`。
- [ ] Case B3：`total_batches == 10`、`total_valid_frames == 1000`、`total_raw_bytes == 655,360,000`、`reused_pixel_buffer_count == 1`、`power_off_commands_delta_during_b3 == {"detector_power": 0, "cooler_power": 0}`。
- [ ] Case B4：`restore_errors == []`，终态电源回读与初始状态一致。
- [ ] 最终交接报告中 `versions.dll_frame_commit` 与 `versions.dll_frame_use_commit` **不含 `-dirty`**，且显式标注黑体来源为模拟。

## 7.2 既有 HIL 实测参考与当前未闭环事项

> **既有参考归档**：`runs/hil_step4_20261127-141809/hil_summary.json`（耗时 `57.5 s`，10 批 / 1000 帧 / `625 MiB`，`off_delta = {0, 0}`，`restore_errors = []`）运行于审查修复前的 `bf22202-dirty` / `07f78fa-dirty` 基线，**仅作历史对照，不可直接当作最新提交的最终验收报告**。

**交接前待闭环清单**：
1. **远端同步确认**：交接前在 `dll_frame` 与 `dll_frame_use` 均执行 `git fetch --all && git status -sb`，确认最新提交（含 `dll_frame_use` 新增的 `docs/CROSS_REPO_CONTEXT.md`、`docs/HANDOFF_DEV_GUIDE.md` 与 `README.md` 更新）已提交并推送到远端。
2. **最新干净提交重跑 `hil_accept_step4.py`**：在 `dll_frame@1c5c7a3` 与 `dll_frame_use` 交接提交上补跑一次完整 10×100 + 双路切电 HIL，产出无 `-dirty` 标记的 `hil_summary.json`。
3. **尚未实机验收的硬件与平台**：
   - 实验室真实黑体（DCN1000 / PCN7-LT）；
   - 实验室 IT6332A 单机双通道实机共享会话；
   - Linux x86_64 实机编译、V4L2 采集与串口联调；
   - PCIe-1433 NI-IMAQ（预留 `IR_NI_IMAQ = 4`，当前返回 `IR_UNSUPPORTED`）。
4. **待按需迁移的上层产线业务**：`phase_scan`、`rms_scan`、`gpol_scan`、`power_consumption_test` 及 5 小时温漂逐点归档（参见第 4.6 节与《二类生产测试程序流程.xlsx》）。
