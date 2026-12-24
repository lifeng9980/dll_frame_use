# WS-1000 FPA 产测 2.0 操作与定制手册

## 快速调参

二类测试步骤与样板能力差异见[逐行评估](fpa-class-ii-ui-review.md)。点减号或加号调整一步，按住可连调。已有确认值后，橙色“待应用”表示当前编辑值与上次下发确认不同。修改输入不发设备指令。

1. 在工位配置中分别绑定探测器和制冷机使用的电源与通道。产测按钮只指定用途。器件映射与显式通道冲突时停止。两台电源都用第一通道时，分别核对设备身份。状态未知、输出开启或有操作在途时不要换绑。
2. 在第二页开启实时画面，等待帧状态稳定。选「锁色阶」固定当前显示范围，再下发 GPOL 或帧频与积分。用「自动色阶」恢复。亮度比较期间保持同一像素极性。
3. 对照命令确认值、画面均值、P05、P95 和 ΔDN。ΔDN 相对最近一次成功下发前的画面均值。没有参考帧时显示空值。统计范围显示参与计算的像元数和总像元数。预览抽样不能替代全阵列采集。
4. 命令未确认时核对串口与联锁。待稳定时不采用旧数值。无硬件时间戳的流只能核对软件缓存更新，实际响应和过渡帧数量须实机复核。
5. GPOL 无可用选点时曲线仍可查看，拒判原因显示在曲线上方。下发 GPOL 使用手动工作值。运行完成不代表获得有效推荐。

> **版本基线**：`clean_test_plt@b3b1d6c`（本手册中每一个模块 ID、参数名、变量名、菜单文案、按钮标题都与该提交的代码逐一核对；与代码不一致时以代码为准，并请提 issue 修正本手册）。
>
> **适用对象**：产线测试员（Operator）、研发/测试工程师（R&D / TE）、平台维护者（Maintainer）。
>
> **阅读顺序建议**：Operator 只读第 1 章与第 6 章；TE 读第 1 → 2 → 5 章；需要改界面/流程的读第 2、3 章；换硬件读第 4、5 章。

---

## 0. 约定、占位符与能力边界（必读）

### 0.1 占位符约定

本手册**不含任何本机绝对路径、个人虚拟环境路径、真实串口号、真实设备序列号或 VISA 地址**。所有现场相关的取值一律用占位符表示：

| 占位符 | 含义 | 现场取值来源 |
|---|---|---|
| `<venv-python>` | 已安装本平台依赖的 Python 解释器（≥3.12，需 `numpy` / `PySide6` / `mcp>=2.0`） | 本机虚拟环境，**不要写进入库文件** |
| `<repo-root>` | 仓库根目录（含 `src/`、`examples/`、`docs/`） | 克隆位置 |
| `<project-dir>` | 工程目录（含 `project.json` 与 `scripts/`），示例：`<repo-root>/examples/ws1000-fpa-production-v2` | 工程实际位置 |
| `COMx` | 任一串口（编号以设备管理器枚举为准，本文一律写 `COMx`） | 本机 `station.local.json` |
| `USB0::0x05E6::0x6500::<SERIAL>::INSTR` | 任一 VISA 资源字符串，`<SERIAL>` 为设备序列号占位 | 本机 `station.local.json` |
| `<BLACKBODY_IP>` / `<POWER_IP>` | 网口设备的 IP 地址占位 | 本机 `station.local.json` |
| `station.local.json` | **本机**工位配置文件（不随工程入库，勿提交） | 工作目录或其上 3 级父目录 |

`station.local.json` 的自动发现规则（`direct_hardware.discover_local_station`）：从当前工作目录起，最多向上查 3 级父目录，命中第一个结构合法的 `station.local.json` 即使用；也可在 Runner 顶栏点「切换工位」手动选择。

### 0.2 已实现能力 vs 边界限制

| 能力 | 状态 | 说明 |
|---|---|---|
| 4 页签产测工程（电源/初始化、扫描选点、条件人工门、离线报告） | ✅ 已实现 | 本手册第 1 章逐页说明 |
| Cmax 二阶差分选点、GPOL3 主下降段前缘选点 | ✅ 已实现 | 与 `ProductionPointSelection.cpp` 逐行对齐；Cmax 样板开启 `fail_on_invalid=true`，GPOL3 样板设为 `fail_on_invalid=false`（大范围摸底扫描拒判时保留完整 5%–95% 分位带与曲线，`gpol3_v` 留空并在日志/报告注明「仅保留扫描曲线，未产生可用选点」） |
| 无损 TIFF（均值默认 float32，0.0 DN 误差）与单文件离线 HTML | ✅ 已实现 | 零外部依赖，无 CDN / 脚本 / 字体外链 |
| 严格条件人工门 `only_when` | ✅ 已实现 | 条件不成立 `auto_bypass` 不阻塞；成立才等待 5 键 |
| MCP 原子「脚本 + 流程 + 按钮」提交与离线验通 | ✅ 已实现 | `apply_ws_project_edits` / `test_ws_script` |
| 后台双路功耗 + DMM 遥测曲线 | ✅ 已实现 | 与前台流程队列解耦，不抢运行线程 |
| 时间戳归档（`run_YYYYMMDD_HHMMSS/`）+ 内嵌 PNG 离线报告 + PTC 卡片 | ✅ 已实现 | TIFF 与 HTML 共用同一实验目录，历史归档永不覆盖 |
| DP100 / UDP6730 电源 | ✅ **仅开关 + 读回** | **绝不写入电压/电流设定值**（写入被显式忽略） |
| IT6332A 电源 | ✅ 开关 + 设定值 | 唯一的设定值电源类型；使能时须同时给电压与限流 |
| 黑体 PCN7-LT / DCN1000 | ✅ 经冻结 `IR_station.dll` 桥 | 不改 C ABI；`connection` 字段原样传给 SDK |
| 修改冻结 SDK C ABI | ❌ 永不计划 | 适配层只能按既有 ABI 调用 |
| Python 脚本常驻隔离进程 | ❌ 未实现 | 当前脚本在主进程受控执行；`test_ws_script` 是**功能契约回归器**，不是 OS 级沙箱 |
| 通用协议编辑器 / `.h` 结构体解析器 / MES | ❌ 不建设 | 见 `docs/current-phase.md` |

> **红线**：仿真模式不建模探测器对积分时间 / GPOL 的响应。仿真下 Cmax 仍能选出转折点，但 GPOL3 会判无效，保留曲线并清空推荐值。**仿真结果不得当作实机测量结论**；实机选点、半阱、报告必须走人工门禁（第 1.4 / 1.6 节）。

---

## 1. `examples/ws1000-fpa-production-v2` 实机操作手册

工程结构：4 页签 / 77 控件 / 14 流程 / 6 个零 Qt 脚本 / 5 个逻辑资源 / 19 个工程参数。所有页签共用 1008 px 内容栅格（x=16…1024，12 px 栏距，8 px 行距），窗口默认尺寸下无滚动条。

| 页签 | 页面 ID | 控件数 | 职责 |
|---|---|---|---|
| 双路电源与初始化 | `page_v2_power` | 19 | 手动上电、探测器初始化、FX3 实时画面、后台功耗/DMM 遥测 |
| 自动扫描与选点 | `page_v2_scan` | 26 | **① GPOL 选点 → ② 积分扫描选 Cmax + PTC**；可配扫描区间、自动配对空白、IWR/ITR 切换 |
| 室温条件门与图像 | `page_v2_room` | 18 | `only_when` 条件人工判定门 + 均值/RMS 双图 |
| TIFF 与 HTML 报告 | `page_v2_report` | 14 | float32 无损 TIFF + 单文件离线 HTML（内嵌 PNG + PTC）|

**步骤引导条**：每个页签最顶部都有一条 `label` 横条（`w_v2_guide_power` / `w_v2_guide_scan` / `w_v2_guide_room` / `w_v2_guide_report`，统一 `y=12 / h=28 / x=16 / w=1008`），文本固定包含完整的 4 步链条，并用 `【当前 第 N 步】… ▶ 下一步：…` 高亮本页所处步骤与下一步动作；`props` 里同时记录 `role=step-guide`、`step=N`、`steps=4`，供后续做配色/高亮渲染时无需改结构。引导条是纯提示：**不绑定任何流程/参数/数据源**（`bind={}`）。

### 1.1 启动与界面骨架

**启动命令（PowerShell，实机桌面）**

```powershell
# 1) 先把本机工位配置放好（或用顶栏「切换工位」现场选择）
#    工作目录或其上 3 级父目录中的 station.local.json 会被自动发现

# 2) 关键：清空 RAW 回放目录，避免实时采集被"回放模式"顶替
$env:IR_RAW_REPLAY_DIR = ""

# 3) 桌面实机运行不要设 offscreen（offscreen 只用于 CI / 离屏预览）
Remove-Item Env:QT_QPA_PLATFORM -ErrorAction SilentlyContinue

# 4) 启动运行器（推荐：直接带上工程目录，产物即固定在 <project-dir>/output/）
Set-Location <repo-root>
<venv-python> -m ir_test_runner --gui <project-dir>
```

> `IR_RAW_REPLAY_DIR` 存在时，`capture.open` / `capture.acquire_batch` 会改用 `RawReplayLiveCapture` 从该目录回放 RAW 帧（`direct_hardware._ensure_fx3` 的解析顺序：节点参数 `replay_dir` → 工位 `capture.replay_dir` → 环境变量）。**实机产测必须清空**，否则你会以为在测探测器，其实在放录像。

**顶栏与状态栏（从左到右的真实顺序）**

1. 图标 + **工程名**（`titleLabel`，切换工程后立即刷新）；
2. 弹性空白；
3. **工位描述**（`stationLabel`，为 `simulation` / 已加载工位摘要）；
4. **切换工位** 按钮（`switchStationBtn`）：自动查找本机 `station.local.json`，找不到则弹文件选择框；运行中点击会被拒绝并提示「正在执行，停止后再切换工位」。
5. **停止** 按钮（`stopBtn`，`停止`）：仅运行中可用，空闲置灰；与页签内的「停止」（`props.gate_action="cancel"`）等价。
6. **状态文本**（`statusLabel`，宽 140–420 px，超长自动省略，鼠标悬停看全文）：完成/失败、人工判定倒计时、VISA/硬件诊断都在这里。
7. 右侧四个 30×30 图标按钮：`…`（moreBtn）→ 最小化 → 最大化/还原 → 关闭。

`…`（moreBtn）菜单项顺序固定为：`工程选择…` / `调试指令…` / `流程调试…` / `切换深色/浅色主题` / `版本信息` / `关于…`。
- **`F9` 流程调试器**（等价菜单 `流程调试…`）：逐节点断点、单步、实时变量观察。它挂在运行引擎的 `DebugController` 上，命中断点时运行线程停在该节点，界面不卡死；调试结束务必继续/停止，避免流程悬停。
- 窗口可用鼠标拖动顶栏移动、双击顶栏最大化/还原。

### 1.2 Tab 1「双路电源与初始化」（全手动上电顺序）

本页**不自动上电**：所有电源动作都由操作员点按钮触发，符合「同一设备 owner + 保电规程」。

| 控件 ID | 标题 | 绑定 | 行为 |
|---|---|---|---|
| `w_v2_chk_unlock_pwr` | 解锁开电按钮 (联动) | `param_id: prm_v2_unlock_power` + `props.linkage` | 勾选时使能两个「开启」按钮；取消勾选则「开启制冷机电源」「开启探测器电源」变灰 |
| `w_v2_btn_cooler_on` | 开启制冷机电源 | `flow_cooler_on` | `power.set_output(resource_id=res_cooler_power, channel=1, enabled=true)` |
| `w_v2_btn_cooler_off` | 关闭制冷机电源 | `flow_cooler_off` | 同上 `enabled=false` |
| `w_v2_btn_det_on` | 开启探测器电源 | `flow_det_on` | `power.set_output(resource_id=res_detector_power, channel=1, enabled=true)` |
| `w_v2_btn_det_off` | 关闭探测器电源 | `flow_det_off` | 同上 `enabled=false`，**断电前自动释放探测器串口句柄**（见下） |
| `w_v2_btn_det_init` | 探测器初始化 | `flow_detector_init` | `detector.init(resource_id=res_detector, integration_us=…, frame_hz=…)` |
| `w_v2_btn_fx3_live` | 开启 FX3 实时画面 | `flow_fx3_live` | `capture.open(resource_id=res_fx3)`，随后 `plot2d` 源 `live` 开始出图 |
| `w_v2_btn_fx3_stop` | 停止 FX3 采集 | `flow_fx3_stop` | `capture.stop(resource_id=res_fx3)` |
| `w_v2_btn_mon_all` | 连续监测：双路功耗+DMM | `props.telemetry_action: "toggle_all"`（**无流程**） | 启动/停止后台遥测：双路功耗 + DMM 趋势 |
| `w_v2_kpi_cooler_w/a` | 制冷机功耗 / 电流 | `cooler_power_w` / `cooler_current_a` | 来自 `power.set_output` 与后台遥测 |
| `w_v2_kpi_det_w/a` | 探测器功耗 / 电流 | `det_power_w` / `det_current_a` | 同上 |
| `w_v2_kpi_dmm_v` | DMM6500 二极管电压 | `dmm_voltage` | 后台 DMM 趋势通道 |
| `w_v2_plot_cooler_w` / `w_v2_plot_det_w` / `w_v2_plot_dmm_v` | 功耗/电压曲线（`plot1d` → `LiveCurveCanvas`） | 同上三个源 | 标量源按每个 trace 步/每次遥测采样追加成历史曲线 |
| `w_v2_plot_live_fx3` | FX3 实时画面（`plot2d`） | `live` | 实时帧；未取流/已停止/探测器断电时标题会变成对应中文提示 |

**标准上电顺序（照做即可）**

