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
