# 当前阶段目标与限制（P0–P3 闭环 + 简化仪器配置 + 双账单算法基座）

## WS-1000 调参和复核进度

[单点在环验收](superpowers/plans/2026-12-24-fpa-inloop.md) 使用 [工程专用 headless 入口](../examples/ws1000-fpa-inloop/run_headless.py) 串联工位预检、初始化和两种采集流程。按 Qt 产测的十批百帧规则选取第 5 名，计算该批全阵列 ORG 三维噪声。闪元另采 500 帧，用前百帧作背景、单位增益、后四组百帧独立统计。只保留 CSV 和 HTML。27.5 ℃ 是仿真设定，实机拍摄环境背景。该单点流程未覆盖温扫、半阱查找、双温 NUC、GJB 掩膜与正式判定。

产测 v2 与环境实验台在 Runner 页签右侧提供「测试流程」。在 Designer 中选中已绑定流程的普通按钮，勾选「列入测试流程」并保存。每个流程按页面顺序取首个标记入口。操作员展开步骤，选择「进入操作页」，核对参数后点击页面原按钮。电源解锁、停止、遥测、人工判定继续使用原页面控件。

Designer 按 Ctrl+R 可在末尾的「测试流程」页预览同一棵树。选择流程或子步骤，点击「进入操作页」即可滚动到对应按钮并聚焦。预览只定位控件。没有有效入口的工程保留原页数。预览沿用 Runner 浅色主题和页面缩放基准。

Runner 执行期间可以查看步骤，导航按钮锁定到工作线程退出。等待人工判定时，点击对应页签返回操作页。循环子步骤展示最近一次记录，父流程状态取自运行报告。切换工位后清空历史状态。当前范围为单流程导航和观察，Qt 产测的片号、工段、批次归档及跨流程自动接续仍待接入。

工位配置中的黑体和万用表均可选择「未接入」。应用后清除对应连接并禁用该仪器，实机流程调用未接入的仪器会报错。使用「保存到本机并应用」会覆盖该仪器原有的本机连接设置。通用 SCPI 万用表仅通过显式 VISA 地址接入，需与所用测量指令兼容，未做跨型号实机验收。电源清单的用途列显示已分配的用途和通道。

探测器断电时可以先跳到电源清单和用途映射。配置不会自动开输出。按台架规程上电后，在仪器接入页刷新，核对控制口与 DirectShow 采集源。已配置但未枚举的值继续保留，不作为连接证据。UDP6730 仅用串口，探测器与外设不能共用控制串口。

仪器接入按台架型号限定接口。IT6332A 和 DMM6500 可选串口或 VISA，DP100 使用 USB DLL 桥。PCN7-LT、DCN1000、艾瑞 200 使用 TCP，DCN1000 通过 Python DOC058 连接。SR800N 支持 RS232（含 USB 转串口）与 VIP 以太网 UDP 5200。依据厂家 6057060 Rev E §1.3.2、6057080 Rev A 第 11 页。已完成离线协议及配置回归，未做上述接口组合的实机验收。

Designer「通信配置 → 本机工位（Workbench）→ 工位配置」和 Runner 顶栏共用「仪器接入 → 电源清单 → 用途映射 → 核对配置」向导。Designer 仅保存本机文件，手选路径在当前窗口刷新资源时保留。Runner 可仅应用到会话或保存并应用。已打开的其他窗口需手动重载。变更供电映射时，旧输出状态未知或仍使能会阻止切换。对照电源实物标识、连接地址和通道核对两路供电。自检只核对配置与枚举信息，不证明设备在线或接线正确。

自动发现优先采用有效文件路径 `IR_STATION_CONFIG`，依次查找工程目录、启动目录（各向上最多三级）和用户目录下的 `.ir_workbench`、`.ir_station`、用户目录本身。每层依次检查 `station.local.json`、`config/station.local.json`、`station.json`。多个工程要固定使用同一工位，可指定同一个环境变量路径。

环境实验台首页的制冷机电流 KPI 通过 `props.auto_power_monitor=true` 请求双路只读回读，周期由 `monitor_interval_ms` 指定（样板 1 秒）。无驱动回读、单路报错或连续四个周期无更新显示 `--`。Runner 执行流程期间暂时禁用图像和曲线的 silx 分析，工作线程退出后再开放。

