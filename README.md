# 红外探测器工位

Windows x64 下调用 `dll_frame` 的 PySide6 工位界面 + 零 Qt 工位核心 + 二类生产测试目的。SDK DLL 与 ctypes 绑定均来自**已安装的 IR SDK 前缀**（`IRSDK_DIR` / `IR_SDK_ROOT`，或 `pip install <sdk>/bindings/python`）；未设置时回退到相邻仓库的 Release 构建目录。

```powershell
& D:\CS\py\.venv_3_12\Scripts\python.exe -m pip install -r python/station/requirements.txt
& D:\CS\py\.venv_3_12\Scripts\python.exe python/station/gui.py     # 等价于 python/station/app.py
```

## 分层模块（`python/station/`）

| 层 | 模块 | 职责 |
|---|---|---|
| L1 | `sdk_binding.py`、`bench.py` | 官方 `irsdk` 绑定的 re-export（零重复 `ctypes.Structure`/签名表）、设备句柄与批次缓存、采集批次；`bench.commands()`/`VOLTAGES` 仅为 `detector_adapter` 的瘦兼容委托 |
| L2 | `detector_adapter.py` + `config/features/*.jsonc` | 面阵特性描述符驱动的探测器线协议编码（TC002A 与 S07-H1A 两套描述符，含 `response_slope_sign`） |
| L3 | `station_core.py` | **零 PySide6** 核心：安全锁、单线程采集归属、上下电依赖链、`Station.run()` 状态机、`write_uncertain` 恢复守卫、追溯字段落盘 |
| L3.5 | `gui.py` | 薄 PySide6 壳：预览/曲线/手动控制/二类测试目的入口/人工判定复核面板 |
| L4 | `purposes/` | 13 条二类测试目的、`RestartPoint` 显式重测契约、`record_manual_review` 人工判定写回 |
| 兼容壳 | `app.py` | 仅 re-export `station_core` + `gui`（`app.Station is station_core.Station`、`app.Window is gui.Window`），旧脚本与测试无需修改 |

已接入的 SDK C ABI：

- **设备/采集**：`IR_OpenDevice`、`IR_SetDetectorRegister`、`IR_SetDetectorGpol`、`IR_MeasureDetectorCurrent`、`IR_WaitPowerCurrentStable`、`IR_OpenFrames`/`IR_ReadFrames`/`IR_TryReadLatestFrame`、`IR_GetCaptureStats`、`IR_SetFrameQueueCapacity`、`IR_RequestStop`、`IR_StopFrames`。
- **算法（`IR_analysis.dll`）**：`IR_FrameStatistics`、`IR_MapSummaryF64`、`IR_BuildTwoPointNucF64`、`IR_ApplyAffineMapF64`、`IR_Noise3DComputeFramesDn`、`IR_Noise3DBuildCalibDn`、`IR_FlickerDetect`。
- **追溯字段**：`sdk_station_version`、`sdk_analysis_version`、`sdk_abi_version`、`sdk_build_id`、`sdk_version_error`、`sdk_dir`、`station_config_hash`（另有 `detector_profile_hash`/`statistics_mode`），统一由 `sdk_binding.traceability_metadata()` 写入 `result.json` 与目的 `summary.json`；SDK 加载失败时保留 `sdk_version_error`，两个构建标识为 `null`。
- **写不确定守卫**：寄存器写入失败置 `write_uncertain`；只有覆盖全部初始化步骤的 `run(..., acknowledge_uncertain=True)` 才能清除，缺步即 fail-closed 保留不确定态。

## IR SDK 前缀与官方 `irsdk` 绑定