1. **确认 `w_v2_chk_unlock_pwr` 为勾选状态**（工程默认 `props.checked=true`，即开电按钮默认可用；若为灰按钮，先勾选它）。
2. 点 **「开启制冷机电源」** → 观察 `制冷机功耗 (W)` / `制冷机电流` KPI 起值、曲线起画。
3. 点 **「开启探测器电源」** → 观察 `探测器功耗 (DP100)` / `探测器电流`。
4. 点 **「探测器初始化」** → 探测器串口按 `detector` 工位配置的 `steps` 顺序初始化并等待 ACK。状态栏出现 `完成：探测器初始化 (TC002A)`。
5. 点 **「开启 FX3 实时画面」** → `FX3 实时画面 (Live)` 开始出图（上电或初始化完成后的下一帧起会重新播种 2%–98% 自动对比度，所以换工作点后图像不会立刻“全白/全黑”）。
6. 点 **「连续监测：双路功耗+DMM」** → 状态提示「后台监测已启动」。再次点击即停止（`toggle_all` 是开关语义）。
   后台遥测周期取 `monitor_interval_ms`（工程参数，默认 500 ms，代码下限 100 ms；优先级：控件 `props.monitor_interval_ms` → 运行时变量 → 工程参数默认值）。后台线程与前台流程队列**完全解耦**，点初始化/采集时曲线不会被打断。

**关闭顺序（保电与句柄释放）**

1. 先点 **「停止 FX3 采集」**（释放 DirectShow 句柄，标题变为「FX3 实时图像（已停止）」）。
2. 再点 **「关闭探测器电源」**。此路径会严格执行三道栅栏（`direct_hardware.power_set_output` → `_detector_fence_cond` + `DetectorDriver.power_off_fence` + `_release_detector_session`）：
   - 先**阻塞新的**探测器串口操作并**排空已在途**的操作（含懒加载的首个驱动创建与 `detector.init`）；
   - 在**电源仍在**时关闭 USB-CDC 串口句柄（否则断电后该 COM 口消失，句柄永久悬挂）；
   - 断电后再释放 FX3 采集句柄，避免下次上电时视频流卡死。
   因此「关闭探测器电源」偶尔会比预期多花 1–2 秒（在等在途操作），这是设计行为，不是卡顿。
3. 最后点 **「关闭制冷机电源」**。
4. 如需复位：重新「开启探测器电源」→「探测器初始化」→「开启 FX3 实时画面」，无需重启 Runner（窗口在检测到 `detector.init` 且实时视图开启时会自动重开采集流）。

> **断电后串口"消失"是正常现象**：探测器的 USB-CDC 端口由探测器自身供电。断电后设备管理器里该 `COMx` 会消失，重新上电才回来；平台的「长连接」语句柄缓存在驱动对象里，下次 CC 写入会自动重开新会话（即"秒切"）。

### 1.3 Tab 2「自动扫描与选点」

| 控件 ID | 标题 | 说明 |
|---|---|---|
| `w_v2_btn_scan_cmax` | ① 积分时间扫描选 Cmax | `flow_scan_cmax` |
| `w_v2_btn_scan_gpol3` | ② GPOL3 自动选点 | `flow_scan_gpol3` |
| `w_v2_btn_stop` | 停止 | `props.gate_action="cancel"`（取消当前运行） |
| `w_v2_in_frame_hz` | 帧频(Hz) | 参数 `cmax_frame_hz`（默认 50） |
| `w_v2_in_gpol_tint` | 积分时间(us) | 参数 `gpol_tint_us`（默认 5000，上限 19500） |
| `w_v2_kpi_blank_us` | 自动空白(us) | 源 `blank_us`：点「下发帧频与积分/空白」后显示 `帧周期 − 积分时间` |
| `w_v2_btn_apply_timing` | 下发帧频与积分/空白 | `flow_apply_timing`（先算 blank 再走既有 `0x50`+`0x51` 下发） |
| `w_v2_combo_itr_mode` | IWR / ITR | 下拉，参数 `itr_mode`，选项 `0 (IWR/默认)` / `1 (ITR)` |
| `w_v2_btn_switch_itr` | 切换 IWR/ITR | `flow_switch_itr_iwr`（写 `0x52` 的 `ITR` 位，受供电联锁保护） |
| `w_v2_in_gpol_start` / `_stop` / `_step` | GPOL 起(V) / 止(V) / 步长(V) | 参数 `gpol_start_v` / `gpol_stop_v` / `gpol_step_v`（默认 1.5 / 3.0 / 0.1） |
| `w_v2_in_cmax_start` / `_stop` / `_step` | 积分 起(us) / 止(us) / 步长(us) | 参数 `cmax_start_us` / `cmax_stop_us` / `cmax_step_us`（默认 1000 / 17000 / 2000） |
| `w_v2_in_scan_frames` | 每点帧数 | 参数 `scan_frames`（默认 40） |
| `w_v2_in_cmax_gpol_v` | Cmax GPOL(V) | 参数 `cmax_gpol_v`（默认 3.3，文本输入 → 运行时按数值解析） |
| `w_v2_kpi_cmax_tint` / `w_v2_kpi_half_well` / `w_v2_kpi_gpol3` / `w_v2_kpi_recommended_hz` | 4 个 KPI | 源：`cmax_turning_integration_us` / `tint_half_well_us` / `gpol3_v` / `recommended_hz` |
| `w_v2_plot_gpol3` / `w_v2_plot_cmax` | 两条 `LiveCurveCanvas` 活曲线 | 源：`gpol_mean_dn` / `cmax_mean_dn`（每个扫描点追加一个采样） |
| `w_v2_plot_ptc` | PTC 曲线 `RMS² vs Mean`（轻量 `plot1d`，非 2D ROI） | 源：`scan_points`；`props.x_field=mean_dn` / `y_field=rms2_dn2` |
| `w_v2_table_scan` | 扫描点汇总表 | 源：`scan_points`（列：integration_us / gpol_v / frame_rate_hz / mean_dn / rms_mean_dn） |

**可配扫描区间（`build_sweep_list.py`）**

扫描点不再写死在流程里，而是由参数在运行时生成（`script.python` → `scr_build_sweep_list`）：

| 参数 | 默认 | 规则 |
|---|---|---|
| `gpol_start_v` / `gpol_stop_v` / `gpol_step_v` | 1.5 / 3.0 / 0.1 | `0.0 ≤ start ≤ stop ≤ 3.3`，`step > 0`；用 `Decimal` 生成精确等步长（绝无 `0.30000000000000004` 漂移） |
| `cmax_start_us` / `cmax_stop_us` / `cmax_step_us` | 1000 / 17000 / 2000 | 整数 μs，`step ≥ 1`，且 **`stop ≤ 1_000_000 // 帧频`**（50 Hz → 20000 μs） |
| 任意区间 | — | 点数必须在 `2 ≤ n ≤ 500`，超限直接报中文原因 |

- 两个扫描流程在 `flow.loop` 前各加一步 `script.python(scr_build_sweep_list)`，把生成的列表写入
  `gpol_sweep_items` / `cmax_sweep_items`，循环再用 `items: "${gpol_sweep_items}"` / `"${cmax_sweep_items}"` 消费。
- **改参数即改点数**：例如把 `cmax_start_us/stop_us/step_us` 改成 `1000/5000/2000` → 实际只扫 3 点；把
  `gpol_start_v/stop_v` 收窄到 `2.0/2.5` → 6 点（会因 <12 点被选点算法如实拒绝，属预期保护）。
- 区间非法时**一步都不会下发到设备**（校验在循环之前），状态栏直接给出中文原因。

**时序配对：固定帧频下的积分 / 空白（`flow_apply_timing`）**

```
script.python(build_sweep_list, kind=timing_preview, frame_hz=${cmax_frame_hz}, integration_us=${gpol_tint_us})
  → 返回 frame_period_us = 1_000_000 // frame_hz、blank_us = frame_period_us − integration_us
detector.set_integration_time(integration_us=${gpol_tint_us}, frame_hz=${cmax_frame_hz})
  → 内部按同一公式编码 0x50（积分）+ 0x51（空白）/ 或 0x52 位域
```

- 界面「自动空白(us)」KPI 绑定 `blank_us`：点一次「下发帧频与积分/空白」就能看到本次配对结果，例如
  50 Hz + 15000 μs → 帧周期 20000、空白 5000；20 Hz + 15000 μs → 帧周期 50000、空白 35000。
- 积分时间超过帧周期时**不会下发**，直接 `FAILED` 并提示
  `积分时间 21000 us 超过 50 Hz 的帧周期 20000 us；请降低积分时间或降低帧频`。
- 本平台不提供"改帧频自动换算积分"的隐藏逻辑：帧频、积分时间都由操作员显式给定，空白时间由固定公式配对。

**IWR / ITR 切换（`flow_switch_itr_iwr`）**

```
script.python(build_sweep_list, kind=itr_value, mode=${itr_mode})  → {"itr_bit": "0" | "1"}
detector.set_config_field(field_id="ITR", value=${itr_bit})        → 写 0x52 的 ITR 位（1-bit, start_bit=0）
```

- 下拉接受 `0 (IWR/默认)` / `1 (ITR)`，脚本也兼容 `IWR` / `ITR` / `0` / `1`（含大小写与空格）；无法识别的值直接报错。
- TC002A 默认 `ITR="0"`（**IWR = Integration While Read：积分与读出并行**）；切成 `ITR`（Integration Then Read：先积分、后读出）后一帧周期变为 `T_int + T_readout + T_blank`（见第 6 章 #5）。
- 写入走既有供电联锁：`detector` 工位配置缺 `power` 子块、或电源未开时会被拒绝，不会静默写进去。

**物理顺序（按钮从左到右）**：`w_v2_btn_scan_gpol3`（`x=16`，标题 `① GPOL 电压扫描 → 自动选 Gpol3`）→ `w_v2_btn_scan_cmax`（`x=356`，标题 `② 积分时间扫描 → 选 Cmax + PTC`）→ `w_v2_btn_stop`（`x=696`）。先做 GPOL 选点再扫积分时间，和「先定偏压、再定曝光」的物理流程一致；`flow_id` 未改名，既有脚本/文档/MCP 调用零改动。

**曲线声明式坐标语义**（`props`，由报告与后续消费方直接读取）：

| 曲线 | `x_field` | `y_field` | `x_label` | `y_label` |
|---|---|---|---|---|
| `w_v2_plot_gpol3` | `gpol_v` | `mean_dn` | `GPOL (V)` | `均值 (DN)` |
| `w_v2_plot_cmax` | `integration_us` | `mean_dn` | `积分时间 (μs)` | `均值 (DN)` |
| `w_v2_plot_ptc` | `mean_dn` | `rms2_dn2` | `均值 (DN)` | `RMS² (DN²)` |

> 运行器当前把 `plot1d` 的活数据按「采样序号 × 数值」绘制（轴标签由控件自身给出）；`x_field/y_field` 是**声明式契约**，报告与后续渲染器据此把同一份扫描列表画成物理曲线，因此不必为换轴而复制数据。

**① GPOL3 自动选点（先做，定偏压）**

流程 `flow_scan_gpol3`（`flow_id` 未改，兼容旧脚本/文档）：

```
script.python(append_scan_point, reset=true, list_var=gpol_points)   ← 清空 GPOL 列表
script.python(build_sweep_list, kind=gpol, start=${gpol_start_v}, stop=${gpol_stop_v}, step=${gpol_step_v})
  → gpol_sweep_items（默认 1.5→3.0/0.1 = 16 点）
detector.set_integration_time(integration_us=${gpol_tint_us}, frame_hz=${cmax_frame_hz})   ← 固定扫描用积分时间
└─ flow.loop(mode="items", items="${gpol_sweep_items}", var_name="gpol_v")
   ├─ detector.set_gpol(voltage_v=${gpol_v})
   ├─ capture.acquire_batch(resource_id=res_fx3, frames=${scan_frames}, discard=12)
   ├─ analysis.frame_stats(mean_dn → gpol_mean_dn, …)
   └─ script.python(append_scan_point, integration_us=${gpol_tint_us}, gpol_v=${gpol_v}, …)
script.python(gpol3_select, points=${gpol_points}, fail_on_invalid=false)
```

- **默认扫描窗口 1.50→3.00 V（0.1 V 步进 16 点，可在 Tab2 区间行改）**：刻意避开 1.0 V 附近的早期陡降，避免把「低压侧异常下坠」误当成主下降段；16 点同时满足算法「≥12 点 + 均匀步长 + 两端平台」。
- 算法：5 点滑动平均 → 相邻斜率 → 最陡下降段 → 两端平台与跨度（≥1000 DN）校验 → 从最陡点回溯到「下降速度达到最大值 10%」的前缘，取该实测点电压。
- **拒判时保留完整曲线（`fail_on_invalid=false`）**：大范围扫描（如 `1.0–3.0 V` 双台阶）或仿真下若未命中有效主下降段，流程不会清空画面，而是完整保留 5%–95% 分位带与曲线，同时令 `gpol3_valid=false`、`gpol3_v=--`（**仅保留扫描曲线，未产生可用选点**），并在日志与离线报告记录 `gpol3_invalid_reason`；后续 Cmax 扫描严格使用你手动输入的 GPOL（默认 `2.75 V`），绝不自动采纳无效选点。

**② 积分时间扫描选 Cmax + PTC（后做，定曝光）**

流程 `flow_scan_cmax` 的固定结构（不要随意改顺序）：

```
script.python(append_scan_point, reset=true, list_var=scan_points)   ← 清空扫描列表
script.python(build_sweep_list, kind=integration, start=${cmax_start_us}, stop=${cmax_stop_us},
              step=${cmax_step_us}, frame_hz=${cmax_frame_hz})
  → cmax_sweep_items（默认 1000→17000/2000 = 9 点）＋ frame_period_us / blank_us_at_stop
└─ flow.loop(mode="items", items="${cmax_sweep_items}", var_name="cmax_tint")
   ├─ detector.set_integration_time(integration_us=${cmax_tint}, frame_hz=${cmax_frame_hz})
   ├─ capture.acquire_batch(resource_id=res_fx3, frames=${scan_frames}, discard=12)
   ├─ analysis.frame_stats(mean_dn → cmax_mean_dn, rms_mean_dn → cmax_rms_mean_dn, mean_image/rms_image → 同名变量)
   └─ script.python(append_scan_point, integration_us=${cmax_tint}, gpol_v=${cmax_gpol_v}, …)
script.python(cmax_knee, points=${scan_points}, frame_rate_hz=${cmax_frame_hz}, fail_on_invalid=true)
```

