# 红外探测器工位

Windows x64 下调用 `dll_frame` 的 PySide6 工位界面。SDK Release DLL 默认从相邻仓库的构建目录加载。

```powershell
& D:\CS\py\.venv_3_12\Scripts\python.exe -m pip install -r python/station/requirements.txt
& D:\CS\py\.venv_3_12\Scripts\python.exe python/station/app.py
```

- `python/station/` 存放工位界面、设备适配和相关测试。其他 Python 项目可放在 `python/` 下的独立目录。
- `station.json` 保留旧版 `power_devices` / `power_roles` 格式（入口加载时仍可读取并一次性归一）；新组态推荐参考 `station.example.json`，使用统一的 `devices`（含 `driver` 与显式 `connection.type`）和 `roles`（电源角色含 `channel`）。可以复制为 `station.local.json`，用 `python/station/app.py --station station.local.json` 启动。相对路径以工位配置所在目录为准。
- 电源统一经 `IR_station.dll` C ABI 访问：UDP6730 使用原生串口 SCPI（COM6），DP100 使用 `drivers/dp100_bridge/build_dp100_bridge.ps1` 编译的 Windows x64 C++/CLI 桥接 DLL（`ir_dp100_bridge.dll`）加载厂商程序集。开启输出前，两路额定设定应为 12.00 V / 2.000 A。DMM6500 通过 NI-VISA 读取二极管电压。
- 实机初始化前，在原 FPA 上位机释放 COM5 和 FX3。点击“刷新设备读数”可确认供电与 DMM，再点击“按配置初始化并取图”。切换 `detector_power` 角色输出时会释放 COM5 和 FX3；重新上电后，初始化会等到 `detector_boot_wait_sec` 届满，再打开设备。
- 可选中相位等单个步骤再次执行，保持供电并复用连接，清队列并丢弃过渡帧后重采。每次尝试在预检前即创建唯一归档目录并写出诊断 `result.json`；关闭界面释放 SDK 和仪器句柄。
- 每次采集在 `runs` 下生成唯一目录，包括 RAW16、帧索引、探测器配置快照和诊断结果。均匀帧的索引记录在 `result.json`。可给工位配置加入 `raw_source` 指向一份 SDK RAW16 回放目录，用“采集并保存一批”离线复算。
- 黑体未安装，界面提供成像与批次统计。当前时域噪声使用总体标准差。DMM 读数为二极管电压。

在仓库根目录运行工位测试。

```powershell
& D:\CS\py\.venv_3_12\Scripts\python.exe -m unittest discover -s python/station -v
```

针对共享多路 `it6332a` 的原生 CLI 只读验收（仅 `--check` 校验 `power_set` 能力，实际 `--run` 只读两路通道与可选 DMM/RAW）：

```powershell
& D:\CS\py\.venv_3_12\Scripts\python.exe python/station/hil_accept_step4.py --station station.example.json --case-a-it6332a
```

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
