# WS-1000 操作流程与 FPA 测试 Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 让操作员能从工位检查、看图调参、选点、现场校正，一路走到近态复核或长测，并能追溯每个结论用了哪批帧、哪次 B 和哪套判据。

**Architecture:** 保留 production-v2 与 drift-flicker 两个工程。Runner 管设备所有权、实时反馈和运行快照，工程定义操作顺序，纯算法层负责同批计算。两个工程通过版本化工作点清单交接，禁止共享可变运行上下文。

**Tech Stack:** Python、NumPy、PySide6 现有 GUI、工程 JSON 与脚本、pytest、离屏 Qt、虚拟时钟和假驱动。无新 SDK ABI。

---

## 设计依据与取舍

基线为 clean_test_plt 的 6f46458。开始编码前重新核对未提交的工程与脚本差异。下列行号指评审时的文件。本文只规划，不代表实施、审批或实机验收完成。

| 依据 | 对设计的影响 |
|---|---|
| 原生 WS-1000 标题区固定 40 px，连接条独立，存在 Ctrl+L、Ctrl+P 绑定。对照 docs/ws1000-development-spec.md、docs/ws1000-designer-spec.md、docs/ws1000-runner-spec.md 的 R-01、R-02 | 保留连接与任务分层。先实测快捷键作用、焦点、缩放和断连行为，再决定兼容映射。静态反编译无法证明真实点击效果 |
| 12 月 18–19 日 Paseo 主对话与关联复核材料 | 优先画曲线、选工作点、同批看图，再讨论卡控。刚打 B 与沿用旧 B 分开。过噪门限与单温／双温掩膜分别对照 |
| 配套 pyimageJ 工具 gpol_half_well.py、gpol_reference_maps.py、gpol_full_reanalysis.py、gpol_health_card.py、gpol_nearstate_drift.py、gpol_retest_isp.py | 固定小样本对算半阱、掩膜、近态和 ISP。复用算法契约与测试向量，不把外部盘符或脚本目录变成生产依赖 |
| optmeas-usb 的 processing/noise3d_dn.cpp、GjbDataProcess.cpp、FlickerPixelTest.cpp | 保留已有七分量黄金向量。闪元另做阈值、掩膜、计数边界对照。七分量一致不能证明闪元标准符合性 |

优先级按误操作后果排序。先解决供电路由与旧图误判，再开放一键应用。无黑体可立即走离线回放链。暂缓第五个页签、自动寻优上电、自动放行和通用协议编辑器。

## 操作员看到的流程

1. **选工位和来源**。常驻显示仿真／文件回放／真机、当前设备、供电确认来源、取流状态和最后有效帧时间。无黑体时可跑仿真或带标定素材的回放。真机仅开放不依赖黑体且联锁已满足的步骤，缺标定就明确显示不可计算项。
2. **看图调参**。左边只放 GPOL、积分、帧率、IWR/ITR、应用和撤回未应用输入。中间放锁窗宽窗位的实时图，可切自动拉伸。右边显示请求值、命令确认值、帧号、均值、P05/P95、相对上一稳定窗口的 ΔDN 和饱和比例。停流冻结标时间。无回读能力时禁止标作设备实测值。
3. **扫描选点**。先粗扫积分找接近半阱的可用区，再固定积分扫 GPOL 全档和下调区，最后对候选点复扫积分。区分 Cmax 拐点、半阱与闪元低谷。约 30000 DN 仅作特定量程的初始参考，按有效满量程、极性和黑电平核对。均值曲线带 P05–P95，颜色固定到工作点。点曲线预览，单独确认才写设备。
4. **校正与复核**。按 V1/V2 建 K、B 和有效掩膜，现场独立打 B，显示 B 龄和运行时长。近态使用当前 B，固定参考用于漂移。选择同一评估批联动查看 ORG、NUC、DPC、ISP，支持全屏、同坐标缩放、逐帧和闪元定位。缺 ISP 产物时显示缺失。
5. **交接与归档**。短测导出候选清单，空闲时切换到长测工程，人工核对设备、量程、极性和配方。交接只预填。运行、暂停、清理或仍有设备占用时禁止切换。报告首页列覆盖率、漏槽、异常和证据来源，再列曲线、图像与明细。

