# AGENTS.md

本分支（`clean_test_plt`）在 `feat/ir-test-platform` 基础上演进 `ir_test_designer` 与 `ir_test_runner` 测试工程平台。开发与验证均在当前仓库根目录执行，使用 `<venv-python>` 解释器；本机路径或私有工具链覆盖应写入已被 `.gitignore` 忽略的 `AGENTS.local.md`，禁止将本机绝对路径、个人虚拟环境路径或串口号写入入库文件。

当前阶段目标、已完成范围与明确限制见 [当前阶段说明](docs/current-phase.md)。

## 目录职责

| 路径 | 职责 |
|---|---|
| `src/ir_test_designer/core/` | 纯 Python 工程模型、模块目录、原子保存与静态校验 |
| `src/ir_test_designer/gui/` | PySide6 Designer 界面（画布、流程编排、脚本/配置编辑、属性检查器） |
| `src/ir_test_runner/` | 无 Qt 运行器（不可变快照、模拟串行状态机与 `--smoke` / `--headless` CLI） |
| `tests/` | core、runner 单元测试与 offscreen GUI 回归测试 |
| `docs/` | 当前阶段目标、契约与限制说明；漂移/闪变长测见 `docs/fpa-drift-flicker-guide.md` |

## 架构与阶段限制

[单点在环样板](examples/ws1000-fpa-inloop) 通过工程内的 `run_headless.py` 执行。仅在双路已供电时初始化和采集，退出保电。黑体温度为仿真标签。全阵列 ORG 三维噪声和独立背景闪元结果仅供环境诊断，禁止用作双温标定或 GB/GJB 放行证据。

Designer 按钮的「列入测试流程」属性用于发布导航入口。Ctrl+R 预览与 Runner 共用流程树和控件样式。预览只定位原按钮，Runner 另显示最近一次执行记录。所有执行与人工判定继续走工程原有按钮。流程完成与产品合格须分开解释。

二类工作点复核见 [独立工程说明](examples/ws1000-fpa-class-ii/README.md)。该工程只回放单轮汇总，合成数据和复测命中均不得作为实机放行证据。

Designer 和 Runner 共用工位配置向导与配置发现顺序。Designer 只保存本机文件，运行中的会话禁止自动重载。文件切换和会话覆盖均须检查供电重映射。

黑体和万用表均可标为未接入。显式禁用后实机流程不得访问设备或回退到自动发现。通用 SCPI 万用表仅支持已指定的 VISA 资源。

工位配置引导复用同一份设备清单与用途映射校验。按当前阶段说明中的台架接口矩阵展示连接方式，SR800N 以太网走 VIP UDP，USB 转串口按串口处理。未上电时保留已配置端口和采集源，禁止以固定候选索引冒充枚举结果。只读自检不证明设备在线或实际接线正确。

[环境实验台](examples/ws1000-fpa-bench/project.json) 复用 Designer 原生控件和 Runner 节点。首页自动监测双路电流仅允许只读回读。已供电实机的初始化、预览和环境 GPOL 扫描验证范围见当前阶段说明。供电操作遵循工位规程。

1. **Core 零界面依赖**：`src/ir_test_designer/core/` 与 `src/ir_test_runner/` 禁止导入 `PySide6`、`silx` 或 `ir_test_designer.gui`。
2. **严格区分已实现与未实现能力**：
   - 当前已完成 P0–P2 Designer 与 P3 无 Qt 模拟/实机串行执行（`ir_test_runner --headless` 与无边框单顶栏加独立连接条的响应式 `WsRunnerWindow`），支持免 JSON 结构化仪器配置与只读自检、支持手工编辑且真实透传帧频与读出模式的工作点交接清单（`workpoint_handoff.py`）、带 `ack_ok` 校验的功耗临时积分退出恢复守卫与零帧闪元跳过守卫、Designer 视口参考线与一键流程树跳转，以及纯计算 `script.python` 可选 `execution_mode="isolated"` 子进程超时隔离（非 OS 级安全沙箱，且不承载硬件会话句柄）。
   - 已新增漂移/闪变长测入口 `examples/ws1000-fpa-drift-flicker`（4 页签：配方与预检 / 35→20→Bn 独立验证 / 27.5 °C 长测监控 / 全组比较与归档）及 Runner 长测三态控制；操作与边界见 [漂移闪变操作指南](docs/fpa-drift-flicker-guide.md)。该样板已完成**离线/仿真契约回归**（配方导入、阶段标定、分时槽长测、暂停/继续/停止、备注、CSV/离线 HTML），**尚未完成实机验收**：实机阈值、满阱/70% 饱和防线、观测温度与 `noise_1f/flicker_index` 判据须由 TE 确认并走人工门禁。
   - 不得将模拟节点或预览模式表述为已具备脚本隔离进程、冻结 SDK 硬件控制、供电联锁或实机测量验收能力；长测暂停只在节点/槽安全边界生效，`flow.parallel` 分支不得做长时间设备采集。
   - 产测供电按工位用途绑定。产测调参页的步进和模式选择仅编辑候选值，执行应用流程才下发。实时预览抽样与 `ir_test_runner.fpa_replay` 离线诊断不得用于实机放行。预热十组百帧样板使用虚拟时钟，万帧入口仅回放已有 NPY 文件。
3. **边界约束**：
   - 不修改冻结 SDK C ABI；后续接入设备与采集时必须遵守同一设备 owner 与保电规程。
   - 不建设通用协议编辑器、`.h` 结构体解析器或 MES 系统。
4. **文档同步**：阶段推进或能力边界变更时，同步更新 `docs/current-phase.md` 与本文件。

## 验证命令

在当前仓库根目录执行：

```powershell
<venv-python> -m pytest -q
<venv-python> -m ir_test_designer --smoke
<venv-python> -m ir_test_runner --smoke
```

GUI 无头测试需设置 `QT_QPA_PLATFORM=offscreen`；仅在本地桌面可见窗口实测交互后，才可报告可见窗口验收结果。