环境背景快速入口为 [FPA 环境实验台](../examples/ws1000-fpa-bench/project.json)。在 Designer 打开工程目录，用 Runner 顶栏选择工位并确认像素极性。已供电时核对读回后直接点击「初始化并出图」。该操作会下发首页工作点。扫描页使用首页积分和帧频，统计同批均值、空间分位数和逐像元时域总体标准差的全阵列均值。结果仅保留在会话中。正常完成自动回到首页 GPOL，停止或故障后须检查设备状态再决定是否手动恢复。

实机覆盖已供电台架的初始化、FX3 预览和九点扫描。初始化与调参复用已打开的电源驱动做输出状态检查。开关电源仍须按工位规程操作，单次读回不能证明制冷稳定。

新增[二类 FPA 工作点复核](../examples/ws1000-fpa-class-ii/README.md)。第一页回放关断和两档扫描的 CSV 汇总，在已有 20 ℃ 批次中寻找半阱并核对独立复测。第二页离线复核 120 ℃ 25000、35000、45000 DN 三档命中或缺档，并排展示 70 ℃ 两种 GPOL0 与 GPOL1 候选规则，同时核对功耗临时积分恢复计划与零帧闪元跳过守卫。默认使用合成示例，不采集设备数据。

产测与温漂工程保持独立，通过 `ir_test_runner.workpoint_handoff` 的可读 JSON 与 JSONC 工作点交接清单在空闲态预填工作点，不再强制文件 `SHA-256` 锁或器件文本死锁，方便按 SOP 手工微调参数；器件编号与签批差异贯穿预检日志、`journal` 与离线 HTML 报告。温漂第一页工作点确认表直接展示温度、GPOL、积分时间、帧频、模式、来源与状态，预检完成后进入 `ready` 就绪态，允许同一计划无缝续接 `35 ℃ → 20 ℃ → 独立 Bₙ → 复验 → 长测 → 报告`，同时拒绝在标定或实时取流中切换计划，并保证设备与工位的几何尺寸、像素极性优先于配方声明。`TemporaryPowerIntegrationScope` 将功耗测试临时积分限制在 `19500 μs` 内，强制要求明确的布尔 `ack_ok=True` 回执，缺失或 NAK 直接升级为 `CriticalFaultError`。`evaluate_flicker_verdict` 对 0 帧批次返回跳过而不判通过。运行器启用无边框单顶栏、八向边缘缩放与响应式页面容器，产测调参页收敛至 `680 px` 标准高度同屏显示。详见[二类测试流程与控件评估](fpa-class-ii-ui-review.md)与[温漂指南](fpa-drift-flicker-guide.md)。上述界面缩放与连续按钮链路均经离屏测试与假驱动核验，尚未完成桌面可见窗口人工签收、真实硬件测量或放行验收。

现有 `flow.manual_gate` 支持运行中人工判定。绑定工位和配方的版本审批、同批 ISP 联动看图以及实机连续万帧采集仍待实施。

## 1. 当前阶段主题

本分支（`clean_test_plt`）在 `feat/ir-test-platform` 基础上持续演进原生 PySide6 测试工程平台，包含两个独立包：

- **`ir_test_designer`**：工程设计器（页面组态、流程编排、Python 扩展编辑、工位与 DUT 配置、静态校验）。
- **`ir_test_runner`**：工程运行器（后续 P3–P6 接入无 Qt 执行引擎与不可变发布快照）。

## 2. 本阶段（P0–P3 模拟闭环）已完成目标

- **P0 工程与模块契约**：建立 `pyproject.toml` 双包结构与 `ModuleSpec` / `ModuleRegistry` 统一模块目录、`WidgetRegistry` 12 类控件契约。
- **P1 工程模型与静态校验**：
  - 目录式工程清单 `project.json` + 相对路径 `scripts/*.py`，保存前统一校验越界、重复路径与非文件冲突，全部内容暂存后以 `os.replace` 提交并在失败时回滚；缺失脚本直接报错，不用模板静默代替；
  - 静态校验（重复 ID、悬空流程/模块/脚本/参数/资源引用、子流程自递归、`ast` 白名单分支条件校验、脚本路径越界检查）与控件/页面/流程删除前引用保护。