## 配方分工

| 配方 | 采集与计算 | 边界 |
|---|---|---|
| A 现场近态快检，试行 | 校正后同工作点连续 200 帧，前 100 求本轮 B，后 100 评价。已有独立 B 时另采完整 100 帧。记录 B 到首个评价帧的实际间隔，现场目标小于 10 分钟 | 两段帧号不交叠，丢帧或不足拒绝标准结果。历史单组百帧无独立 B 时仅允许标记为探索性分析 |
| B 预热复核，待试采 | 预热 1 小时，以预热完成为零点，每 120 秒启动一组，共 10 组各 100 帧，最后补连续 10000 帧。首组立即采时末组在第 18 分钟开始 | 默认按固定 B 观察，另选近态需额外独立 B 并单列帧数。万帧段单独排程。25 Hz 下净采集 400 秒，不能塞入两分钟槽 |
| C 5 小时温漂 | 35℃ → 20℃ 两点标定 → 仍在 20℃ 等待并独立打 Bₙ → 只读复验 → 观测温度。默认间隔 60 秒是可配等待值，另需稳定回读与独立批次。观测按 2／3／5 分钟遍历候选组合 | 默认固定 Bₙ。独立重打 B 开新版本，保留旧参考。27.5℃ 与 70℃ 分段预算，高温先试采验证均值满阱比例与逐像元削顶比例。无可靠回读不可声称温稳 |
| D 归因试验，后置 | 谷底和相邻档重测，按需补千帧与 30 分钟复采。对照双积分、控制板或供电链时一次只变一项，保留参考器件和遥测 | 原始数据同批换 B 属算法对照。复测轮数与独立器件数分列。对照不足不作硬件归因 |

两种时间均保留实际时间戳与单调时钟偏移。跨温度、预热、标定、复验及万帧补采在预算中单列。5 小时指观测窗口。每槽预检用实测切换、稳定、丢弃过渡帧、采集、计算和提交耗时之和对比周期，超预算先减点或延长周期。

## 拆分与验证顺序

依赖为 PR0 → PR1 → PR2 → PR3 → PR4 → PR5 → PR6。PR4 的纯算法夹具可在 PR0 后提前准备。每个 PR 单独运行下列测试，先保存失败证据，再最小实现并复测。共用文件按顺序交接，未通过的步骤保持禁用。每步仅提交本步路径，不覆盖现场修改。

### PR0　原生操作基线与离线夹具

- [ ] 对照上述三份规范，新增 docs/ws1000-operation-matrix.md。原生与当前版本按相同任务录入操作步数、焦点、可见控件、连接条状态、滚动距离、截图与 DPI。缺少等价项目时注明差异。原生仅用断开设备的安全环境，无法确认隔离则保留待验。
- [ ] 在 tests/test_ws1000_designer_parity.py、tests/test_ws1000_runner_live_media.py 固化离屏基线。覆盖 1366×768、1920×1080，100%、125%、150% 分开启动，记录逻辑视口。复核现有窄窗扫描页横向溢出和调参后 KPI 停在旧帧。
- [ ] 新增 tests/fpa_replay_cases.py，用可重复的小矩阵构造暗帧、饱和、零响应、固定偏置、慢跳变、斜纹、迟到帧与 NAK。任何离线流程误进设备打开函数立即使测试失败。
- [ ] 记录同机基线的首帧延迟、预览刷新间隔 P95、采集丢帧、峰值内存和报告大小。合入前同一夹具重复三次，超过基线波动区间须解释。可见界面单独走操作员评审。

### PR1　阻断错误的电源通道与设定值