- **默认 9 点、2000 μs 严格等间隔（1000…17000 μs，可配）**：二阶差分算法硬性要求等步长（C++ 同口径，`|step−first|≤1e-6`），因此 14000 μs 用 13000/15000 取代、并保留 17000 μs 上界；17000 μs 仍小于 50 Hz 帧周期 20000 μs，不会触发「积分时间超过帧周期」。
- 选点算法：对**均值序列**取二阶差分 `d2[i] = mean[i] - 2·mean[i-1] + mean[i-2]`，取最小值点（首次最小值获胜）作为 Cmax 转折点；同时投影 `half_well_dn = (min_mean + cmax_dn)/2`、最近实测点 `tint_half_well_us`、`recommended_hz`（>19500 μs 时建议 20 Hz，否则 50 Hz）。
- 校验顺序与 C++ 完全一致：帧频过滤 → 值域（`tint>0`、`0≤mean≤65535`、`0≤gpol≤3.3`）→ 严格递增且 GPOL 一致 → 等间隔 → 至少 3 点。
- **PTC 数据同源**：`append_scan_point.py` 为每个点派生 `rms2_dn2 = round(rms_mean_dn², 6)` 与 `pixel_inverted`，`w_v2_plot_ptc` 与报告里的 PTC 卡片都用同一份 `scan_points`，无需二次采集。
- **失败可见**：节点参数 `fail_on_invalid=true`，任一校验失败都会抛 `RuntimeError(原因)`，流程状态变 `FAILED`，状态栏显示如 `失败：② 积分时间扫描 → 二阶差分选 Cmax + PTC（二阶差分要求积分时间等间隔）`，`流程日志` 面板同步记录。**不会出现"显示完成但结果为空"**。

**串口"秒切"**：`detector.set_*` 系列复用同一持久串口句柄（`DetectorDriver(persistent=True)`），循环里逐点下发不再重开端口，因此 16/9 点扫描的节拍由"积分时间 × 帧数"决定，而不是串口握手；断电后下一次写入自动重开新会话。

**运行建议**：长扫描（GPOL 16 点 × 40 帧）前先「停止 FX3 采集」。实时取流与批量取流共用同一采集 owner，虽由命令队列串行化，但先停止实时流可获得更稳定的帧节拍。

### 1.4 Tab 3「室温条件门与图像」

| 控件 ID | 标题 | 说明 |
|---|---|---|
| `w_v2_btn_room_gate` | 室温测试（条件人工判定门） | `flow_room_conditional_gate` |
| `w_v2_btn_room_stop` | 停止 | `gate_action="cancel"` |
| `w_v2_gate_pass` / `w_v2_gate_retry` / `w_v2_gate_skip` / `w_v2_gate_fail` / `w_v2_gate_pause` | 通过并继续 / 重新采集 / 跳过步骤 / 判定失败 / 暂停倒计时 | 5 个人工判定键（`gate_action`） |
| `w_v2_in_manual_wait` / `w_v2_in_img_max` / `w_v2_in_rms_max` / `w_v2_in_room_frames` | 人工等待(s) / IMG 上限 / RMS 上限 / 室温帧数 | 参数 `manual_wait_s` / `img_max` / `rms_max` / `room_frames` |
| `w_v2_kpi_mean_dn` / `w_v2_kpi_rms_mean_dn` / `w_v2_kpi_img_over` / `w_v2_kpi_rms_over` | 4 个 KPI | 源：`mean_dn` / `rms_mean_dn` / `img_over_count` / `rms_over_count` |
| `w_v2_plot_mean_image` / `w_v2_plot_rms_image` | 均值图 / RMS 图（`plot2d`） | 源：`mean_image` / `rms_image` |

**条件人工判定门（`flow.manual_gate`）语义**——本页签的核心：

```json
{
  "id": "n_v2_room_gate",
  "module_id": "flow.manual_gate",
  "result": "self",
  "params": {
    "prompt": "请核对均值图 / RMS 图与超标像元：通过并继续 / 重新采集 / 跳过 / 判定失败",
    "timeout_s": "${manual_wait_s}",
    "max_retries": 5,
    "allow_auto_pass": false,
    "only_when": "rms_over_count > 0"
  },
  "children": [
    {"id": "n_v2_room_acquire", "module_id": "capture.acquire_batch", "params": {"frames": "${room_frames}", "discard": 12}},
    {"id": "n_v2_room_stats", "module_id": "analysis.frame_stats", "params": {"img_max": "${img_max}", "rms_max": "${rms_max}"}},
    {"id": "n_v2_room_dmm_diode", "module_id": "dmm.read", "params": {"mode": "diode"}, "result": "force_pass"}
  ]
}
```

每轮严格按以下顺序执行（`engine._exec_manual_gate`）：

1. 先跑 3 个判定子节点（采集 → 均值/RMS → 二极管压降；二极管读取 `result="force_pass"`，读不到不阻塞判定）；
2. 收到停止请求 → `CANCELLED`；
3. 任一子节点失败 → 直接 `FAILED`（**绝不因 `only_when` 跳过已失败的子节点**）；
4. `only_when` 引用的变量必须**由本轮新产出**（重采后未重新产出则报错，不允许沿用上一轮旧 KPI），再严格求值；
5. 求值为假 → `auto_bypass`（不弹窗、不阻塞，`decision=auto_bypass`、`passed=true`、`triggered=false`）；
6. 求值为真 → 弹窗等待人工决策：`pass` / `retry`（重采后进入下一轮，`attempts+1`）/ `skip`（节点标 `SKIPPED`）/ `fail`（`FAILED`）/ `cancel`（`CANCELLED`）。

**操作判定**

- RMS 全部合格（默认 `rms_max=300`，仿真 RMS ≈ 12 DN）→ 点按钮后**不会弹窗**，状态栏直接 `完成：③ 室温测试（条件人工判定门）`，日志（未绑定源的 `log` 控件）出现「条件未触发，自动放行」。
- 存在超标像元 → 标题栏状态显示「人工判定（第 1 次 · 剩余 x.x 秒）：请核对均值图 / RMS 图…」。此时 `allow_auto_pass=false`，倒计时结束**也不会自动通过**，必须由人点 5 键之一。「暂停倒计时」只冻结显示，不解锁。
- 想复现"阻塞"分支做演练：把 `RMS 上限` 调到 1（所有像元都超标）再点按钮即可。

**与 `manual_wait_s` 的关系**：`allow_auto_pass=false` 时该值只作为倒计时显示，不代表超时放行；`max_retries=5` 限制「重新采集」次数。

### 1.5 Tab 4「TIFF 与 HTML 报告」

| 控件 ID | 标题 | 说明 |
|---|---|---|
| `w_v2_btn_export_tiff` | 导出无损 TIFF | `flow_export_tiff` |
| `w_v2_btn_export_html` | 生成离线 HTML 报告 | `flow_export_html` |
| `w_v2_in_output_dir` / `w_v2_in_output_prefix` | 输出目录 / 文件前缀 | 参数 `output_dir`（默认 `output`）/ `output_prefix`（默认 `ws1000_fpa`） |
| `w_v2_kpi_half_well_dn` / `w_v2_kpi_report_hz` / `w_v2_kpi_report_cmax` / `w_v2_kpi_report_gpol3` | 半阱目标 / 推荐帧频 / Cmax 积分时间 / GPOL3 电压 | 复用前面按钮留下的会话变量（跨按钮交接） |
| `w_v2_table_cmax_points` / `w_v2_table_gpol_points` | Cmax / GPOL 扫描点表 | 源：`scan_points` / `gpol_points` |
| `w_v2_label_report_path` / `w_v2_label_tiff_path` | HTML 报告 / 均值 TIFF 路径 | 源：`html_report_path` / `mean_tiff_path` |
| `w_v2_log_report` | 导出日志（未绑定源的 `log`） | 记录每次流程结束的「完成/失败：…」行 |

**产物（4 个文件，均原子写入：临时文件 + `os.replace`；默认落在 `<output_dir>/run_YYYYMMDD_HHMMSS/`）**

| 文件 | 内容 | 关键点 |
|---|---|---|
| `<prefix>_mean.tiff` | 均值图 | 默认 **float32（SampleFormat=3，0.0 DN 误差）**；`mean_dtype="uint16"` 才是量化存档（会四舍五入到整数 DN） |
| `<prefix>_rms.tiff` | RMS 图 | 恒为 **float32**，保留亚 DN 精度 |
| `<prefix>_report.html` | 单文件离线报告 | 内嵌 3 条 `<svg>` 折线（GPOL3 / Cmax / **PTC**）+ 选点标注 + **base64 PNG 均值图与 RMS 图** + KPI/明细表；**零 `http(s)://` 外链、零 `<script>`、零外部字体**，断网/U 盘直开 |
| `<prefix>_test_information.jsonc` | 本轮测试信息 | 前两行是 `//` 注释，其余严格 JSON（可直接 `json.loads` 掉注释后解析）；`report` 段记录 `pixel_inverted`、`run_output_dir`、`embedded_images`、`ptc_curve` |

**时间戳归档（Track 3）**：两个导出脚本默认 `timestamp_subdir=True`，在同一次实验内先导 TIFF 再导 HTML 时，第二个脚本会复用会话变量 `run_output_dir`，4 个文件因此成组落在**同一个** `run_YYYYMMDD_HHMMSS/` 目录；同一秒内的新实验自动加 `_01`/`_02` 后缀，**永不覆盖历史归档**。需要老行为（直接平铺到 `<output_dir>/`）时显式传 `timestamp_subdir=False`。

TIFF 是标准 **未压缩、单页、小端（`II`+42）** 灰度图：均值图 `BitsPerSample=32 / SampleFormat=3`，RMS 图同；`RowsPerStrip=height`、`SamplesPerPixel=1`、`ResolutionUnit=2`。部分老旧看图软件不支持 float32 TIFF，请用 Python/NumPy 或 ImageJ/Fiji 打开。

**产物落盘目录（重要）**

运行期工程根目录的来源（引擎层 `RunnerEngine.run` 的解析顺序）：

1. `RunnerEngine(project_dir=…)` 显式传入（`--gui` / `--headless` 都走这条，优先级最高）；
2. 调用方传入的 `ProjectSpec._source_dir`（`load_project(dir)` 时记录）；
3. `RunSnapshot.root_dir`（`load_snapshot(dir)` 时记录；快照没有 `_source_dir`，所以这就是"先快照再建引擎"调用方的锚点）。

脚本侧（`save_tiff._base_dir` / `export_html_report._base_dir`）再按以下顺序取根目录：

1. 节点参数或输入变量里的显式 `base_dir`；
2. 脚本 `__file__` 推导的工程目录（`<project-dir>/scripts/<script>.py` 的上一级）；
3. 当前工作目录（**仅当**没有可锚定的工程目录时，例如纯内存工程）。

| 启动/使用方式 | 运行期是否知道工程目录 | 相对 `output_dir` 落到 |
|---|---|---|
| Runner 顶栏 `… → 工程选择…` 载入工程 | ✅ 是 | `<project-dir>/output/` |
| `ir_test_runner --gui <project-dir>` 直接启动 | ✅ 是（构造期把目录传给窗口 → `RunnerEngine(project_dir=…)`） | `<project-dir>/output/` |
| `ir_test_runner --headless <project-dir>` | ✅ 是（`RunnerEngine(project_dir=…)`） | `<project-dir>/output/` |
| 任意 `load_snapshot(dir)` + `RunnerEngine().run(snap)` 调用方 | ✅ 是（自动回退到 `RunSnapshot.root_dir`） | `<project-dir>/output/` |
| `pytest` / 自定义脚本 | ✅ 显式 `base_dir`（未传时同样回退工程目录） | 由调用方指定 |
| 纯内存工程（无 `project_dir`，如离屏预览） | ❌ 否 | 仅写临时预览目录，绝不写工程 |
| MCP `test_ws_script`（已落盘脚本或候选源码） | ✅ 临时 `cwd`，`check_files` 只核对临时目录 | 临时目录，绝不污染工程 |
| Designer `Ctrl+R` 预览 | ✅ 是 | 不写盘 |

> **实机作业规程（已放宽）**：从哪个目录启动都可以——只要工程是“磁盘工程”（带真实目录），TIFF/HTML 一律落在 `<project-dir>/output/`，从桌面、U 盘或任意临时目录启动都不会散落。
> 唯一例外是“纯内存工程”（直接用 `new_default_project()` 构造、没有工程目录可锚定），它只用于离屏预览与单测。

**跨按钮交接**：导出脚本读取的是**会话变量**（`mean_image` / `rms_image` / `scan_points` / `gpol_points` / `cmax_result` / `gpol3_result` 等），所以顺序必须是「先扫描/采集，后导出」。若先点导出，脚本会明确报错「缺少图像数据: mean_image（请先完成一次采集/统计）」或生成"暂无扫描数据"的空报告（HTML 不会崩）。

### 1.6 全流程闭环验收清单

