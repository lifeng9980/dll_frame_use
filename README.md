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