- [ ] 在 tests/test_station_config_dialog.py 与 tests/test_direct_hardware_strict.py 复现 production-v2/project.json 第 1493、1518、1543、1568 行固定通道覆盖工位的问题。假设备配置探测器 CH2、制冷机 CH3，断言开关均走相应用途。另测两台独立 CH1 状态互不影响。
- [ ] 修改 examples/ws1000-fpa-production-v2/project.json 和 src/ir_test_runner/direct_hardware.py 第 980–988、2614–2692、3082、3170 行附近。用途解析得到唯一设备、通道、能力与连接，缓存键含工位版本、设备和通道。显式冲突拒绝执行，迁移清理旧 kind 和 connection。
- [ ] 联查 src/ir_test_runner/station_config_dialog.py、hardware_drivers.py 的设备清单、CC 联锁和断电栅栏。拒绝重复标识、通道越界、悬空引用和未授权共用输出。仅 IT6332A 有明确设定对时可写 V/I，删除隐含 12 V、2 A 回退。DP100、UDP6730 仅切输出，未知型号拒绝。
- [ ] 假驱动验证编辑、保存、预检、切工程均无输出写入，配置变动不得沿用旧句柄或已上电缓存。带电状态不明或有活动操作时拒绝重映射。断电期间拒绝新操作，故障仍执行安全清理。

### PR2　让调参结果在新帧可见

- [ ] tests/test_ws1000_runner_live_media.py 经真实按钮复现均值 1234 → flow_apply_gpol → 新帧 4321 后界面仍为 1234。积分按钮、暂停、停流、断流、失败重试都检查最终控件文本。
- [ ] 修改 src/ir_test_runner/ws_runner_window.py 第 2614、2664、2839、3108 行附近。实时字段由当前流更新，已结束流程保留报告快照。流代次、命令序号、确认时间、帧号和延迟共同判新。无法证明缓冲帧已排空时显示待稳定，NAK 保留上次成功值。
- [ ] 更新 production-v2 的 project.json 与 src/ir_test_designer/gui/live_image_canvas.py。固定显示量程下同批算 ΔDN，标注抽样与全阵列统计差别。预览只取最新帧，测量链独立保全帧序。离线回放随素材切换，仿真无响应模型时明示。
- [ ] 合入条件为按钮后新帧、数字和图像一致，旧会话迟到帧无法覆盖，固定 LUT 下亮度方向正确，预览未拖慢采集。离屏通过后用断开设备的可见窗口复核。

### PR3　按 WS-1000 整理工作区与选点

- [ ] tests/test_designer_gui.py、tests/test_ws1000_designer_parity.py 先测隐藏编辑器最小宽度、重复命令、流程跳转、缩放后的拖拽和选框。修改 src/ir_test_designer/gui/ 下 main_window.py、flow_editor.py、canvas.py，去掉隐藏页宽度约束，保留工程逻辑坐标与撤销历史。
- [ ] 调整 ws_runner_window.py 第 900、947、1392–1420 行附近与工程布局。保持标题和连接区，优先让图像和曲线伸缩，窄屏折叠次要信息。开始、停止、设备身份、确认值和主图无需横滚可见。旧工程坐标往返不变。
- [ ] tests/test_fpa_production_v2.py、tests/test_live_curve_canvas.py 覆盖平坦曲线、乱序、重复 X、空数据、单点、非有限分位数和不断刷新。修改 live_curve_canvas.py 与 production-v2 的 scripts/gpol3_select.py、append_scan_point.py、export_html_report.py。无效候选保留曲线和原因，清空旧推荐并禁用应用。同步工程描述与 fail_on_invalid=false。
- [ ] 从 Designer 拖入按钮、绑定流程、跳转、单步到 Runner 监视完成一次可见演练。保留一个设备所有者，监视不重开端口。原生快捷键实测前不占用冲突按键。

### PR4　近态与固定参考同批对算

- [ ] tests/test_drift_metrics.py 和 tests/test_drift_modules.py 增加 100、199、200 帧及外部 B 用例。src/ir_test_runner/drift_metrics.py 第 1811 行起当前会缩短前段，100 帧可能变成 98+2。标准配方入口强制精确帧数，探索模式显式记录切分。
- [ ] 在 drift_modules.py 第 1217 行及 drift_service.py 正常采样路径复用 compute_nearstate_flicker_report。提供当前批只读视图和带单位的参考图，区分原始均值图、K 修正域参考与 B 截距。缺失引用直接失败，禁止重采或将整栈放入 trace。
- [ ] 同评估帧分别计算时域异常、固定残差及交集。固定 DN、去盲后全阵列 σ、MAD 分栏，记录阈值、比较符、超限帧数、跳变次数和分母。单温／双温与过噪系数做交叉对照。斜纹按噪声保留原始结果与排除对照。禁止自动把固定残差扣作盲元。
- [ ] tests/test_drift_service_e2e.py 验证零响应、坏像元、掩膜极性、标定缓存淘汰重载和同批 ISP 对齐。保留 ORG 四时域、NUC 三空域、NETD、盲元、双路径闪元。固定偏置和慢跳变夹具分别触发对应诊断。ISP 观感指标单列，未经验证不得用作出货标准。