| # | 操作 | 期望状态栏 / 界面 | 判据 |
|---|---|---|---|
| 1 | 启动 Runner → `工程选择…` 载入工程 | 4 个页签、无滚动条 | 每页控件不重叠、KPI 显示 `--` |
| 2 | 勾选解锁 → 开制冷机 → 开探测器 | `完成：开启制冷机电源 (UDP6730)` / `完成：开启探测器电源 (DP100)` | 功耗/电流 KPI 非零、曲线起画 |
| 2.5 | 每页顶部引导条 | `【当前 第 N 步】… ▶ 下一步：…` | 引导条与后序 4 步链条始终可见 |
| 3 | 探测器初始化 | `完成：探测器初始化 (TC002A)` | 无 `未配置探测器供电联锁` 报错 |
| 4 | 开启 FX3 实时画面 | 图像区出图，标题 `FX3 实时图像` | 断电时标题会变 `（探测器已断电 / 无信号）` |
| 5 | 连续监测 | `后台监测已启动：连续监测：双路功耗+DMM` | 3 条曲线持续增长 |
| 6 | Tab2「① GPOL 电压扫描 → 自动选 Gpol3」 | 实机 `完成`；仿真/平坦曲线 `失败：…（GPOL曲线缺少明显的主下降段或两端平台）` | 红灯必须当原因排查，不得当成通过；实机 GPOL3 约 2.8 V 档 |
| 7 | Tab2「② 积分时间扫描 → 选 Cmax + PTC」 | `完成：② 积分时间扫描 → 二阶差分选 Cmax + PTC` | 4 个 KPI 有值、Cmax 曲线点数=区间行配置、PTC 曲线与表格同源 |
| 7.1 | Tab2「下发帧频与积分/空白」 | `完成：下发帧频与积分/空白（自动配对 0x50 + 0x51）` | `自动空白(us)` KPI = `1_000_000//帧频 − 积分时间` |
| 7.2 | Tab2「切换 IWR/ITR」 | `完成：切换 IWR / ITR 模式（0x52 ITR 位）` | 下拉 `1 (ITR)` → 日志/变量 `itr_bit=1`；未开电被联锁拒绝 |
| 8 | Tab3「室温测试」 | 合格 → `完成`（无弹窗）；超限 → 阻塞等待 5 键 | 日志出现「条件未触发，自动放行」或倒计时文案 |
| 9 | Tab4「导出无损 TIFF」 | `完成：④ 导出无损 TIFF…`，`均值 TIFF` 标签显示路径 | `<output>/run_YYYYMMDD_HHMMSS/` 内出现 `_mean.tiff` / `_rms.tiff` |
| 10 | Tab4「生成离线 HTML 报告」 | `完成：⑤ 生成单文件离线 HTML 报告` | 与 TIFF **同一** `run_*` 目录内出现 `_report.html` + `_test_information.jsonc`；报告含 3 条 SVG 曲线 + 2 张内嵌 PNG |
| 11 | 停止 FX3 → 关探测器 → 关制冷机 | 三条 `完成：关闭…` | 无串口悬挂报错 |

### 1.7 已修复项与回归证据（原“已知待对齐项”清零）

手册首次发布时记录过 2 条运维风险，现已在同一分支修复并加了回归测试，**当前无待对齐项**：

**1）Tab 1「探测器初始化」参数引用悬空（已修复）**

`flow_detector_init` 曾写成 `${gpol_integration_us}` / `${frame_rate_hz}`，而工程参数表里是 `gpol_tint_us` / `cmax_frame_hz`。变量不存在时运行器会把字面量字符串下发给 `detector.init`，最终静默回落到 5000 μs / 50 Hz，页面参数完全失效。

- 现状：节点参数已改为 `integration_us=${gpol_tint_us}`、`frame_hz=${cmax_frame_hz}`，初始化真正跟随页面参数。
- 防复发：`tests/test_fpa_production_v2.py::test_tab_one_detector_init_placeholders_resolve_to_declared_parameters` 会校验该流程的每个 `${...}` 都存在于 `parameters`，并实跑一次确认 `trace.params` 是数值（5000 / 50）而非字面量。
- 现场操作：改「GPOL 积分(us)」或「帧频(Hz)」后，点「探测器初始化」即以新值下发（无需再先跑扫描流程）。

**2）直启 / 快照执行的产物根目录退化（已修复）**

曾出现：`--gui <project-dir>` 直启与 `--headless` 执行时，脚本拿不到工程根目录，相对 `output_dir` 落到启动目录。

- 现状：三条路径全部锚定到 `<project-dir>/output/`
  - `__main__._launch_gui` → `WsRunnerWindow(project, project_dir=<dir>)` → `RunnerEngine(project_dir=<dir>)`；
  - `--headless <dir>` → `RunnerEngine(project_dir=<dir>)`；
  - 任意 `load_snapshot(dir)` 调用方 → `RunnerEngine.run` 自动回退到 `RunSnapshot.root_dir`（脚本 `__file__` 与 `$project_dir` 都由此派生）。
- 防复发：`test_load_snapshot_run_anchors_exports_to_the_project_dir`（快照路径）与 `test_runner_window_project_dir_argument_anchors_exports`（窗口 `project_dir=` 路径）都会在**外部 `cwd`** 下执行导出，并断言 `cwd/output` 不存在。
- 现场操作：不需要再“先工程选择…后导出”这一额外步骤；只有“纯内存工程”（`new_default_project()`）没有目录可锚定。

---

## 2. 接入 MCP 并自助扩展（研发 / TE 免找软件工程师改源码）

### 2.1 架构与安全边界

```text
Codex / Pi / Cursor / Antigravity（MCP 客户端）
        │ stdio (JSON-RPC)
        ▼
ir_test_runner.ws_mcp_server          ← 薄路由层（顶层零 Qt）
        ├── ir_test_runner.project_tools   inspect / validate / edit / preview
        ├── ir_test_runner.script_tester   隔离子进程离线契约测试（零 Qt）
        ├── ir_test_designer.core.project  ProjectSpec / 增量原子写盘 / 修订号
        └── ir_test_runner.direct_hardware 全部已注册模块目录（只读查询）
```

- **零 Qt 依赖**：除 `render_ws_preview` 内部惰性导入 `WsRunnerWindow` 外，其余工具只依赖纯 Python 数据模型。
- **统一写锁**：`inspect_ws_project` / `validate_ws_project` / `render_ws_preview` / `apply_ws_project_edits` 与运行器快照读共用同一把 `project_write_lock`，并发提交不会被读成"新脚本 + 旧清单"的混合状态。
- **不热改已打开的 Designer**：MCP 只做文件级原子编辑；Designer 保存时通过磁盘修订号比对发现外部改动并弹确认（见 3.5）。
- **`test_ws_script` 是功能契约回归器，不是 OS 级沙箱**：`-I` 只隔离解释器导入环境，被测脚本仍以当前用户权限运行；它**绝不持有硬件句柄**，产线只部署审核签收后的固定工程修订号。

### 2.2 客户端配置模板

**通用 JSON（Cursor / Pi / Antigravity 等 `mcpServers` 结构的客户端）**

```json
{
  "mcpServers": {
    "ws1000-ir-platform": {
      "command": "<venv-python>",
      "args": ["-m", "ir_test_runner.ws_mcp_server"],
      "cwd": "<repo-root>",
      "env": {
        "PYTHONPATH": "<repo-root>/src",
        "QT_QPA_PLATFORM": "offscreen"
      }
    }
  }
}
```

**Codex CLI（TOML 格式，字段语义与上面一致）**

```toml
[mcp_servers.ws1000-ir-platform]
command = "<venv-python>"
args = ["-m", "ir_test_runner.ws_mcp_server"]
cwd = "<repo-root>"
env = { PYTHONPATH = "<repo-root>/src", QT_QPA_PLATFORM = "offscreen" }
```

| 客户端 | 粘贴位置 |
|---|---|
| Cursor | `~/.cursor/mcp.json`（或 设置 → MCP 面板） |
| Pi | `~/.pi/agent/mcp.json`（用户级）或项目内 `.pi/mcp.json`（项目级；也可 `pi mcp add` 生成） |
| Codex CLI | `~/.codex/config.toml` 的 `[mcp_servers.*]` 段 |
| Antigravity | 其 MCP 设置面板中的 `mcp.json`（字段与通用 JSON 相同） |

依赖检查：`<venv-python> -c "import mcp, ir_test_runner"`（`PYTHONPATH` 需包含 `<repo-root>/src`）。改完配置后重启客户端，并在会话里要求模型"列出 ws1000 工具"确认 7 个工具已注册。

### 2.3 7 个 MCP 工具速查

| 工具 | 用途 | 主要参数 | 关键返回 |
|---|---|---|---|
| `list_ws_modules` | 列出全部模块及其参数/输出端口定义 | 无 | 模块目录（含 `module_id`、`params`、`outputs`） |
| `inspect_ws_project` | 读取工程结构：页面、控件、流程、脚本、参数、资源、`revision` | `project_dir` | 结构化工程 + `revision`（SHA-256，覆盖 `project.json` 与全部脚本字节） |
| `inspect_detector_profile` | 解析探测器 `.jsonc`：`integration_mode`（`default`/`fields`）、命令字、`config_data.fields`（含跨段位域与当前值） | `profile_path` | 字段清单（拿 `field_id` 用） |
| `validate_ws_project` | 静态校验 + 悬空绑定 + 未声明数据源告警 + 控件重叠布局提示 | `project_dir` | `ok` / `errors[]` / `warnings[]` / `summary` |
| `render_ws_preview` | 独立离屏子进程渲染指定页签 PNG（强制 `QT_QPA_PLATFORM=offscreen`） | `project_dir`、`page_index=0`、`dark=False`、`sample_vars_json=""`、`include_synthetic_frames=False` | `png_path` / `bytes` / `rendered_plot2d` / `rendered_plot1d` |
| `apply_ws_project_edits` | 跨进程锁内校验 `expected_revision` 后**原子**提交控件/参数/脚本/流程 | `project_dir`、`operations_json`、`expected_revision=""` | 成功：`saved=true` / `conflict=false` / `revision` / `applied[]` / `scripts_written[]` / `validation`；冲突：`conflict=true` + `current_revision` + `applied=[]` + `reason` |
| `test_ws_script` | 隔离子进程按测试向量验通候选脚本（未落盘源码或已落盘脚本） | `test_vectors_json`、`project_dir=""`、`script_id=""`、`script_content=""`、`entry="run"`、`timeout_s=5.0` | 每个向量的通过/失败 diff；候选源码模式返回 `source_sha256` |

`apply_ws_project_edits` 支持的操作（同一批内先在内存候选工程全部应用，再对最终候选图统一校验并一次提交）：

`add_widget` / `update_widget` / `remove_widget` / `update_parameter` / `upsert_script` / `delete_script` / `add_flow` / `update_flow`。

> 目前**没有** `add_parameter` 操作：新增工程参数请在 Designer 的「配置 → 变量管理」里加（或用 `update_parameter` 改已有参数），然后让 AI 绑定到控件。

`test_ws_script` 向量格式：

```json
[
  {
    "name": "转折点正常",
    "inputs": {"scan_points": [{"integration_us": 1000, "gpol_v": 3.3, "frame_rate_hz": 50, "mean_dn": 1000},
                               {"integration_us": 2000, "gpol_v": 3.3, "frame_rate_hz": 50, "mean_dn": 2500},
                               {"integration_us": 3000, "gpol_v": 3.3, "frame_rate_hz": 50, "mean_dn": 3900}]},
    "params": {"fail_on_invalid": true},
    "expected": {"cmax_valid": true, "cmax_turning_point": 3},
    "rtol": 1e-6,
    "atol": 1e-3,
    "expect_error": false,
    "check_files": ["out.tif", {"path": "report.html", "min_bytes": 1024}]
  }
]
```

`expected` 递归比对（数值带 `rtol`/`atol`）；`expect_error: true` 表示"该向量必须抛异常"；`check_files` 在**临时工作目录**内核对产物存在与非空（`min_bytes`），因此 TIFF/HTML 导出可以在不污染工程目录的前提下验通。

### 2.4 五步实战工作流：`Intent → Spec → 离线验通 → 原子提交 → 离屏截图验收`

| 步骤 | 你要给 AI 的信息 | AI 应调用的工具 | 验收判据 |
|---|---|---|---|
| ① Intent | 目标、约束、**不要动哪些文件** | — | 需求写成一句话 + 3–6 条验收条件 |
| ② Spec | 现有工程结构、模块契约、探测器字段 | `inspect_ws_project`、`list_ws_modules`、`inspect_detector_profile` | AI 能报出准确 `revision`、可用 `module_id`、目标 `field_id` |
| ③ 离线验通 | 测试向量（正常 + 边界 + 必失败） | `test_ws_script` | 全部向量通过；候选源码拿到 `source_sha256` |
| ④ 原子提交 | `expected_revision` + 操作数组 | `apply_ws_project_edits` | `conflict=false`、`saved=true`、`applied[]` 与预期一致、`scripts_written[]` 只含本次改动脚本、返回新 `revision` |
| ⑤ 离屏验收 | 页签序号、样例变量 | `render_ws_preview`（+ `validate_ws_project`） | `ok=true,warnings=[]`；PNG 非空白且目标控件已渲染 |

**通用提示词骨架**（把方括号替换成你的场景）：

```text
你在仓库 <repo-root> 内工作，目标工程目录是 <project-dir>，当前基线 revision 由 inspect_ws_project 获取。
硬性约束：
1) 只允许通过 MCP 工具修改工程；不要手改 project.json。
2) 任何新增/修改的 Python 脚本必须先写完再用 test_ws_script 用下列向量验通，再提交。
3) 提交时带上 expected_revision；若返回 conflict=true，停止并报告，不要重试覆盖。
4) 脚本必须零 Qt（不得 import PySide6/silx/ir_test_designer.gui），入口为 def run(ctx, inputs, params) -> dict。
5) 完成后调用 validate_ws_project，要求 ok=true 且 warnings 为空；再 render_ws_preview 第 [N] 页截图确认非空白。
[验收条件写在这里]
```

### 2.5 范例 A：按探测器 `.jsonc` 给界面加一个"控制指定 0x52 配置位"的按钮

**可直接照抄给 AI 的提示词**