- **P2 原生 PySide6 Designer**：
  - 四区工作台（工程导航/可拖拽控件框、多页 Tab 画布、8 方向手柄覆盖层与 6px 对齐引导线、`group_box` 容器嵌套、三段式流程编排、Python 脚本编辑器、工程配置、分组树形属性表 `<混合>` 多选编辑、底部问题双击跳转、`Ctrl+R` 弹出式预览）；
  - 全链路 `QUndoStack` 撤销/重做（`CMD_ID` 1001–1006，按 `(page_id, widget_id)` 跨页解析）。
- **P3 `ir_test_runner` 无 Qt 模拟/实机执行引擎（已落地）**：
  - 不可变 `RunSnapshot`（冻结内存字节 + SHA-256 摘要校验）；
  - 无 Qt 状态机 `RunnerEngine`（支持顺序、循环、`flow.exit_loop`、结构化条件分支、`flow.gateway` 多路网关、`flow.parallel` 受约束并发分支、子流程、人工判定门 `flow.manual_gate`、同进程脚本、系统职能变量 `$start_time/$elapsed_s/$step_name/$step_ok`、按源序执行可达的 `always` 取消清理、取消后输出回滚、迟到回调拦截及终结上下文拒绝复用）与 `--headless` CLI；
  - 零 Qt `DebugController`（节点断点与逐分支单步门控）+ Runner `ProcessDebugDlg`（`F9` / 顶栏菜单入口）、零 Qt `TagBus` 与声明式控件联动（`props.linkage`）、事件驱动后台多通道遥测（`props.telemetry_action`）、原生 `QPainter` 高帧率曲线控件（`LiveCurveCanvas`）与输入提交触发（`props.on_commit`）；
  - 零 Qt 通用探测器 Profile 与 CC 协议指令层（`detector_profile.py`，统一适配 `default 0x50/0x51` 与 S10 等 `fields` 跨段位域 `0x52` 配置，提供 `detector.set_integration_time` / `set_gpol` / `set_timing` / `set_config_field` / `send_raw_cmd` 与强制供电联锁，以及只读 MCP `inspect_detector_profile`）。