- ABI 唯一真相源是 SDK 自带的 `irsdk` 包：`python/station/sdk_binding.py` 只做 re-export（`BINDING_SOURCE = "irsdk"`），并用 `test_sdk_binding.py` 断言“零重复结构体/签名表”。
- `irsdk` 发现顺序：① 已在 `sys.path`；② `IRSDK_DIR` / `IR_SDK_ROOT`（支持 `<root>/bindings/python`、`<pkg>/cmake`、`<prefix>/lib/cmake/IRSDK`）；③ 环境变量都没设时才回退 `<本仓>/../dll_frame/bindings/python`。
- SDK DLL 目录（未写 `sdk_dir` 时）：由官方 `irsdk.resolve_sdk_library_dir()` 单点解析，顺序为 `IR_SDK_LIB_DIR` → `IR_SDK_BIN_DIR` → `IRSDK_DIR` → `IR_SDK_ROOT` → **官方包相对安装布局**，最后才是相邻 `dll_frame/实验/build-release/bin` 开发回退；`station.json` 写了的 `sdk_dir` 为权威值（目录内缺 DLL 即报错，不静默换 SDK）。CMake 包请用**目录**形式（`<prefix>/lib/cmake/IRSDK` 或 `<archive>/cmake`）；`IRSDKConfig.cmake` **文件**路径需配对带文件形状支持的 SDK loader（ac12652 及更早会自动落到包相对目录，故此处不复制该路由）。

```powershell
$env:IRSDK_DIR = 'C:\path\to\irsdk_stage_1_8_0'          # 已安装前缀（含 include/ bin/ bindings/python/）
& D:\CS\py\.venv_3_12\Scripts\python.exe -m pip install "$env:IRSDK_DIR\bindings\python"   # 可选：安装官方绑定

# 双工位虚拟 HIL 验收（先启动 ir_virtual_station.py --mode serial-map；用专用虚拟工位配置）
& D:\CS\py\.venv_3_12\Scripts\python.exe tools/verify_dual_station.py split '<virtual-hil>\station.split-pcn.json'
& D:\CS\py\.venv_3_12\Scripts\python.exe tools/verify_dual_station.py fpa '<virtual-hil>\station.fpa-dcn.json'
```

> `config/bench.example.jsonc` 是**双系统实机**模板（探测器 `COM5` + FX3 直连），**不得**传给 `tools/verify_dual_station.py`：其 `check_virtual_config` 要求虚拟串口映射 `COM16`/`COM17`、`COM14`/`COM15`、`COM10` 与 TCP `2101`，实机端点会直接报错。需 `--system-id` 选系统的多系统配置请用 `<virtual-hil>\station.dual-virtual.json` 配 `--system-id split_station|fpa_station`。
> `tools/verify_dual_station.py` 的每项检查均走 `_require(...)`（`RuntimeError`），`python -O` 不会剔除虚拟 HIL 与断电安全检查。

## 工位使用

- `station.json` 保留旧版 `power_devices` / `power_roles` 格式（入口加载时仍可读取并一次性归一）；新组态推荐参考 `station.example.json`，使用统一的 `devices`（含 `driver` 与显式 `connection.type`）和 `roles`（电源角色含 `channel`）。可以复制为 `station.local.json`，用 `python/station/gui.py --station station.local.json` 启动。相对路径以工位配置所在目录为准。
- 电源统一经 `IR_station.dll` C ABI 访问：UDP6730 使用原生串口 SCPI（COM6），DP100 使用 `drivers/dp100_bridge/build_dp100_bridge.ps1 -SdkDir '<IR SDK 前缀>'` 编译的 Windows x64 C++/CLI 桥接 DLL（`ir_dp100_bridge.dll`）加载厂商程序集；桥接侧 JSON 由自带的 `dp100_json.h`（严格 RFC 8259、原始 UTF-8 字节序列校验、完整 `int64_t` 整数范围、深度上限 64、零外部头文件）解析，编译期只需 `-I<prefix>\include -I<scriptDir>`。开启输出前，两路额定设定应为 12.00 V / 2.000 A。DMM6500 通过 NI-VISA 读取二极管电压。
- 实机初始化前，在原 FPA 上位机释放 COM5 和 FX3。点击“刷新设备读数”可确认供电与 DMM，再点击“按配置初始化并取图”。切换 `detector_power` 角色输出时会释放 COM5 和 FX3；重新上电后，初始化会等到 `detector_boot_wait_sec` 届满，再打开设备。
- 可选中相位等单个步骤再次执行，保持供电并复用连接，清队列并丢弃过渡帧后重采。每次尝试在预检前即创建唯一归档目录并写出诊断 `result.json`；关闭界面释放 SDK 和仪器句柄。
- 每次采集在 `runs` 下生成唯一目录，包括 RAW16、帧索引、探测器配置快照和诊断结果。均匀帧的索引记录在 `result.json`。可给工位配置加入 `raw_source` 指向一份 SDK RAW16 回放目录，用“采集并保存一批”离线复算。
- 黑体未安装，界面提供成像与批次统计。当前时域噪声使用总体标准差。DMM 读数为二极管电压。
- **不隐式仿真**：`live` 目标要求真实/人工黑体（`roles.blackbody`，`source=real` 或 `mode=manual`）。工位无黑体、或黑体来源被标为 `simulated`/`replay` 时，需要黑体的测试目的会在**任何上电/串口写之前**被拒绝；仿真黑体只能通过显式 `hil` 目标启用。