```text
目标：在 <project-dir> 的「双路电源与初始化」页（page_v2_power）右下角新增一个按钮「写入 0x52 增益字段」，
点击后下发探测器 0x52 配置位，field_id 使用探测器 profile 中真实存在的字段名，值先固定为 "1"。

步骤要求：
1) 先 inspect_ws_project 读出 revision 与该页现有控件的最大 y+h，保证新控件不与他人重叠（x 从 16 起，宽度 243，高度 36 或 40）。
2) 再 inspect_detector_profile 读工位探测器 profile，列出 config_data.fields 里所有字段名，
   选一个真正控制增益/档位的 field_id（在回复里说明你选它的依据），不要凭空编造字段名。
3) 用 list_ws_modules 确认 detector.set_config_field 的参数名（field_id / value）与输出。
4) 一次 apply_ws_project_edits 原子完成三件事：
   - add_flow：flow_id=flow_v2_set_config_field，节点 module_id=detector.set_config_field，
     params={"field_id": "<选定字段>", "value": "1"}，_output_to_vars 映射 ack_ok→config_ack_ok、value→config_value；
   - add_widget：kind=button，title=「写入 0x52 增益字段」，bind={"flow_id": "flow_v2_set_config_field"}；
   - （可选）add_widget：kind=kpi，title=「0x52 写入值」，bind={"source": "config_value"}。
5) 提交后 validate_ws_project 必须 ok=true、warnings=[]；再 render_ws_preview page_index=0 截图，确认按钮与 KPI 已渲染。
6) 报告：选用的 field_id 及依据、新增 revision、截图路径。
```

**AI 应该产出的提交载荷（示意）**

```json
[
  {"op": "add_flow",
   "flow": {"id": "flow_v2_set_config_field", "name": "写入 0x52 配置位", "group": "研发快捷操作",
            "nodes": [{"id": "n_v2_set_cfg", "module_id": "detector.set_config_field",
                       "name": "写入 0x52 字段",
                       "params": {"field_id": "<PROFILE_FIELD_ID>", "value": "1",
                                  "_output_to_vars": {"ack_ok": "config_ack_ok", "value": "config_value"}}}]}},
  {"op": "add_widget", "page_id": "page_v2_power",
   "widget": {"id": "w_v2_btn_set_cfg", "kind": "button", "title": "写入 0x52 增益字段",
              "x": 16, "y": 600, "w": 243, "h": 36,
              "props": {"variant": "default"}, "bind": {"flow_id": "flow_v2_set_config_field"}}}
]
```

**为什么这条链路是安全的**

- `detector.set_config_field` 在实机上会先过**供电联锁**：`detector` 工位配置里没有 `power` 子块时直接拒绝（`未配置探测器供电联锁，拒绝下发探测器寄存器指令`）；配了 `power` 但输出未开时，驱动侧 `power_ready` 也会拒绝。**未开电永远写不进去**。
- 写入走的是串口 CC 协议并等待 ACK；ACK 只代表协议接受，不代表寄存器回读一致，需要时用 `detector.send_raw_cmd` 或 profile 复查。
- 影子状态随会话保留：0x52 字段值会写进会话 profile，下一次 `detector.set_config_field` 在同一基线上继续改，不会互相覆盖。

### 2.6 范例 B：新增自定义计算脚本，先 `test_ws_script` 跑通向量，再一步原子提交

**可直接照抄给 AI 的提示词**

```text
目标：给 <project-dir> 增加一个自定义计算脚本 scr_noise_budget：输入同批帧均值/RMS 两张图，
计算「空间非均匀性 = std(mean_image)/mean(mean_image)」，并给出 pass/fail 结论。
然后新增流程 flow_v2_noise_budget（一个 script.python 节点）与按钮，放在「自动扫描与选点」页。

硬性步骤：
1) inspect_ws_project 取 revision 与该页布局余量。
2) 先在回复里写出完整脚本源码（零 Qt、def run(ctx, inputs, params)、非有限值不得写入结果、
   缺图时 raise RuntimeError("…")），不要先落盘。
3) 用 test_ws_script 的 script_content 模式验通三组向量：
   - 正常：mean_image 全 1000、rms_image 全 10 → 期望 nu = 0.0、pass = true；
   - 边界：mean_image 一半 900 一半 1100 → 期望 nu ≈ 0.1（rtol 1e-6）、pass 取决于阈值参数；
   - 必失败：不传 mean_image → expect_error=true，且错误信息含「缺少均值图」。
   报告返回的 source_sha256。
4) 向量全绿后，一次 apply_ws_project_edits 原子完成：
   upsert_script（path=scripts/noise_budget.py，content 与验通源码逐字节一致）+ add_flow + add_widget(button)，
   带上 expected_revision。
5) validate_ws_project ok=true 且 warnings=[]；render_ws_preview page_index=1 截图非空白。
6) 最终报告：source_sha256、新 revision、脚本路径、按钮标题与坐标。
```

**AI 应该产出的脚本骨架**

```python
"""空间非均匀性计算（零 Qt、零第三方依赖）。"""

def run(ctx, inputs, params):
    mean_image = inputs.get(params.get("mean_var") or "mean_image")
    rms_image = inputs.get(params.get("rms_var") or "rms_image")
    if mean_image is None:
        raise RuntimeError("缺少均值图: mean_image")
    import numpy as np
    mean = np.asarray(mean_image, dtype="float64")
    if mean.ndim != 2 or mean.size == 0:
        raise RuntimeError(f"均值图必须是二维非空图像: {mean.shape}")
    average = float(mean.mean())
    if average == 0.0:
        raise RuntimeError("均值图全零，无法计算非均匀性")
    nu = float(mean.std() / average)
    limit = float(params.get("nu_limit") or 0.05)
    rms = None if rms_image is None else float(np.asarray(rms_image, dtype="float64").mean())
    return {"nu": nu, "nu_limit": limit, "pass": bool(nu <= limit), "mean_dn": average, "rms_mean_dn": rms}
```

**提交载荷（示意，注意 `expected_revision` 必须来自第 1 步）**

```json
[
  {"op": "upsert_script",
   "script": {"id": "scr_noise_budget", "name": "空间非均匀性", "path": "scripts/noise_budget.py", "entry": "run"},
   "content": "<与 test_ws_script 验通源码逐字节一致的源码>"},
  {"op": "add_flow",
   "flow": {"id": "flow_v2_noise_budget", "name": "空间非均匀性", "group": "研发计算",
            "nodes": [{"id": "n_v2_nu", "module_id": "script.python", "name": "空间非均匀性",
                       "params": {"script_id": "scr_noise_budget", "nu_limit": 0.05,
                                  "_output_to_vars": {"nu": "nu", "pass": "nu_pass",
                                                      "mean_dn": "nu_mean_dn", "rms_mean_dn": "nu_rms_mean_dn"}}}]}},
  {"op": "add_widget", "page_id": "page_v2_scan",
   "widget": {"id": "w_v2_btn_noise_budget", "kind": "button", "title": "计算空间非均匀性",
              "x": 16, "y": 600, "w": 243, "h": 36, "props": {"variant": "default"},
              "bind": {"flow_id": "flow_v2_noise_budget"}}}
]
```

**这一步为什么必须"先验通再落盘"**

- `upsert_script` 会做 `ast` 语法 + 零 Qt 导入 + 顶层 `def <entry>(` 预检，但**不会**验证你的算法与返回键；
- 真正的契约（返回键名、边界行为、异常语义）只能靠 `test_ws_script` 的向量证明；
- 提交后 `project.json` 立即生效，产线上"先提交后台调试"是禁止的。

### 2.7 提交 / 回滚 / 并发注意清单

1. **永远带 `expected_revision`**：返回 `conflict=true` 表示期间有人（Designer 或另一个 AI）改过，本次**零写入**；重新 `inspect_ws_project` 取新 revision 再提交。
2. **只写变更**：`upsert_script` 只替换本次涉及的脚本文件；未改动脚本的字节与换行符（CRLF/LF）保持原样——**不要**用"全量重写"脚本编辑器。
3. **无主文件保护**：磁盘上已存在但未被清单跟踪的 `scripts/xxx.py`（例如上次 `delete_script` 用了 `delete_file=false` 留下的），默认拒绝静默覆盖；确需覆盖要显式 `allow_overwrite_untracked=true`。
4. **路径安全**：脚本路径必须是 `scripts/*.py` 相对路径；`..`、绝对路径、符号链接/目录联接逃逸、`scripts/` 本身被链接到工程外、`A.py`/`a.py` 大小写碰撞**全部拒绝**。
5. **删除保护**：`delete_script` 在 `flows` / `subflows` 仍引用该脚本时拒绝；`delete_file=true` 先把文件改名为可回滚备份，全部成功后才真删。
6. **失败回滚**：任一步 `os.replace` 失败都会尝试恢复备份；**若备份恢复再次失败，备份文件会被保留**并在异常里给出路径（绝不丢数据）。
7. **未知字段即报错**：`add_widget`/`update_flow` 等对未知键直接拒绝，防止 typo 静默生效。

### 2.8 等价 CLI（不进 MCP 也能用）

```powershell
<venv-python> -m ir_test_runner.project_tools_cli inspect  <project-dir>
<venv-python> -m ir_test_runner.project_tools_cli validate <project-dir>
<venv-python> -m ir_test_runner.project_tools_cli preview  <project-dir> --page 0 --out <repo-root>/tmp/preview.png
```

CI/回归：

```powershell
$env:QT_QPA_PLATFORM = "offscreen"
<venv-python> -m pytest -q tests/test_ws_mcp_server.py tests/test_project_tools.py tests/test_mcp_jit_scripts.py
```

---

## 3. 使用 Designer 创建与编辑 Runner 工程

### 3.1 启动与三栏工作台

```powershell
Set-Location <repo-root>
<venv-python> -m ir_test_designer --project <project-dir>     # 不带 --project 则从默认空工程开始
```

- 左侧竖排导航（`NaviBar`）两组：**配置**（解决方案级配置页）与**界面设计**（三栏画布页）。
- 三栏布局（分割条初始 220 / 760 / 300 px）：
  - **左：控件箱**（`控件箱` 标题栏，两个分组「基础控件」「高级控件」，13 种基础 + 4 种高级控件）；
  - **中：画布**（多页 `TabBarEx` + 对齐/撤销工具条 + 1008 px 内容栅格 + 6 px 对齐引导线 + 8 方向手柄）；
  - **右：属性编辑器**（`PropertyTreeView` + 分组树形属性表，支持 `<混合>` 多选批量编辑）。
- 中栏页签：`画布`（页签 0）与 `流程树编辑器`（页签 1）——「配置 → 流程编排」会跳到流程树编辑器。
- 状态栏右侧常驻 `问题 N`（静态校验条目数），左侧为工程名与「错误 x / 共 y 条」。
- 配置页树结构：
  - `解决方案` → `基础配置`、`通信配置`；
  - 每个工程 → `流程`（`流程管理`、`流程编排`）、`变量管理`、`资源管理`、`Python 脚本`。
- `通信配置`页 4 个分页：`串口设备（COM）` / `VISA 仪器` / `本机工位（Workbench）` / `TCP / 网口设备`。固定的本机连接写入本机 `QSettings("IR Test Platform", "local")`，**绝不写进工程文件**；换机或设备未插只影响本机可用性，不阻断编辑与运行。

### 3.2 画布操作与对齐

| 操作 | 方式 | 备注 |
|---|---|---|
| 放置控件 | 从左栏控件箱拖入 / 双击控件箱条目 | 预览模式（`Ctrl+R` 打开的窗口）下控件箱只读，不会插入控件 |
| 微调位置 | `方向键` = 1 px；`Shift+方向键` = 对齐栅格步长（`GRID_SIZE`） | 每次移动都进 `QUndoStack`，可 `Ctrl+Z` |
| 删除 | `Delete` | 仍被流程/绑定引用时会有引用保护提示 |
| 取消当前操作 / 取消选择 | `Esc` | 拖拽/缩放中按 `Esc` 回到原状 |
| 改标题 | 画布上**双击**控件（或右栏改 `title` 属性） | 页签标题双击可重命名页签 |
| 对齐 | 工具条 11 个动作：左/垂直居中/右/上/水平居中/下 + 纵向等间隔/横向等间隔 + 等宽/等高/同大小 | 以**主选**控件为基准；右键菜单「对齐与大小」等价 |
| 撤销/重做 | `Ctrl+Z` / `Ctrl+Y`（工具条同款按钮） | 全链路 `QUndoStack`（`CMD_ID` 1001–1006），跨页按 `(page_id, widget_id)` 解析 |
| 预览 | `Ctrl+R`（菜单「预览窗口」） | 弹独立预览窗口，按运行器真实控件渲染 |
| 跳转问题 | 双击底部 `问题 N` 列表面板条目 | 自动切到对应页签/流程并选中节点 |

> 栅格约定：内容区 `x=16…1024`（1008 px 宽），页签间 12 px 栏距、行间 8 px 行距；示例工程全部按此排布，改布局时保持同规则可避免 Runner 出现滚动条。

### 3.3 核心绑定与交互属性

`bind` 只接受白名单键（`KNOWN_WIDGET_BIND_KEYS`）：`flow` / `flow_id` / `param` / `param_id` / `command` / `source` / `resource_id` / `channel` / `role` / `unit` / `format` / `field_id` / `feature` / `series` / `columns` / `x_source` / `y_source` / `x` / `y` / `args`。
**未知键直接校验报错**；`flow` 与 `flow_id` 指向不同流程、或指向不存在的流程/参数，也会报错。

