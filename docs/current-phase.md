# 当前阶段目标与限制（P0–P3 模拟闭环）

## 1. 当前阶段主题

本分支（`feat/ir-test-platform`）从空分支起步，按 **P0 → P1 → P2 → P3 → P4 → P5 → P6** 顺序构建原生 PySide6 测试工程平台，包含两个独立包：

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