## 二类测试目的（L4）

- 界面「二类测试目的」面板可勾选并运行单条目的或整套 13 条目的（`purposes/`），目标三选一：`sim-fpa`（全虚拟，默认）、`live`（真实台架 + 真实/人工黑体）、`hil`（真实探测器/FX3/电源 + 进程内仿真黑体）。`live`/`hil` 会二次确认（目的使用独立的 purpose-scoped `Station`，与工位会话分时互斥）。
- `live` 不自动降级为 HIL：黑体缺失或来源为 `simulated`/`replay` 时，p01–p09/p12 在任何上下电/串口写之前即被拒绝；p10/p11 只有在归档校验通过时做纯离线复算（不上下电、不静默补采）；p13 停机永远允许，并保持先探测器后制冷机的有序关断。
- 每个 `summary.json` 的 `meta` 记录 `measurement_class`（`live`/`hil`/`simulation`/`analysis`/`maintenance`）、`blackbody_source`、`counts_as_live_measurement`；`hil` 与仿真结果不计作实机测量。
- 一条目的整个测量（含安全收尾）由单一执行所有者（线程 + 本次运行）预留：其它线程的电源/寄存器/采集/句柄写入口立即被拒，状态查询与取消仍可用；配置了 `raw_source` 的回放工位会被正式 `live`/`hil` 目预检拒绝（停机与离线复算除外）。
- 失败重测使用 `purposes.common.RestartPoint` + `retest_purpose()`：**不假定硬件可逆回退**，重新采集前按声明重放功率状态/上电等待/黑体达稳/GPOL/timing，并把 `restart_point`、`retest_of`、`restart_applied` 同时写入 `summary.json` 与 `state.json`（含 `restart_history` 审计）。
- `find_integration_for_target(..., slope_sign="auto")` 先探测响应极性再二分：正斜率模拟器（S07-H1A，`+1`）与负斜率真实 TC002A（`-1`）都能收敛。
- p01/p02 目视与 RMS 人工结论经 `purposes.common.record_manual_review(summary_path, decision=..., operator=..., note=...)` 写回 `manual_review` 与 `manual_review_history`；界面「人工判定复核」面板直接调用该接口。

在仓库根目录运行工位测试（当前 402 个离线单测，零硬件；建议先设 `IRSDK_DIR`）。

```powershell
& D:\CS\py\.venv_3_12\Scripts\python.exe -m unittest discover -s python/station -p "test_*.py" -v
```

无头冒烟（不触碰硬件）：

```powershell
$env:QT_QPA_PLATFORM="offscreen"
& D:\CS\py\.venv_3_12\Scripts\python.exe python/station/gui.py --smoke
& D:\CS\py\.venv_3_12\Scripts\python.exe python/station/app.py --smoke
```