| 键 / 属性 | 作用 | 示例 |
|---|---|---|
| `bind.flow_id` | 按钮点击 → 执行流程（`flow` 是别名，两者同用时以 `flow` 为准且必须指向同一流程） | `{"flow_id": "flow_scan_cmax"}` |
| `bind.param_id` | 输入控件 ↔ 工程参数（参数名会成为流程里可用的 `${name}`） | `{"param_id": "prm_cmax_frame_hz"}` |
| `bind.source` | KPI / label / led / table / plot / histogram 的数据源变量名（脚本输出、`_output_to_vars` 目标、参数名或内置变量如 `live`） | `{"source": "cmax_turning_integration_us"}` |
| `props.unit` | KPI 单位后缀（有单位且值非 `--` 时显示 `值 单位`） | `{"unit": "us"}` |
| `props.variant` | 按钮风格：`primary` / `success` / `danger` / `default` | `{"variant": "danger"}` |
| `props.checked` | 开关/复选框初始状态 | `{"checked": true}` |
| `props.on_commit` | **默认 `false`**：输入控件只在本地改值，不派发流程；设为 `true` 后仅在"真实操作提交"（回车、失焦、下拉选中、滑块释放）时派发 `bind.flow`，防止滚轮微调就狂发串口命令 | `{"on_commit": true}` |
| `props.gate_action` | 人工判定键动作：`pass` / `retry` / `skip` / `fail` / `toggle_pause` / `cancel`（未知值只告警不中断） | `{"gate_action": "pass"}` |
| `props.telemetry_action` | 后台遥测动作（点击即启停，不进流程队列）：`toggle_all` / `toggle_power` / `toggle_dmm` / `start_all` / `stop_all` | `{"telemetry_action": "toggle_all"}` |
| `props.linkage` | 控件联动（纯 UI 启停）：布尔源用 `when_true_enable` / `when_true_disable`（为假时自动反向，除非显式给 `when_false_*`）；`combo`/`radio` 用 `value_map` | `{"linkage": {"when_true_enable": ["w_v2_btn_det_on"]}}` |
| `props.monitor_interval_ms` | 后台遥测轮询周期（下限 100 ms） | `{"monitor_interval_ms": 500}` |

联动示例（本工程 Tab 1 的"解锁开电"就是这么做的）：

```json
{
  "id": "w_v2_chk_unlock_pwr", "kind": "checkbox", "title": "解锁开电按钮 (联动)",
  "props": {"checked": true, "linkage": {"when_true_enable": ["w_v2_btn_cooler_on", "w_v2_btn_det_on"]}},
  "bind": {"param_id": "prm_v2_unlock_power"}
}
```

`props.linkage` 的取值规则：源值真 → 执行 `when_true_enable` / `when_true_disable`；源值假 → 若配置了 `when_false_*` 就按它执行，否则**自动反向**（真态 enable 的控件被禁用）。源控件永远不会把自己锁死。

### 3.4 静态校验

- 工具条/菜单的校验动作会跑 `validate_project(project, registry)`，结果进状态栏与 `问题 N` 面板；双击条目跳转到对应页签/流程节点。
- 覆盖范围：重复 ID、悬空流程/模块/脚本/参数/资源引用、子流程递归、`flow.branch` 条件 AST 白名单、`flow.manual_gate` 的 `only_when` 语法与空条件组、脚本路径越界、控件 `bind` 白名单与悬空绑定。
- `validate_ws_project`（MCP/CLI）比 Designer 内校验**多**两项：脚本文件是否真实存在于磁盘、控件重叠与未声明数据源告警。**发布前两者都要跑**。

### 3.5 保存与并发保护

- 保存基线：Designer 在加载工程时记录 `project.json` 的 SHA-256（`_loaded_revision`），**该 revision 同时覆盖所有外部脚本字节**。
- 保存前若发现磁盘 revision 变了（例如另一个 AI 通过 MCP 提交、或同事改了脚本），会弹「磁盘 revision 已变化 … 继续保存将覆盖磁盘上的这些更改。是否仍然保存？」——由人决定，绝不静默覆盖。
- 保存与 MCP 共用同一把跨进程 `project_write_lock`：读清单 → 校验 → 暂存 → `os.replace` 全在锁内，不会出现半提交。
- 快捷保存（`act_quick_save`）走同一保护逻辑；有未保存改动时切换工程会先询问「是否先保存？」。

### 3.6 在 Runner 中加载/切换工程

1. 顶栏 `… → 工程选择…`（`SelectProjDlg`，非模态）→ 选择工程目录（含 `project.json`）→ 确定后整窗重建控件与绑定。
2. 加载失败不会崩溃：状态栏给出中文诊断，窗口保留原工程内容。
3. 切换前必须**停止运行**；运行中切换会被拒绝（"正在执行"提示）。
4. 切换工程会重置会话级探测器影子状态（`integration_us` / `frame_hz` / `gpol_v` / 0x52 字段缓存）与 FX3 采集句柄，避免上一个工程的配置泄漏到下一个工程。

---

## 4. 如何变更电源（DP100 / UDP6730 / IT6332A）

### 4.1 工程侧解耦原理：换电源不改 `project.json`

流程节点只绑定**逻辑资源角色**，不认设备型号：

- `res_detector_power`（`kind=power_supply`，`role=detector_power`）
- `res_cooler_power`（`kind=power_supply`，`role=cooler_power`）

节点参数固定为 `power.set_output(resource_id=res_detector_power, channel=1, enabled=true/false)`。运行期会话按 role 去 `station.local.json` 的 `power.detector` / `power.cooler` 找真实设备与连接。

**结论：换电源只改本机 `station.local.json`，工程的 4 页签、12 条流程、62 个控件零改动。** 这也是把"机器相关"和"产品相关"隔离的唯一办法（禁止把串口/IP 写进入库的 `project.json`）。

角色别名（`_POWER_ROLE_ALIASES`，写哪个都能识别）：`detector_power` / `detector_pwr` / `det_pwr` / `det_power` / `res_det_pwr` / `res_detector_pwr` → `power.detector`；`cooler_power` / `cooler_pwr` / `tec_power` / `res_cooler_pwr` → `power.cooler`。

### 4.2 `station.local.json` 结构与模板（占位符）

```json
{
  "station_id": "fpa-line-01",
  "devices": {
    "det_pwr": {
      "kind": "power_supply",
      "driver": "dp100",
      "connection": {
        "driver_path": "<DP100_DRIVER_DIR>",
        "driver_id": "dp100",
        "driver_config": {
          "dll_path": "<DP100_DRIVER_DIR>/<DP100_DLL_NAME>",
          "serial": "<DP100_SERIAL>",
          "timeout_ms": 3000
        }
      }
    },
    "cooler_pwr": {
      "kind": "power_supply",
      "driver": "udp6730",
      "connection": { "port": "<POWER_SERIAL_PORT>", "baud_rate": 9600 }
    },
    "bench_pwr": {
      "kind": "power_supply",
      "driver": "it6332a",
      "connection": { "visa_resource": "<IT6332A_VISA_RESOURCE>" }
    }
  },
  "power": {
    "detector": { "device_id": "det_pwr", "channel": 1 },
    "cooler":   { "device_id": "cooler_pwr", "channel": 1 }
  },
  "detector": {
    "connection": { "port": "COMx", "baudrate": 115200 },
    "profile": "profiles/<DETECTOR_PROFILE>.jsonc",
    "power": { "device_id": "det_pwr", "channel": 1 }
  },
  "capture": { "backend": "fx3", "name": "\\?\\usb#vid_0000&pid_0000#<INSTANCE>", "valid_bits": 16 },
  "dmm": { "visa_resource": "USB0::0x05E6::0x6500::<SERIAL>::INSTR", "mode": "diode" }
}
```

字段规则（与代码逐一对应）：

- 顶层分节固定为 `devices` / `power` / `blackbody` / `detector` / `capture` / `dmm`（`_WORKBENCH_SECTIONS`）。
- `devices.<id>`：设备仓库条目（`kind`、`driver`、`connection`、可选 `capabilities`）。
- `power.<role>`：角色绑定（`device_id` 指向 `devices` 的键，可内联覆盖任意字段；`channel` 默认 1）。
- 里层字段优先级：**内联 `power.<role>` 覆盖 `devices.<id>`**，再补 `station_dir` / `sdk_dll` / `role` / `channel`。
- `detector.power`：**探测器供电联锁**，缺失时拒绝下发任何探测器寄存器指令。
- 相对路径（`profile` / `features` / `dll_path` / `driver_path` / `config_path` / `library`）一律相对 `station.local.json` 所在目录解析。
- SDK 定位顺序：分节里的 `sdk_dll`/`sdk_prefix`/`dll_path`/… → 环境变量 `IR_STATION_DLL` → 工位目录及其 `bin/ sdk/ drivers/ lib/` → 当前目录。
- 网口/串口设备的 `connection` 会**原样 JSON 序列化**后传给冻结 SDK 的 `IR_OpenDevice(kind_code, payload, …)`：除 DP100 外本仓库不做键名校验，**键名以冻结 SDK 契约为准**（上面的 `host`/`port`/`port`/`baudrate` 只是两种常见形式）。

### 4.3 三种电源的能力矩阵（红线）

| 电源 | `driver` 取值 | 通道 | 是否写设定值 | 连接字段要求 |
|---|---|---|---|---|
| DP100（含 external-power 桥） | `dp100` / `external-power` | 仅 1 | ❌ **从不写**（传了也被忽略） | **严格**：`connection` 必须恰好是 `{driver_path, driver_id, driver_config:{dll_path, serial, timeout_ms}}`，多一个/少一个键都报错；`serial` 只能是可打印 ASCII |
| UDP6730 | `udp6730` | 仅 1 | ❌ **从不写**（传了也被忽略） | 仅串口，用 `port` 和 `baud_rate`（默认 9600） |
| IT6332A | `it6332a` | 1 / 2 / 3 | ✅ 唯一支持 | 串口用 `port` 与 `baud_rate`，VISA 用 `visa_resource`；**使能时必须同时给 `voltage_v` 与 `current_limit_a`**，只给一个会报 `it6332a requires voltage_v and current_limit_a together` |

> **红线原文（`hardware_drivers` 模块文档）**：`DP100 (IR_EXTERNAL_POWER)` 与 `UDP6730` 是 output-only 桥，本模块**绝不**写电压/电流设定值，只切输出开关并读回；传入的设定值被忽略而不是应用。会话侧再叠一层：`_OUTPUT_ONLY_POWER_KINDS = {dp100, external-power, udp6730}`，即使节点参数写了 `voltage_v` 也不会下发。

### 4.4 换电源五步

Runner 顶栏「工位配置…」支持新增/移除多台电源设备，并分别把设备映射到「探测器供电」和「制冷机供电」，不再按固定 COM 口配置两路电源。设备型号选择 IT6332A、UDP6730 或 DP100 后，通过型号对应的表单填写参数，必要时展开高级 JSON，通道会按型号校验。旧版 `power.detector` / `power.cooler` 内联配置会在打开弹窗时转换为可编辑设备与用途映射。弹窗枚举和保存配置不会打开电源或改变输出状态。应用新的设备连接时，Runner 只释放旧驱动的缓存通信句柄，不发送上电、断电或 V/I 设定命令。

1. **备份本机工位配置**：`station.local.json` 改名留存（它不在版本库里，丢了要重配）。
2. **改 `devices`**：新增/替换设备条目（`driver` + `connection`）。DP100 请严格按 4.3 的键集合写。
3. **改 `power.<role>`**：把 `device_id` 指向新设备键，确认 `channel` 在允许范围内（IT6332A 可 1/2/3，其余只能 1）。
4. **补齐 `detector.power`**：指向同一个探测器电源（或新电源）并给 `channel`——**漏了它，初始化/0x52 写入会被联锁拒绝**。
5. **Runner 里点「切换工位」重载**，然后按顺序验证：
   - 开探测器电源 → Tab1 `探测器功耗/电流` KPI 有值（读回来自电源本身）；
   - 「探测器初始化」成功（说明 `detector.power` 联锁与串口都通）；
   - 「关闭探测器电源」→ 无"串口句柄关闭失败"报错（DP100/UDP6730 路径也会先关句柄再断电）；
   - 若是 IT6332A：先用一次显式设定值的流程（节点给 `voltage_v` + `current_limit_a`）确认写设定值生效，再回到产测流程。

### 4.5 常见错误与定位

| 现象 | 根因 | 处理 |
|---|---|---|
| `unsupported power device kind: 'xxx'` | `driver`/`kind` 拼写不在 `{dp100, external-power, udp6730, it6332a}` | 改 `driver` 值 |
| `dp100 connection must be exactly [...]` | DP100 的 `connection` 键多了/少了 | 严格按 4.3 键集合重写 |
| `dp100.driver_config.serial must use printable ASCII` | 序列号里有中文/不可见字符 | 从设备铭牌重新录入 |
| `it6332a requires voltage_v and current_limit_a together` | 使能时只给了电压或只给了限流 | 两个都写 |
| `... channel must be one of [1]` | 给 UDP6730/DP100 写了 `channel: 2` | 改回 1 |
| `未配置探测器供电联锁，拒绝下发探测器寄存器指令` | `detector.power` 缺失 | 补 `detector.power`（见第 5 章模板） |
| 断电瞬间报 `关闭探测器串口句柄失败，已中止断电` | 串口正在被别的进程占用/句柄异常 | 关闭占用端口的工具（串口助手、旧版上位机）后重试；平台会**中止断电**而不是带着悬挂句柄断电 |

---

## 5. 如何接入黑体（PCN7-LT / DCN1000）与控温跟踪曲线

### 5.1 `station.local.json` 的 `blackbody` 配置

黑体控制走**冻结 `IR_station.dll`** 桥（`_BLACKBODY_KINDS = {pcn7-lt, dcn1000}`，SDK kind 码 2 / 3），因此配置结构是"型号 + connection"：

```json
{
  "blackbody": {
    "device": "pcn7-lt",
    "connection": { "host": "<BLACKBODY_IP>", "port": 10001 }
  }
}
```

```json
{
  "blackbody": {
    "device": "dcn1000",
    "connection": { "port": "COMx", "baudrate": 115200 }
  }
}
```

字段规则：

- 型号读取顺序：`device` → `model` → 默认 `pcn7-lt`；若写了 `sdk_kind` / `kind` 且属于受支持集合，则以它为准。型号不在 `{pcn7-lt, dcn1000}` 时直接报 `工位 blackbody 设备型号 xxx 不受冻结 SDK 支持`。
- `connection` 会原样 JSON 化后交给 `IR_OpenDevice`：**键名以冻结 SDK 契约为准**，上面 TCP/串口两例只是常见形式，现场以设备手册/SDK 文档为准。
- 黑体不参与"探测器供电联锁"；但黑体的设置温度会经 `IR_SetBlackbody` + `IR_WaitBlackbodyStable` 走同一 owner 调度，**不要**在另一个进程里同时开黑体上位机，否则会出现 owner 冲突/超时。