- **P3 增量（JIT 脚本交付 / 条件人工门 / FPA 产测 2.0 样板）**：
  - **MCP 原子脚本交付**：`edit_ws_project` 补齐 `upsert_script` / `delete_script` / `add_flow` / `update_flow`，与增量原子保存（只替换本次变更脚本 + `project.json`、脚本路径越界/大小写碰撞/无主文件覆盖拒绝、失败回滚保留备份）在同一把 `project_write_lock` 内完成；`test_ws_script` 支持「未落盘候选源码 / 已落盘工程脚本」两种模式的子进程契约验通（`-I -B -X utf8`、UTF-8 stdin、`QT_QPA_PLATFORM=offscreen`、独立临时 cwd、超时强杀），**它是受信候选代码的功能回归工具，不是 OS 级安全沙箱**。
  - **严格条件人工门**：`flow.manual_gate` 新增 `only_when` 与 `triggered` 输出；每轮先跑判定子节点，停请求 → 子节点失败 → 条件变量必须由本轮新产出 → 严格求值，条件不成立时 `auto_bypass` 不阻塞，成立才弹窗（`allow_auto_pass=false` 时只接受人工决策）。
  - **`examples/ws1000-fpa-production-v2` 样板工程**（3 页签、1008 px 栅格、`validate_ws_project` 零错误零告警）：5 个自包含零 Qt 脚本——`append_scan_point.py`（循环累加扫描点）、`cmax_knee.py`（1:1 对齐 `ProductionPointSelection.cpp::findProductionCmaxTurningPoint` 的二阶差分最小值选点 + 半阱/推荐帧频投影）、`gpol3_select.py`（1:1 对齐 `findProductionGpol3` 的平滑主下降段 10% 前缘回溯）、`save_tiff.py`（纯 `struct`+NumPy 未压缩单页小端 TIFF，均值默认 **float32 全精度（0.0 DN 损失，仅显式 opt-in 才用 uint16 量化存档）**、RMS 恒 float32，原子落盘且拒绝 `..` 逃逸）、`export_html_report.py`（单文件离线 HTML + 内嵌 SVG 折线 + JSONC 测试信息，零外链零脚本；相对 `output_dir` 解析到工程目录而非启动目录，换目录启动 Runner 也不会散落产物）。两个选点脚本均支持 `fail_on_invalid`（样板工程显式开启）：选点无效时流程以 **`FAILED`** 收尾，运行器状态栏与日志显示算法原始原因，绝不静默显示「完成」，也不让无效工作点进入下游采纳。**边界**：仿真采集不建模探测器对积分时间/GPOL 的响应，故仿真下 GPOL3 会如实返回「缺少明显的主下降段」并使流程 `FAILED`；本样板尚未在实机验收，实机选点/半阱/报告必须走人工门禁（室温条件门 → 扫描判定 → 报告复核），不得把仿真结果当作实机测量。
  - **`examples/ws1000-fpa-drift-flicker` 漂移/闪变长测样板 + Runner 长测界面**（4 页签、1008 px 栅格、`validate_ws_project` 零错误）：① 配方与预检——导入 JSONC 配方（实机 5 h / 离线 6 s 两份），显示离散工作点、`ceil(duration/slot)` 预算与只读预检（供电/温度/目录，绝不上电），并按 `polarity` 锁定标题栏像素反转；② 35→20→Bn 独立验证——`drift.calibrate(stage=high|low|bn)` 三按钮各自产出阶段行与序列，`drift.verify_bn` 独立复验，未通过阻断长测；③ 长测监控——`drift.begin_hold` + `flow.loop(sample_slot)`，暂停/继续/停止直通 `RunContext` 协作暂停（安全边界生效、取消优先、已提交行保留），备注经 `drift_note_requests` 在安全边界落 journal 并进入导出，最近批均值/RMS 图与漏槽/预算状态实时绑定；④ 全组比较与归档——全组比较表 + 观测组(27.5 °C)指标 XY/缺口（`gap=实测−限值`，>0 超出）+ Bn 残差缺口 + UTF-8-SIG CSV / 单文件离线 HTML（零脚本零外链、`run_*` 永不覆盖）。示例提供 2×2 候选组合（GPOL 3.0/3.3 V × Tint 3000/5000 μs）× 35/27.5/20 °C 共 12 工作点；70% 饱和防线作为 TE 确认的配方设计规则记录，服务只做硬饱和/有效像元统计。同时修复 Runner `closeEvent` 在取消未收尾时并发 `session.close()`/销毁运行中 QThread 导致的 0xC0000409：关窗改为延迟到 worker 退出并 join 后再关会话，离屏回归见 `tests/test_ws_runner_close_event.py`。**边界**：仿真采集/温控/供电只用于契约联调，不构成实机测量；`noise_1f/flicker_index` 仍为临时定义待指标黄金向量对齐；实机阈值/满阱/70% 防线与观测温度需 TE 确认。
