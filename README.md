# IR Research Workbench

红外探测器研发测试工作台。`main` 以 V5 的 `src/irworkbench/` 为唯一上位机开发基线，应用入口为 `irworkbench`。当前支持独立仪器、遥测、手动帧采集、单变量扫描和离线分析。旧生产工位的程序、配置、测试及接入说明完整保存在 [`legacy` 分支](https://github.com/lifeng9980/dll_frame_use/tree/legacy)，冻结提交为 `4db008a3963a40ffd2e309a972abbc01f18b89a7`。

## 安装与启动

本阶段在 Windows x64、Python 3.12 上验证。安装 wheel 后直接启动。

```powershell
py -3.12 -m venv .venv
& .venv/Scripts/python.exe -m pip install <wheel-path>
& .venv/Scripts/python.exe -m irworkbench
```

同一环境也可通过 `ir-workbench.exe` 启动。从源码开发时，在 V5 工作树运行 `python -m pip install -e '.[test]'`。主窗口及输入对话框由 `src/irworkbench/gui` 下的 Qt Designer `.ui` 文件定义。

## 离线数据

| 格式 | 支持范围 |
| --- | --- |
| RAW | 无头、紧密排列的小端 U16 或 U32 灰度帧。打开时输入宽高和存储类型，数据轴为帧、行、列。 |
| TIFF | 第一组二维灰度图或三维灰度帧序列，保留原始像元类型。当前范围为 tifffile 基础依赖可解码的图像。 |
| NPZ | 二维或三维数值灰度数据。文件里有多个可用数组时选择键。 |

实时成像页显示当前图像，算法分析页提供二维图和序列浏览。

## 离线分析

在「算法分析」页指定冻结 SDK 目录和评价数据。两点 NUC、Burst 指标和绝对阈值盲元分析还需分别选择低点与高点。可以选择同一个 NPZ 文件中的独立数组，也可以选择独立文件。遇到有配套采集记录的 RAW，分析会核对宽高、帧数和存储类型，并保存该批次的来源和采集设定。

帧统计支持总体或样本标准差，Noise3D 使用 ORG 七分量。Burst 输出原始评价组的时间噪声、估算 NETD 和两点 NUC 后的两种 RFPN。低温、高温及 V/DN 换算由操作者填写。已知的 DUT 或采集设定冲突会阻止 Burst 分析。绝对阈值盲元分析要求明确填写响应范围和噪声上限，可导入盲元掩码，其中 `1` 表示盲元。

每次运行归档 `record.json`，包含输入、指标单位、SDK Build ID 和终态。勾选保存结果图后，成功的分析同时保存 `maps.npz`。结果图可在工作台中切换查看。

## 独立仪器

从文件菜单选择「工位与遥测…」，加载 UTF-8 JSON。在面板内选择仪器并显式连接。可只配置一台 DMM6500，以下端口和 SDK 路径按获授权的工位填写。

```json
{
  "station_id": "research-meter",
  "access": "exclusive_direct",
  "sdk_prefix": "./sdk-24dc33a-release",
  "devices": {
    "meter": {
      "driver": "dmm6500",
      "connection": { "port": "COM7", "timeout_ms": 1500 },
      "dmm_mode": "diode"
    }
  }
}
```

轮询目标为每秒一次，可单独启停 CSV 记录。同步设备操作超时会推迟本轮采样和写盘。CSV 记录每源的采样状态、成功时间与年龄，失败或陈旧样本的当前值留空。

本机 V5 实例共用一个 Windows 工位互斥，在打开仪器、探测器控制口或 FX3 前取得控制权。更改配置路径或 `station_id` 仍使用同一互斥。工位会话结束且全部设备确认释放后可以交接；释放状态未知时保持占用，需退出持有进程后重新连接并读回状态。被拒绝的实例仍可查看、回放和分析离线数据。

供电输出操作要求在工位配置中明确指定制冷机和探测器的设备、通道、限值及保护时序。DP100 另需提供已安装的桥、厂商 DLL 路径和设备序列号。停止轮询、停止记录、断开仪器和关闭工作台均保持电源输出，台架停机需在面板内依次执行并确认两路下电。

## 工位采集

工位文件的 `capture` 段指定 FX3 或 RAW 回放源、帧数、过渡帧数量和读取超时。在已供电的 FX3 工位打开预览，连续观察到三张有效且推进的新帧后可采集。RAW 回放源启动后可直接采集。正式采集的帧连续性与丢帧信息由 SDK 帧戳核验。

手动 FX3 采集与扫描共用工位读回的双路供电证据。每批在读帧前、读帧中及发布前核验读回时效、配置限值和初始化状态。发布决定前发现失效，该批以 `failed` 结束，只保存诊断记录，清理暂存 RAW、帧索引和对应曲线点。供电随后恢复时需重新验证并开始下一轮。RAW 回放可独立运行。

预览显示最新一帧。鼠标悬停可查看像元坐标和原始 DN。灰度可按帧自动拉伸，也可设定固定的 DN 上下限。正式批次完成或取消后恢复预览。

启用工位 CSV 后，单轮 `record.json` 会保存录制文件的路径和开始采集前的遥测快照。每轮完成或取消后可继续使用该工位的仪器和遥测。FX3 应先停止预览并确认释放，再执行台架关断。关断依次确认探测器 OFF 和残流、等待配置的保护间隔、关闭制冷机。

## 探测器设置与扫描

探测器上电并取得两路供电回读后，在「工位与遥测」中连接控制串口、等待配置中的启动时间，再显式初始化。面板可分别设置 Tint、GPOL 和 Phase，Tint 操作同时提交帧率和空读出时间。面板显示协议应答和已提交参数。

打开 FX3 预览，在「扫描实验」页加载 JSON 计划。每份计划都必须指定 `frame_hz` 和 `empty_us`，两项独立配置。以 Tint 扫描为例：

```json
{
  "variable": "tint",
  "values": [5000, 1000],
  "frame_hz": 50,
  "empty_us": 15000,
  "settle_ms": 400,
  "ready_timeout_ms": 8000
}
```

`values` 的单位按变量为 µs、V 或 ns。GPOL 和 Phase 计划还需填写固定的 `integration_us`。每点等待设置应答和帧就绪，按工位配置丢弃过渡帧，再归档正式采样。扫描目录的 `curves.csv` 记录每点 Mean DN 及子批次路径。子批次保存请求参数、协议确认的设置、对应遥测和由帧戳计算的观测速率。

停止扫描后可在原工位会话重测。计划关断时先停止预览、断开探测器控制串口，再执行两路有序下电。

## SDK 与验证

离线文件查看可直接使用 Python wheel。SDK 回放和计算使用已安装的冻结版本 `24dc33abc507`，运行参数需指向同时包含 `bindings/python/irsdk`、`bin/IR_station.dll` 和 `bin/IR_analysis.dll` 的前缀。两库的 Build ID 和绑定来源由应用检查。

归档的默认 RAW 批次保存为 `frames.raw` 和 `frames.csv`。每个命名批次在自己的子目录使用同样的文件名，`record.json` 记录相对于实验目录的路径和终态。该目录可交给 SDK 回放。

`frames.csv` 的 `timestamp_ns` 列保留原始纳秒整数。`sdk_replay_timestamp_rounding_possible` 标记含记录毫秒时基的批次。冻结 SDK 回放时可能舍入，如果回放时间戳因此重复或越界，采集校验可以拒绝该批次。来源和主机时基通过 SDK 的纳秒列回放，未知时基回放时没有可用时间戳。

```powershell
$env:IRWORKBENCH_TEST_SDK = '<frozen-sdk-install-prefix>'
$env:QT_QPA_PLATFORM = 'offscreen'
$env:QT_API = 'pyside6'
$env:PYTEST_DISABLE_PLUGIN_AUTOLOAD = '1'
python -m pytest -q
python -m irworkbench --smoke
```

阶段范围、验收清单及工位要求见 [2026-11-30 V5 开发目标](docs/2026-11-30-v5.md)。开发和独立审查遵循 [AGENTS.md](AGENTS.md)。

## 旧版参考与迁移

`legacy` 保留旧 `python/station/`、P01–P13 及配套配置和验证脚本，供查阅已实现的流程和历史证据。现场运行数据、厂商 DLL、已构建驱动和本地配置继续保留在原有位置。后续需求在 V5 中按用途逐项实现，记录输入、单位、取消与恢复语义、归档及独立验证。迁移模板见 V5-S07。

`drivers/dp100_bridge/` 和 `plugins/` 保留可复用的外部驱动与算法插件，`config/features/` 保留 V5 使用的探测器描述符。V5-S03 工位互斥、V5-S04 时序和 V5-S05 预览保留原有规格编号，界面与核心的边界见 V5-S06。