### 5.2 工程侧：资源 + 流程节点

**1）加资源**（`resources`，`designer` 的「配置 → 资源管理」也可以加）：

```json
{"id": "res_blackbody", "name": "黑体（PCN7-LT）", "kind": "blackbody", "role": "blackbody_source", "params": {}}
```

> `kind` 必须是 `blackbody`：`blackbody.command` 的 `required_resource_kind="blackbody"`，资源类型不符会被静态校验拒绝。

**2）`blackbody.command` 的 4 个操作（注意：参数名是 `operation`，不是 `action`）**

| `operation` | 语义 | 关键参数 | 主要输出 |
|---|---|---|---|
| `standby` | 待机（停止控温） | `resource_id` | `standby=true` |
| `read_abs_temp` | 读取**绝对温度**（做跟踪曲线用这个） | `resource_id` | `actual_c` |
| `set_abs_temp` | 设置绝对温度并等待稳定窗口 | `resource_id`、`target_c`、可选 `tolerance_c` / `stable_window_ms` / `timeout_ms` | `actual_c` / `setpoint_c` / `standby=false` |
| `read_ambient_temp` | 读取环境温度 | `resource_id` | `ambient_c` |

同义写法（`_BLACKBODY_OPERATION_ALIASES`）：`read_absolute_temp` ≡ `read_abs_temp`，`set_absolute_temp` ≡ `set_abs_temp`，也接受中文 `读取绝对温度` / `设置温度` / `读取环境温度` / `待机`。

**3）`blackbody.wait_stable`（独立模块，专用于"设温 + 等稳"）**

```json
{"id": "n_bb_wait", "module_id": "blackbody.wait_stable", "name": "黑体控温 60 ℃",
 "params": {"resource_id": "res_blackbody", "target_c": 60.0, "tolerance_c": 0.05,
            "stable_window_ms": 3000, "timeout_ms": 60000}}
```

输出：`actual_c` / `setpoint_c` / `target_readback_c` / `stable`。实机走冻结 SDK 的 `IR_SetBlackbody` + `IR_WaitBlackbodyStable`；仿真直接回读设定值并把 `stable` 置真（**不得据此判断实机已稳**）。

> `tolerance_c` / `stable_window_ms` / `timeout_ms` 在 `blackbody.command` 的模块 `ParamDef` 里**没有列出**（模块面板可能不显示），但处理器会读取；需要时用 MCP/JSON 直接写在节点参数里。

### 5.3 稳定判据：`analysis.stability_check`

```json
{"id": "n_bb_stable", "module_id": "analysis.stability_check", "name": "黑体稳定判定",
 "params": {"criterion": "blackbody", "samples": "${blackbody_samples}", "setpoint": 60.0,
            "_output_to_vars": {"stable": "blackbody_stable", "tail_span": "blackbody_tail_span",
                                "tolerance": "blackbody_tolerance", "sample_count": "blackbody_samples_n"}}}
```

判据（`fpa_algorithms.evaluate_stability`，来自 `FPA改` R01/R02/R08/R13）：

| `criterion` | 默认 `min_points` | 默认 `tail_points` | 判稳条件 | 默认容差 |
|---|---|---|---|---|
| `blackbody` | **30** | **15** | 采样数 ≥ 30，且**尾部 15 点各自与其均值之最大绝对偏差** ≤ 容差 | 设定点 ≤ 35 ℃ → **0.002 ℃**；> 35 ℃ → `setpoint × 0.0004`（0.04 %） |
| `diode_temp` | 10 | 10 | 尾部**极差（max−min）** < 容差 | 0.01 K |
| `cooler_slope` | 10 | 10 | 先取"首个 < `current_threshold_a`(默认 0.35 A) 的采样"之后的数据，再要求尾部斜率 \|slope\| ≤ 容差 | 0.005 /点 |

> **注意**：黑体判据用的是"最大绝对偏差 ≤ 容差"，不是"极差 ≤ 容差"（后者是 `diode_temp`）。设 60 ℃ 时容差 = 60 × 0.0004 = **0.024 ℃**。
> `samples` 可以传列表变量（`"${blackbody_samples}"`），也可以直接传变量名字符串（`"blackbody_samples"`）——处理器两种都支持；缺值/含非有限值会明确抛错，绝不"默认稳"。

输出：`stable` / `criterion` / `tail_span` / `slope` / `tolerance` / `sample_count`。

### 5.4 做出"黑体温度实时跟踪曲线"（完整配方）

**显示层（不需要写代码）**：把 `read_abs_temp` 的 `actual_c` 映射到 `blackbody_temp_c`，再在画布放：

- `plot1d`（`LiveCurveCanvas`），`bind.source = "blackbody_temp_c"`：每个 trace 步的标量会被自动追加成**历史曲线**（本工程 Tab 2 的 Cmax 曲线就是同一机制）；
- `kpi`，`bind.source = "blackbody_temp_c"`，`props.unit = "C"`：显示当前温度；
- （可选）`plot1d` 绑定**列表变量** `blackbody_samples`：`_render_plot` 会把整个数值序列画成一条曲线，适合流程结束后的整段回看。

**流程层（含采样序列 + 稳定判定）**：由于 `flow.loop` 每轮会覆盖同名标量，做"序列判据"需要一个 10 行的累加脚本。用第 2 章的 MCP 工作流把它落盘为 `scripts/append_sample.py`（零 Qt）：

```python
"""把每轮标量追加进列表变量（零 Qt）。reset=true 时先清空。"""

def run(ctx, inputs, params):
    name = str(params.get("list_var") or "samples")
    samples = list(inputs.get(name) or [])
    if bool(params.get("reset", False)):
        return {name: [], "sample_count": 0}
    value = params.get("value", inputs.get("value"))
    try:
        number = float(value)
    except (TypeError, ValueError):
        return {name: samples, "sample_count": len(samples)}
    if number == number and abs(number) != float("inf"):   # 过滤 NaN / Inf
        samples.append(number)
    return {name: samples, "sample_count": len(samples),
            "last_sample": samples[-1] if samples else None}
```

完整流程（可直接作为 `add_flow` 的 `flow` 载荷）：

```json
{
  "id": "flow_bb_track",
  "name": "黑体 60 ℃ 控温跟踪（30 点）",
  "group": "黑体",
  "nodes": [
    {"id": "n_bb_reset", "module_id": "script.python", "name": "清空采样",
     "params": {"script_id": "scr_append_sample", "list_var": "blackbody_samples", "reset": true,
                "_output_to_vars": {"blackbody_samples": "blackbody_samples", "sample_count": "blackbody_samples_n"}}},
    {"id": "n_bb_set", "module_id": "blackbody.command", "name": "设置 60 ℃",
     "params": {"resource_id": "res_blackbody", "operation": "set_abs_temp", "target_c": 60.0,
                "tolerance_c": 0.05, "stable_window_ms": 3000, "timeout_ms": 60000,
                "_output_to_vars": {"actual_c": "blackbody_temp_c", "setpoint_c": "blackbody_setpoint_c"}}},
    {"id": "n_bb_loop", "module_id": "flow.loop", "name": "采样 30 次", "params": {"mode": "count", "count": 30, "var_name": "i"},
     "children": [
       {"id": "n_bb_read", "module_id": "blackbody.command", "name": "读取绝对温度",
        "params": {"resource_id": "res_blackbody", "operation": "read_abs_temp",
                   "_output_to_vars": {"actual_c": "blackbody_temp_c"}}},
       {"id": "n_bb_append", "module_id": "script.python", "name": "追加采样",
        "params": {"script_id": "scr_append_sample", "list_var": "blackbody_samples",
                   "value": "${blackbody_temp_c}",
                   "_output_to_vars": {"blackbody_samples": "blackbody_samples", "sample_count": "blackbody_samples_n"}}},
       {"id": "n_bb_gap", "module_id": "flow.countdown", "name": "采样间隔 1000 ms", "params": {"duration_ms": 1000}}
     ]},
    {"id": "n_bb_stable", "module_id": "analysis.stability_check", "name": "黑体稳定判定",
     "params": {"criterion": "blackbody", "samples": "${blackbody_samples}", "setpoint": 60.0,
                "min_points": 30, "tail_points": 15,
                "_output_to_vars": {"stable": "blackbody_stable", "tail_span": "blackbody_tail_span",
                                    "tolerance": "blackbody_tolerance", "sample_count": "blackbody_sample_count"}}}
  ]
}
```

界面配套（`add_widget` 两条）：

```json
[
  {"op": "add_widget", "page_id": "page_v2_power",
   "widget": {"id": "w_bb_plot_temp", "kind": "plot1d", "title": "黑体温度跟踪 (℃)",
              "x": 16, "y": 600, "w": 498, "h": 36,
              "props": {"unit": "C"}, "bind": {"source": "blackbody_temp_c"}}},
  {"op": "add_widget", "page_id": "page_v2_power",
   "widget": {"id": "w_bb_kpi_temp", "kind": "kpi", "title": "黑体当前温度",
              "x": 526, "y": 600, "w": 243, "h": 36,
              "props": {"unit": "C"}, "bind": {"source": "blackbody_temp_c"}}}
]
```

操作与判读：

- 点流程按钮后，`黑体温度跟踪` 曲线每 1 s 追加一个点（`flow.countdown` 1000 ms + 读取耗时）；
- 30 点结束后 `blackbody_stable` 为真/假，`blackbody_tail_span` 给出尾部极差，`blackbody_tolerance` 给出实际容差（60 ℃ 时为 0.024 ℃）——这三个值一起看才知道"为什么稳/不稳"；
- 仿真模式只能验证流程接线与判据逻辑（`read_abs_temp` 返回设定值），**不能**用于验证真实控温性能。

### 5.5 串联 KB 两点校正（黑体高低温参考帧 → NUC 图）

```json
{"id": "flow_bb_kb_nuc", "name": "黑体两点 KB 校正", "group": "黑体", "nodes": [
  {"id": "n_kb_set_low", "module_id": "blackbody.command", "name": "设置低温点 30 ℃",
   "params": {"resource_id": "res_blackbody", "operation": "set_abs_temp", "target_c": 30.0}},
  {"id": "n_kb_low_acq", "module_id": "capture.acquire_batch", "name": "采集低温帧", "params": {"resource_id": "res_fx3", "frames": 60, "discard": 12}},
  {"id": "n_kb_low_stats", "module_id": "analysis.frame_stats", "name": "低温均值帧",
   "params": {"_output_to_vars": {"mean_image": "mean_low", "mean_dn": "mean_low_dn"}}},
  {"id": "n_kb_set_high", "module_id": "blackbody.command", "name": "设置高温点 60 ℃",
   "params": {"resource_id": "res_blackbody", "operation": "set_abs_temp", "target_c": 60.0}},
  {"id": "n_kb_high_acq", "module_id": "capture.acquire_batch", "name": "采集高温帧", "params": {"resource_id": "res_fx3", "frames": 60, "discard": 12}},
  {"id": "n_kb_high_stats", "module_id": "analysis.frame_stats", "name": "高温均值帧",
   "params": {"_output_to_vars": {"mean_image": "mean_high", "mean_dn": "mean_high_dn"}}},
  {"id": "n_kb_acq", "module_id": "capture.acquire_batch", "name": "采集待校正场景帧", "params": {"resource_id": "res_fx3", "frames": 60, "discard": 12}},
  {"id": "n_kb_stats", "module_id": "analysis.frame_stats", "name": "场景均值帧",
   "params": {"_output_to_vars": {"mean_image": "mean_frame"}}},
  {"id": "n_kb_nuc", "module_id": "analysis.kb_nuc", "name": "两点 KB 校正",
   "params": {"mean_low_var": "mean_low", "mean_high_var": "mean_high", "frame_var": "mean_frame",
              "_output_to_vars": {"nuc_image": "nuc_image", "k_mean": "kb_k_mean", "b_mean": "kb_b_mean",
                                  "nuc_mean_dn": "nuc_mean_dn", "nuc_std_dn": "nuc_std_dn"}}}
]}
```

- 三个变量名参数是 `mean_low_var` / `mean_high_var` / `frame_var`（**值是变量名，不是 `${…}` 表达式**）。
- 输出 `nuc_image` 可直接绑到 `plot2d`，`nuc_mean_dn` / `nuc_std_dn` 绑 `kpi`。
- 校正前后的温差必须足够大（本配方 30 ℃ 与 60 ℃），否则 `mean_high - mean_low` 过小会让 K 增益爆炸——`analysis.kb_nuc` 会对单点/缺参考帧给出优雅降级，但**降级结果不能当校正结果用**。

### 5.6 边界与红线

- 黑体只能经冻结 `IR_station.dll` 桥控制；**不改 ABI、不加新指令**。
- 同一黑体只能有一个 owner（本平台会话）。同时开厂商上位机会抢占连接。
- `blackbody.command` 的 `set_abs_temp` 会**同步等待**稳定窗口（默认窗口 3000 ms、超时 60000 ms），长时间阻塞时用「停止」按钮可协作取消（`flow.exit_loop` 在并行分支内为 no-op）。
- 仿真不建模黑体热惯性：`actual_c` 直接等于设定值，`stable` 恒真。

---

## 6. 实机高频排障速查

### 6.1 速查表