默认产品 Case A（DP100/UDP6730 或任意探测器/制冷机电源组合）由 Station 只读路径执行：读取两轨输出状态（严格布尔 `enabled`）、采集前读回 DMM（必须配置 DMM 角色）、回放固定两帧 RAW16，复核两轨状态未变且未持写租约；汇总字段为 `hil_summary.json` 中的 `case_a_station`，不再调用原生 Recipe CLI，也不伪造 `COMPLETED`/`cleanup_status`。

两路共用一台 `it6332a` 时，可用 `--case-a-it6332a` 单独执行只读验收。共享电源角色必须配置为 `attach`。Station/Bench 读取两轨输出状态和可选 DMM，回放两帧 RAW16，并复核两轨输出状态。结果归档为 `result.json`，汇总字段为 `hil_summary.json` 中的 `case_a_it6332a_station`。

```powershell
& D:\CS\py\.venv_3_12\Scripts\python.exe python/station/hil_accept_step4.py --station station.example.json --case-a-it6332a
```

- Step4 的模拟插件 `power_output` / `off_after_run` / `cleanup` 契约归 SDK CTest（`power_tcp`、`virtual_station_hil`、`recipe_flow`）；App 脚本只在 `hil_summary.json` 写入 `case_a_mock_power_write` 指针字段（`engine=sdk-ctest`、`executed_here=false`），不重复执行也不声明通过。

- 跨仓研发上下文、在环硬件（HIL）实测基线与未闭环事项见 [CROSS_REPO_CONTEXT.md](docs/CROSS_REPO_CONTEXT.md)。
- 面向接手研发与测试工程师的可交接开发手册见 [HANDOFF_DEV_GUIDE.md](docs/HANDOFF_DEV_GUIDE.md)。

## 实机安全规程（Stage 1 补充）

### 混合供电拓扑规则（共享制冷机 + 非共享/未绑定探测器电源）

- `cooler_power.shared: true`，而 `detector_power` 为 `shared: false` 或未绑定设备时，BenchHub **拒绝**为该制冷机签发软件租约，返回 `409 Shared cooler cannot hold a software lease without a configured Hub detector supply`。
- 原因：Hub 无法核验探测器通道是否已断电，软件自动收尾会违反"先断探测器、后断制冷机"的顺序铁律。
- 处置：把该角色改为 `mode: manual`（或 `attach`），由现场负责人按 **detector_power → cooler_power** 顺序人工断电并回读确认；**不得**通过配置绕过此限制。
- 已配置静态 `roles` 拓扑的 Hub 同时拒绝客户端自带的 `depends_on` 覆盖（`403 Client cannot override configured Hub power topology`）；仅当 Hub 未配置任何静态角色（纯动态测试组态）时才允许客户端声明依赖。

### BenchHub 崩溃/重启后的隔离恢复 SOP

1. 只读检查：`GET /pv`（带 `X-Hub-Token`）查看 `isolations`、`pending`、`ledger_ok`；`GET /health` 确认 `ok: true` 且 `storage_error: null`。
2. 确认现场安全后，按 **先探测器（`detector_power`）、后制冷机（`cooler_power`）** 的顺序逐个解除隔离：`POST /admin/clear_isolation`（需 `IR_BENCH_HUB_ADMIN_TOKEN`），body 形如 `{"resource_type":"power","device_id":"<设备>","channel":<探测器通道>}`；返回 `{"cleared":true}` 后再处理制冷机通道。Hub 会对上游依赖通道做回读校验，未确认 OFF 时返回 `423`。
3. 重新申请租约并执行有序关断（`detector_power` 先、`cooler_power` 后），或把角色切为 `manual` 交由人工收尾；黑体设回待机 **25 °C** 并确认实测温度进入容差。
4. 全程保持 Hub 运行；若 Hub 无法恢复，先断电再重启 Hub（重启会把残留租约标记为隔离，不会自动上电）。