- **工位配置简化、通用运行控制与双账单对齐增量（`clean_test_plt`）**：
  - **`StationConfigDialog` 免 JSON 化与只读自检**：`35548b9`–`11faa0f` 增加工位资源枚举、灵活电源映射与实时 FPA 预览；现进一步提供按型号切换的结构化电源表单（IT6332A 串口或 VISA / UDP6730 串口 / `DP100` 驱动+序列号+超时+DLL 浏览，默认折叠高级 JSON 并保持双向无损同步）、`auto_fill_resources`（仅补空缺项、不覆盖已有配置）与零硬件打开/零上电的 `validate_station_readiness` 只读自检。
  - **Runner 通用运行控制与原版双层顶栏契约**：`ws_runner_window.py` 对齐 `WsRunner.exe` 反编译与实机界面结构，将 `#titleBar`（仅保留图标、完整工程标题与 4 枚 30×30 窗口按钮）与独立仪器控制条 `#connectWidget`（工位切换/配置、探测器串口热枚举与一键释放、像素反转锁、双栏宽页一键展开/标准宽度切换、运行状态与停止按钮，以及 `Ctrl+L` 指令调试 / `Ctrl+P` 流程调试快捷键）解耦；长测动作泛化为 `RUN_CONTROL_ACTIONS`（`props.run_control`，兼容旧 `props.drift_action`），KPI 卡片绑定多点序列时自动提取最新标量读数，深浅双主题统一覆盖 `#kpiCard`、`#connectWidget`、`#stepGuideBanner` 与默认按钮。
  - **Designer 组态工作台增强**：`create_ws_module_registry()` 与 `create_runner_registry()` 同步全量模块目录（消除已发布样板工程的假阳性未注册模块报错）；画布新增 `1024×680` 标准视口与 `1536×680` 双栏宽视口参考框、主选控件实时 `(X, Y) W×H` 悬浮坐标胶囊、「编辑绑定流程 ↗」直达对应流程树、「宽屏画布」一键折叠侧栏及底部静态检查计数弹窗定位；`FlowEditor` 顶部新增「← 返回画布」与就地流程切换下拉框；`PropertyTreeView` 暴露 `run_control` 属性；`ResourcePage` 新增零上电只读「自动匹配本机资源」。
  - **Core 严格清单契约**：`core/project.py` 恢复严格 `schema_version` 校验、未知字段拒绝与磁盘清单拒绝内联脚本 `content`，同时显式保留已发布示例中的 `page.layout_mode`、`resource.config` 与 `dut_profile.notes`。
  - **双温盲元、近态双账单与空域残差分解**：`drift_metrics.py` 新增 `build_dual_temp_blind_mask`（单温 `M_old` vs 双温 `M_dual`）、`compute_nearstate_flicker_report`（默认 `indep_b` + `b_frames=100` 避开 `self_b` 慢速 RTS 漏检，并兼容 `split_b`/`external_b` 分离 Bill A 纯时域闪元与 Bill B FPN 漂移固残）、`decompose_spatial_fpn_residual`（按三维噪声空域方差分析从二维固定残差中拆出低频行漂 `v_row_dn`、列漂 `h_col_dn` 与高频空域残差 `vh_highfreq_dn`）、`evaluate_well_fill_scalar`（统一 70% 防线公式）及 `slow_drift_flicker_ratio` 消歧别名；`drift_report.py` 拆出纯 SVG/HTML 渲染与 `save_raw_batch_bundle`（由 `DriftPlan.save_raw_batches=True` 显式开启，默认关闭）；`drift_storage.py` 拆出 `DriftJournal` 与 `CalibrationIndex` 原子持久化；`drift_modules.py` 暴露 `save_raw_batches` 参数与 `drift.nearstate_check` 节点；`engine.py` 为纯计算 `script.python` 新增可选 `execution_mode="isolated"`（`-I -B -X utf8` 独立子进程、超时/取消强杀，不含硬件句柄，不是 OS 级沙箱）；`ws1000-fpa-production-v2` 第一页新增不上电的 `flow_ready_init_preview`（「一键就绪(初始化+预览)」）；`append_scan_point.py` 新增可选 `save_2d_tiff=True` 逐档 float32 均值/RMS TIFF 存档，供后续新版四联体检卡与外部 ISP 分析桥接。

## 3. 当前阶段限制（未实现范围）

1. **尚未接入 Python 脚本常驻隔离进程（P3 进阶待实施）**：
   - 当前 `script.python` 在主进程受控执行；独立隔离进程、超时强杀与崩溃隔离待接入。
2. **并发分支硬件访问约束**：
   - `flow.parallel` 为每条分支隔离 `prev_ok` / `$step_*` / 局部循环变量，但**不对底层硬件会话加独占序列化锁**；禁止在并发分支内同时操作同一串口/VISA/电源资源，必须遵守同一设备 owner 约束；`flow.exit_loop` 在并行子线程内为安全 no-op。
3. **尚未实现不可变发布包裁剪与写盘背压（P6 待实施）**：
   - 尚未实现写盘背压、不可变发布包导出及纯 Runner 物理裁剪。
4. **不计划建设的范围**：
   - 不修改底层 SDK C ABI；不建设通用串口/网口协议帧编辑器、`.h` 结构体解析器或 MES 系统。

## 4. 后续推进顺序

1. **P3**：`ir_test_runner` 串行执行引擎、异步身份与取消收尾、Python 脚本常驻隔离进程。
2. **P4**：循环、条件分支、子流程、受约束并行与背压/提交语义。
3. **P5**：对接现有 TCP 协议模拟器、com0com 与 SDK RAW 回放。
4. **P6**：不可变发布快照、`ir_test_runner` 纯运行模式与独立审查验收。
