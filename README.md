# 红外探测器工位

Windows x64 下调用 `dll_frame` 的 PySide6 工位界面。SDK Release DLL 默认从相邻仓库的构建目录加载。

```powershell
& D:\CS\py\.venv_3_12\Scripts\python.exe -m pip install -r python/station/requirements.txt
& D:\CS\py\.venv_3_12\Scripts\python.exe python/station/app.py
```

- `python/station/` 存放工位界面、设备适配和相关测试。其他 Python 项目可放在 `python/` 下的独立目录。
- 根目录的 `station.json` 配置 COM5、FX3、两台电源、VISA 地址、探测器 JSONC、初始化步骤及默认参数。可以复制为 `station.local.json`，用 `python/station/app.py --station station.local.json` 启动。相对路径以工位配置所在目录为准。
- DP100 通过厂商 Windows x64 DLL 访问。UDP6730 使用 COM6。界面分别显示输出、设定和实测。开启输出前，两台仪器各自的预设应为 12 V / 2 A。DMM6500 通过 NI-VISA 读取二极管电压。
- 实机初始化前，在原 FPA 上位机释放 COM5 和 FX3。点击“刷新设备读数”可确认供电与 DMM，再点击“按配置初始化并取图”。默认依次下发电压、时钟、配置位、积分时间、采样点和相位。界面切换 DP100 输出时会释放 COM5 和 FX3。重新上电后，初始化会等到 `detector_boot_wait_sec` 届满，再打开 COM5。
- 可选中相位等单个步骤再次执行。界面在同一工作线程复用设备连接，清队列并丢弃配置指定的过渡帧后重采。关闭界面释放 SDK 和仪器连接，电源由各自的输出按钮控制。
- 每次采集在 `runs` 下生成唯一目录，包括 RAW16、帧索引、探测器配置快照和诊断结果。均匀帧的索引记录在 `result.json`。可给工位配置加入 `raw_source` 指向一份 SDK RAW16 回放目录，用“采集并保存一批”离线复算。
- 黑体未安装，界面提供成像与批次统计。当前时域噪声使用总体标准差。DMM 读数为二极管电压。

在仓库根目录运行工位测试。

```powershell
& D:\CS\py\.venv_3_12\Scripts\python.exe -m unittest discover -s python/station -v
```
