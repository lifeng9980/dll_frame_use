# FPA 单点在环环境诊断

在仓库根目录执行。先按工位规程完成制冷和上电，确认探测器串口与 FX3 空闲。工位文件需绑定制冷机和探测器两路电源，使用 16 位反向 FX3。图像尺寸取自 `capture.height` 和 `capture.width`，默认 512 行、640 列。请使用新的输出目录。

```powershell
<venv-python> examples/ws1000-fpa-inloop/run_headless.py --real --station <station.json> --output <output-dir>
```

用 Designer 打开 `project.json` 可查看三个原生流程。完整诊断由 `run_headless.py` 串行调度。入口校验固定配方，回读两路供电，在两路输出均开启后初始化探测器，设置 5000 μs、50 Hz、GPOL 2.40 V 并检查 ACK。每批采集超时 45 秒。程序结束时关闭会话并释放内存批次，全程只读电源、保电，RAW 仅留在内存。

1. 查看 `selection.csv`。十批各丢 3 帧采 100 帧。按逐像元时域总体标准差的全阵列均值升序排列，同值按采集先后排序。第 5 名用于 ORG 三维噪声计算。
2. 查看 `summary.csv`。独立丢 12 帧采 500 帧，前 100 帧逐像元均值作 B，K=1。余下四组各 100 帧，每帧以校正后全图均值为基准。组内绝对偏差严格大于 70 DN 的次数严格大于 15 的像元计入闪元，比例分母为全阵列像元数。
3. 打开 `report.html` 查看双路回读、工作点、代表批、三维噪声和闪元趋势。27.5 °C 仅表示仿真条件，程序跳过黑体控制、双温 NUC 和 GJB 掩膜。结果仅供环境诊断，禁止用于产品放行。

离线检查命令为 `<venv-python> -m pytest -q tests/test_fpa_inloop.py`。