| # | 现象 | 最可能根因 | 立即处理 |
|---|---|---|---|
| 1 | 断电后 `COMx` 从设备管理器消失，再点初始化报串口不存在 | 探测器 USB-CDC 由自身供电，断电即掉口（**物理事实**） | 重新「开启探测器电源」→ 等 3–5 s →「探测器初始化」 |
| 2 | 未开电点「探测器初始化」或 0x52 写入，报 `未配置探测器供电联锁…` 或 `supply output is not enabled` | `detector.power` 缺失 / 电源未开 | 补 `detector.power`；先开探测器电源再下发 |
| 3 | FX3 画面不出图，标题显示「FX3 实时图像（未取流）」「（已停止）」「（探测器已断电 / 无信号）」 | 采集流未开 / 已停 / 探测器断电 | 开电 → 初始化 → 「开启 FX3 实时画面」 |
| 4 | 下发积分时间报 `积分时间 X us 超过帧周期 Y us（帧频 Z Hz）` | 50 Hz 帧周期 = 20000 μs；20 Hz = 50000 μs | 降积分时间或降帧频（`cmax_frame_hz`） |
| 5 | 50 Hz、15000 μs 积分下实测约 33.4 FPS（不是 50） | TC002A 的 **ITR 物理时序**：`T_int + T_readout + T_blank ≈ 30 ms`；应用层只把剩余帧周期作为 blank 下发，SDK 原样透传 | 见 6.2 #5：**不是**卡顿/掉帧，也不能用软件补帧；要提节拍只能降积分时间 |
| 6 | Tab2「② GPOL3 自动选点」报红 `GPOL曲线缺少明显的主下降段或两端平台` | 仿真不建模响应；或实机扫描范围/温度不对 | 仿真下属预期；实机按 6.2 #6 排查范围与温度 |
| 7 | Tab3 点了按钮却没弹人工判定 | `only_when="rms_over_count > 0"` 未命中 → `auto_bypass` | 属正常；日志有「条件未触发，自动放行」。要演练阻塞就把 `RMS 上限` 调到 1 |
| 8 | 导出后找不到 TIFF/HTML | 产物固定在 `<project-dir>/output/`（`--gui` / `--headless` / 快照执行均已锚定）；只有“纯内存工程”无目录可锚定 | 打开工程目录下的 `output/`；若把 `output_dir` 填成 `../xxx` 会被安全拒绝 |

### 6.2 逐条详解

**#1 断电即掉串口（正常物理现象）**
平台在断电前会先关闭探测器串口句柄（`detector power_off_fence` + `_release_detector_session`），并把 FX3 句柄一起释放。重新上电后驱动对象仍被缓存，下一次 CC 写入会自动重开新会话（"长连接秒切"）。如果重开失败，状态栏会给出具体串口与 ACK 诊断文本。

**#2 供电联锁三处闸门**
① 静态：`detector` 配置缺少 `power` 子块 → `未配置探测器供电联锁，拒绝下发探测器寄存器指令`；
② 运行：电源输出未开 → 驱动侧 `power_ready` 抛 `detector supply output is not enabled…`；
③ 断电中：`_admit_detector_op` 拒绝 `探测器正在断电，拒绝下发探测器寄存器指令`。
三处任一命中都说明**保护在工作**，不要绕过。

**#3 FX3 出图三条件**
`capture.open` 成功（标题变 `FX3 实时图像`）+ 探测器已上电并初始化 + 画面源 `live` 有帧。任一条不满足，标题会显示对应中文状态，`plot2d` 保持占位。若 `capture.open` 报 `采集设备未接入：工位 capture 配置缺少受支持的采集接口`，检查 `capture.backend` 是否为 `fx3`/`ir_station.acquisition`/`acquisition`/`simulation` 之一。

**#4 帧周期硬约束（代码校验）**
`detector.set_integration_time` 会计算 `period_us = 1_000_000 // frame_hz` 并拒绝 `integration_us > period_us`。50 Hz → 20000 μs、20 Hz → 50000 μs。本工程的 Cmax 扫描上限 17000 μs、GPOL 扫描积分默认 5000 μs 都在安全区；「扫描区间」行的 `积分 止(us)` 与「下发帧频与积分/空白」按钮会用**同一公式**提前拦截超限值（见 1.3）。

**#5 50 Hz + 15000 μs 积分实测约 33.4 FPS：ITR 物理时序，不是卡顿**

已核实的三层结论（可直接用于答疑与验收）：

1. **应用层只下发"积分 + 剩余 blank"，不是固定 15 ms**
   `detector_profile.set_integration_timing` 计算 `frame_budget_us = 1_000_000 // frame_hz`（50 Hz → 20000 μs），然后
   `blank_us = frame_budget_us - integration_us`，再编码成两条小端命令：
   `0x50 = integration_us`、`0x51 = blank_us`。
   例：50 Hz + 15000 μs → 下发 `0x50 = 15000 μs`、`0x51 = 5000 μs`（**不是**把 blank 固定成 15 ms）。
   这与 `optmeas-usb` 产测程序的 0x50/0x51 编码口径一致（同一套"积分 + 剩余空周期"语义）。
2. **SDK 层原样透传**：这两帧字节交给冻结 `IR_station.dll` 的 CC 发送接口，本仓库不做二次换算、不做帧率补偿、也不会把 15000 μs 改写成别的值。
3. **33.4 FPS 来自探测器硬件/ROIC 的 ITR 模式**：TC002A 在 ITR（先积分后读出）下，一帧的物理周期是
   `T_int + T_readout + T_blank ≈ 30 ms`（15000 μs 积分时约 33.4 FPS）。这是**器件时序特性**，
   不是 UI 卡顿、不是 USB 带宽不足、也不是平台丢帧；软件无法"补帧"，只能降低积分时间（或接受该节拍）。

工程侧可依赖的两条硬判据：
① 帧周期硬约束（#4，`integration_us > 1_000_000 // frame_hz` 直接报错）；
② `capture.acquire_batch` 按 `frames + discard` 计数取帧，超时报 `FX3 live capture did not return N frames within X ms`。
若出现该超时，先降 `frames`/`scan_frames`，再查 USB 带宽与是否有第二个程序占用采集卡——**不要**因为 FPS 数字低于帧频设定就去改积分时间编码。

**#6 GPOL3 报红的排查顺序**
① 确认温度：120 ℃ 档的 GPOL 响应才有明显主下降段；室温下曲线本就平坦。
② 确认扫描范围：本工程用 1.50→3.00 V（0.1 V 等间隔 16 点，刻意避开 1.0 V 附近早期陡降）；如果响应拐点不在该区间内，会报"缺少主下降段或两端平台"。验收基线：内联 Golden Vector（1.50–3.00 V / 0.01 V 共 151 点）命中 **2.79 V**。
③ 确认积分时间固定（`gpol_tint_us`）且每点帧数足够（`scan_frames`，默认 40）。
④ 看报告/日志里的 `gpol3_invalid_reason` 原文，四种原因分别指向：值域/递增、点数不足（<12）、步长不匀、形状不合格。
⑤ 曲线本身有问题（不单调、缺两端平台）时，先修扫描设置，不要改算法阈值。

**#7 条件门"没弹窗"**
`only_when` 求值为假即 `auto_bypass`，这是为了防止"每次都弹窗导致操作员条件反射点通过"。要看真实弹窗：把 `RMS 上限` 设为 1（所有像元超标）再点按钮，标题栏会出现「人工判定（第 1 次 · 剩余 x.x 秒）」，且 `allow_auto_pass=false` 时**永不自动通过**。判定键的 6 个动作与语义见 1.4。

**#8 产物落在哪里、以及两个易踩点**
见 1.5 与 1.7-2：`--gui <dir>` / `--headless <dir>` / `load_snapshot(dir)` 三条路径都已锚定工程目录，导出固定写 `<project-dir>/output/`；只有"纯内存工程"无目录可锚定。两个易踩点：
- `output_dir` 里带 `..`（如 `../out`）会被**明确拒绝**（`输出目录禁止包含 .. 路径逃逸`）；
- 绝对 `output_dir` 必须落在解析出的根目录**之内**，否则报 `输出目录必须位于工程输出根目录内`。

**附加：关窗/切工程时的隔离**
关闭 Runner 窗口会停止后台遥测线程、释放 FX3 与探测器句柄；切换工程会递增 UI generation，使旧的取流回调按代次被丢弃（不会把旧工程的帧画到新工程）。若切换时提示"正在执行，停止后再切换工位"，说明还有流程在跑，先点「停止」。

---

## 附录 A：关键变量、输出与文件

| 变量 | 产出节点 | 含义 |
|---|---|---|
| `cooler_power_w` / `cooler_current_a` / `cooler_voltage_v` | `flow_cooler_on/off`、后台遥测 | 制冷机功耗/电流/电压 |
| `det_power_w` / `det_current_a` / `det_voltage_v` | `flow_det_on/off`、后台遥测 | 探测器功耗/电流/电压 |
| `dmm_voltage` / `dmm_unit` | `dmm.read`（`mode=diode`）、后台遥测 | 二极管压降 |
| `live` / `live_view_on` | 运行器内置 | FX3 实时帧源 / 实时视图开关 |
| `scan_points` / `gpol_points` | `append_scan_point.py` | 扫描点列表（跨按钮交接载体） |
| `scan_count` / `last_scan_mean_dn` | `append_scan_point.py` | 列表长度 / 本点均值 |
| `cmax_valid` / `cmax_turning_point` / `cmax_turning_integration_us` / `cmax_second_difference_dn` / `cmax_dn` / `cmax_invalid_reason` / `cmax_result` | `cmax_knee.py` | Cmax 选点结果（1 基序号） |
| `half_well_dn` / `tint_half_well_us` / `recommended_hz` | `cmax_knee.py` | 半阱投影与推荐帧频 |
| `gpol3_valid` / `gpol3_v` / `gpol3_point_index` / `gpol3_mean_dn` / `gpol3_steepest_slope_dn_per_v` / `gpol3_threshold_slope_dn_per_v` / `gpol3_invalid_reason` / `gpol3_result` | `gpol3_select.py` | GPOL3 选点结果 |
| `mean_image` / `rms_image` / `mean_dn` / `rms_mean_dn` / `img_over_count` / `rms_over_count` | `analysis.frame_stats` | 同批帧统计（TIFF/HTML 的输入） |
| `rms2_dn2` / `pixel_inverted` | `append_scan_point.py`（每点派生） | PTC 纵轴（RMS²，缺失为 `None`）/ 像素反相口径 |
| `gpol_sweep_items` / `cmax_sweep_items` | `build_sweep_list.py` | 由区间参数生成的扫描点列表（`flow.loop` 的 `items`） |
| `gpol_sweep_count` / `cmax_sweep_count` | `build_sweep_list.py` | 扫描点数（2…500） |
| `frame_period_us` / `blank_us` / `blank_us_at_stop` | `build_sweep_list.py` | 帧周期、自动空白、扫描末点空白 |
| `itr_bit` | `build_sweep_list.py` | `0`=IWR / `1`=ITR（写 `0x52` ITR 位用） |
| `mean_tiff_path` / `rms_tiff_path` / `tiff_width` / `tiff_height` / `tiff_saved_ok` | `save_tiff.py` | TIFF 产物与尺寸 |
| `run_output_dir` | `save_tiff.py` / `export_html_report.py` | 本次实验的时间戳目录（第二个导出脚本复用它，4 个文件成组） |
| `html_report_path` / `info_json_path` / `report_ok` | `export_html_report.py` | 报告产物 |
| `gate_decision` / `gate_attempts` / `gate_passed` / `gate_triggered` | `flow.manual_gate`（本工程映射） | 人工判定结果 |
| `$project_dir` | 引擎注入（脚本 `inputs`） | 当前工程目录（绝对路径，仅供脚本内使用） |

| 文件 | 说明 |
|---|---|
| `<project-dir>/project.json` | 工程清单（**不含**脚本正文，只记 `scripts/*.py` 相对路径与 `entry`） |
| `<project-dir>/scripts/*.py` | 工程脚本（5 个零 Qt 脚本） |
| `<project-dir>/output/run_YYYYMMDD_HHMMSS/` | 默认归档目录（一次实验一个子目录，TIFF + HTML 同目录） |
| `station.local.json` | **本机**工位配置（不入库、不提交） |

## 附录 B：回归与自检命令

```powershell
Set-Location <repo-root>
$env:QT_QPA_PLATFORM = "offscreen"

# 1) 本工程单元 + 端到端回归
<venv-python> -m pytest -q tests/test_fpa_production_v2.py tests/test_fpa_production_e2e.py

# 2) MCP / 工程工具回归
<venv-python> -m pytest -q tests/test_ws_mcp_server.py tests/test_project_tools.py tests/test_mcp_jit_scripts.py

# 3) 静态自检（零错误零告警是发布门槛）
<venv-python> -c "import json;from ir_test_runner.project_tools import validate_ws_project as v;print(json.dumps(v('examples/ws1000-fpa-production-v2'), ensure_ascii=False, indent=1))"

# 4) 冒烟
<venv-python> -m ir_test_designer --smoke
<venv-python> -m ir_test_runner --smoke

# 5) 无界面跑一条流程（CI）
<venv-python> -m ir_test_runner --headless <project-dir> --flow flow_scan_cmax
```

## 附录 C：术语表

| 术语 | 含义 |
|---|---|
| Cmax | 积分时间扫描下"均值-积分时间"曲线的转折点，对应到饱和前的线性上端 |
| 半阱 / half_well | `(Cmin + Cmax)/2` 对应的积分时间投影（并有 ±500 DN 的现场窗口口径） |
| GPOL3 | 120 ℃ 档 GPOL 曲线主下降段 10 % 斜率前缘的工作电压 |
| PTC | Photon Transfer Curve，本工程用 `RMS²(DN²) vs Mean(DN)` 每条扫描点的派生列 `rms2_dn2` 绘制 |
| `rms2_dn2` / `pixel_inverted` | 扫描点的派生字段：RMS 平方（PTC 纵轴，缺失为 `None`）/ 像素反相口径 |
| DN | Digital Number，探测器原始数字量（16 bit，0–65535） |
| 二阶差分 | `d2[i] = y[i] − 2y[i−1] + y[i−2]`，用于找"增量开始收敛"的拐点 |
| `only_when` | 人工判定门的触发条件；不成立自动放行，成立才弹窗 |
| `fail_on_invalid` | 选点脚本的失败策略；`true` 时无效即抛错让流程 `FAILED` |
| KB / NUC | 两点增益-偏置非均匀性校正 |
| owner | 同一物理设备的唯一持有者（句柄、调度、断电收尾都由它负责） |
| generation | 工程/UI 代次，用于丢弃切换或关窗后迟到的取流/遥测回调 |
| 修订号（revision） | `project.json` + 全部脚本字节的 SHA-256，用于并发提交的乐观锁 |