### PR5　配方排程与归档

- [ ] 在 tests/test_fpa_drift_flicker_e2e.py 与 tests/test_drift_service_e2e.py 先写 A/B/C 三条按钮路径。修改 examples/ws1000-fpa-drift-flicker/project.json、drift_service.py、drift_modules.py。工作点清单包括器件标识、GPOL、积分、模式、帧率、几何、极性、标定版本与校验值，任一不符禁止复用。
- [ ] 5 分钟周期按半开窗口验收 60 槽 × 4 点 = 240 行。最后计划槽起点 17700 秒，收尾 18000 秒，各点实际时间单列。验证 2 分钟 150 槽、3 分钟 100 槽。暂停仅安全边界确认，错过记 missed，停止保留已提交行，重开导出不创建空运行。
- [ ] 640×512、16 bit、万帧原始量约 6.10 GiB。先用分块模拟验证跨块连续跳变、方差与整批小样本一致。需二遍计算的指标预先声明可回放输入或临时存储需求，条件不足拒绝该项。禁止全栈浮点展开。默认不存 RAW，复核样本另行选择保存和空间预检。
- [ ] tests/test_drift_export_rows.py 核对 drift_report.py、drift_service.py 导出与 journal 的槽点集合、终态、B 龄、漏槽、输入来源、算法版本和掩膜版本。未存帧时报告明确无法重放，空数据不得显示通过。

### PR6　审批、报告与放行边界

- [ ] 对照 docs/superpowers/plans/2026-12-09-jit-mcp-scripts-and-fpa-v2.md 与 src/ir_test_runner/engine.py 的 flow.manual_gate、隔离脚本入口。先列出实际审批覆盖。将审核对象绑定到工程、脚本、配方和工位映射指纹，任一变更使旧确认失效。人工确认不能替代硬件联锁，脚本隔离不能充当安全沙箱。
- [ ] tests/test_fpa_production_e2e.py 验证拒绝、超时、运行中改配方和旧版本复用均不会发命令。试行曲线、盲评和独立批次验证分列，判据未冻结显示待复核。报告先给全档曲线、再给同批图像和诊断明细。
- [ ] 更新 docs/fpa-v2-operations-guide.md、docs/fpa-drift-flicker-guide.md、docs/current-phase.md 与 AGENTS.md 的实际能力。可见窗口、授权实机联锁、真实黑体稳定性和独立器件复验分别签收。缺任一项不得宣称相应能力已验收。

## 执行与停止条件

在仓库根目录将下列解释器占位符换成本机覆盖指定的解释器。每步先运行本步所列测试文件，使用相同命令复测。全量前确认测试环境隔离设备。

```powershell
$env:QT_QPA_PLATFORM = 'offscreen'
<venv-python> -m pytest -q tests/test_station_config_dialog.py tests/test_direct_hardware_strict.py tests/test_ws1000_runner_live_media.py
<venv-python> -m pytest -q tests/test_fpa_production_v2.py tests/test_drift_metrics.py tests/test_drift_modules.py tests/test_drift_service_e2e.py tests/test_fpa_drift_flicker_e2e.py tests/test_drift_export_rows.py
<venv-python> -m pytest -q
<venv-python> -m ir_test_designer --smoke
<venv-python> -m ir_test_runner --smoke
```

首个可交付版本到 PR2，离线演示调参、看图、判新帧与错误联锁。第二个版本到 PR4，完成扫参与近态同批复核。第三个版本到 PR6，完成长测、可追溯报告和审批回归。任一版本出现错误通道写入、陈旧帧被当新帧、仿真冒充实测或无效候选可应用，立即停止该版本放行。
