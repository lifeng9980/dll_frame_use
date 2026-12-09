# JIT MCP 脚本交付与 FPA 产测 2.0 实施计划（经 `6.2astra` 相互评审修订终稿）

> **For agentic workers:** 本计划已通过 `6.2astra`（`ffe9bad`）基于 `clean_test_plt@c829e39` 的 `/interrogate` 对抗性评审并吸收全部 5 项 P1 + 1 项一致性修订。坚持「概念零膨胀」：不造平行的 `plugins/` 目录，不提前抽象 `ProtocolTransport`，复用现有 `scripts/*.py` + `project_revision` + `project_write_lock` + `ws_mcp_server`。

**Goal:** 补齐 MCP 原子「脚本 + 流程 + 按钮」提交与离线测试向量验通、严格条件触发的 `flow.manual_gate`（`only_when`），并以自包含工程 `examples/ws1000-fpa-production-v2` 端到端落地 `optmeas-usb` 最新 4 项产测需求（二阶差分 `Cmax`、`GPOL3` 自动选点、无损 TIFF 导出与离线 HTML 报告）。

**Architecture:**
- **Operator（产线测试员）**：只见已审核固定工程版本的 Runner 按钮、红绿判定与离线报告。
- **R&D / TE（研发与测试工程师）**：通过 AI 调 MCP 完成「写 Spec 测试向量 → 离线验通候选脚本源码 → 跨进程锁内原子提交脚本+流程+按钮 → 离屏截图验收」。
- **Maintainer（软件工程师）**：独占维护核心引擎、硬件驱动、供电联锁与断电排空栅栏（脚本绝不获授硬件直连权限）。

**Tech Stack:** Python 3.12 (stdlib + NumPy)、PySide6（仅 GUI/离屏预览）、`ir_test_designer.core`（零 Qt）、`ir_test_runner`（零 Qt 引擎 + `ws_mcp_server`）。

---

## 1. 文件规划与并行所有权（3 路零冲突）

| Track | 职责 | 新增文件 | 修改文件 |
|---|---|---|---|
| **Track 1（MCP 原子脚本/流程提交与离线验通）** | `core/project.py` 增量原子写脚本（仅写变更脚本 + 回滚失败保留备份 + Windows 大小写与逃逸去重）；`edit_ws_project` 补齐 `upsert_script` / `delete_script` / `add_flow` / `update_flow`；新增 stdin 隔离离线测试 `test_ws_script`（支持未落盘候选源码）；同步 MCP Server 与文档 | `tests/test_mcp_jit_scripts.py` | `src/ir_test_designer/core/project.py`, `src/ir_test_runner/project_tools.py`, `src/ir_test_runner/ws_mcp_server.py`, `tests/test_ws_mcp_server.py`, `docs/ws-mcp-server.md` |
| **Track 2（严格条件人工判定门 `only_when`）** | `flow.manual_gate` 新增 `ParamDef(..., description=...)` 参数 `only_when` 与 `OutputPortDef("triggered")`；`engine.py` 实现“本轮有效测量 + 缺值必报错 + `child_fail` 必失败”的严格求值；`validation.py` 补齐 `only_when` 静态校验 | — | `src/ir_test_designer/core/modules.py`, `src/ir_test_designer/core/validation.py`, `src/ir_test_runner/engine.py`, `tests/test_manual_gate.py` |
| **Track 3（FPA 产测 2.0 样板工程）** | 新建 `examples/ws1000-fpa-production-v2`（含扫描点累加脚本 + 4 个 `optmeas-usb` 产测脚本 + 3 页签 `project.json`）及跨按钮交接/离线向量/离屏预览端到端测试 | `examples/ws1000-fpa-production-v2/project.json`, `examples/ws1000-fpa-production-v2/scripts/append_scan_point.py`, `examples/ws1000-fpa-production-v2/scripts/cmax_knee.py`, `examples/ws1000-fpa-production-v2/scripts/gpol3_select.py`, `examples/ws1000-fpa-production-v2/scripts/save_tiff.py`, `examples/ws1000-fpa-production-v2/scripts/export_html_report.py`, `tests/test_fpa_production_v2.py` | `docs/current-phase.md` |

---

## 2. 逐任务详细契约（已吸收全部 `6.2astra` 评审修订）

### Task 1：MCP 原子「脚本 + 流程 + 按钮」交付与离线验通（Track 1）

1. **增量原子保存与路径安全（`core/project.py`）**：
   - 扩展 `save_project(project, project_dir, *, write_scripts=True, only_script_ids=None, delete_script_paths=None)`：
     - 当指定 `only_script_ids` 时，**只暂存并替换本次变更的脚本文件与 `project.json`**，未改动脚本字节与换行符完全不动；
     - 对**整个候选工程**的全部脚本路径先 `resolve()` 确认严格位于 `<project_dir>/scripts/` 内（拒绝 `..`、绝对路径、符号链接/目录联接逃逸、非 `.py` 后缀），并按 Windows 规则（`os.path.normcase`）去重，拒绝 `scripts/A.py` 与 `scripts/a.py` 碰撞；
     - 回滚保护：若任一 `os.replace` 失败，尝试恢复备份；**若某备份恢复再次失败，严禁删除该备份文件**并在异常信息中保留备份路径，避免丢数据。
     - 并发读一致性说明：平台读入口（`load_project_snapshot` / `inspect_ws_project` / `validate_ws_project`）统一走 `project_write_lock` 下的单次快照读，确保不读到半提交混合状态。
2. **`edit_ws_project` 补齐 4 个完整操作（`project_tools.py`）**：
   - `upsert_script`：`{"op": "upsert_script", "script": {id, name, path, entry}, "content": "...", "allow_overwrite_untracked": false}`
     - 对 `content` 执行 `ast.parse` 语法检查 + 零 Qt AST 检查（拒绝 `PySide6`/`PyQt*`/`silx`/`ir_test_designer.gui`）+ 顶层 `def <entry>(...)` 存在性检查；
     - 若目标路径磁盘上已存在未被当前清单追踪的**无主文件**（例如前次 `delete_file=false` 遗留），默认拒绝静默覆盖，除非显式传 `allow_overwrite_untracked=true`；
   - `delete_script`：`{"op": "delete_script", "script_id": "...", "delete_file": false}`（检查 `flows` 与 `subflows` 均无引用后才移除）；
   - `add_flow`：`{"op": "add_flow", "flow": {...}}`（拒绝重复 `flow.id`，递归解析嵌套 `FlowNodeSpec`，由最终候选图统一校验模块/脚本/绑定）；
   - `update_flow`：`{"op": "update_flow", "flow_id": "...", "patch": {...}}`（允许更新 `name` / `nodes`，保持原子校验）。
   - 整批操作完成后对**最终候选图**（含内存中的候选新脚本与子流程引用）执行 `_validate_project_model`，通过后在同一 `project_write_lock` 内执行 `expected_revision` CAS + 增量原子提交，并返回最终磁盘原始字节的 `revision`。
3. **离线脚本契约验通 `test_ws_script`（`project_tools.py` + `ws_mcp_server.py`）**：
   - 支持两种目标二选一（解决“先验通、后提交”顺序矛盾）：
     - **未落盘候选源码模式**：传 `script_content` + `entry`（返回 `source_sha256`，供提交前核对）；
     - **已落盘工程脚本模式**：传 `project_dir` + `script_id`。
   - 子进程契约：启动 `<venv-python> -I -B -X utf8 -c ...`（已实测本机 venv `-I` 可正常导入 `numpy 2.4.6`），请求载荷经 **UTF-8 stdin** 传入（防 Windows `WinError 206`），设 `QT_QPA_PLATFORM=offscreen`、独立临时工作目录 `cwd=tmp_dir`（绝不污染工程目录）、输入字节上限（如 4 MiB）与单次超时强杀（默认 `timeout_s=5.0`）。
   - 支持夹具与产物回读：测试向量可引用临时目录内 `.npy` 大图夹具；脚本若输出文件（TIFF/HTML），父进程在清理临时目录前可按向量声明核对文件存在性与非空/像素摘要。
   - **安全边界文档化**：明确声明 `test_ws_script` 是**受信候选代码的功能契约回归工具**，非 OS 级安全沙箱，不授予硬件权限；产线只部署审核签收后的固定工程修订号。

**TDD 验证：**
- [ ] `tests/test_mcp_jit_scripts.py`：
  - 一次 `apply_ws_project_edits` 原子完成 `upsert_script` + `add_flow` + `add_widget`（含 `expected_revision` 与未改脚本字节零变化断言）；
  - 故障注入：替换失败回滚恢复完整、恢复再次失败时保留备份不删；
  - 路径安全：`../evil.py`、`A.py`/`a.py` 大小写碰撞、无主文件未授权覆盖均被拒绝且磁盘零变化；
  - `test_ws_script`：候选源码模式（未落盘即验通并返回 `source_sha256`）、已落盘模式、断言失败 diff、超时强杀、导入 `PySide6` 拦截、stdin 大载荷无 `WinError 206`。
- [ ] `tests/test_ws_mcp_server.py`：更新 MCP 工具列表断言至 7 个工具（新增 `test_ws_script`）。

---

### Task 2：严格条件触发的 `flow.manual_gate`（Track 2）

1. **模块契约（`core/modules.py`）**：
   - `flow.manual_gate` 新增 `ParamDef("only_when", "str", "", description="仅条件满足时弹出人工判定（留空表示每次弹窗）")`（注意字段名为 `description`，非 `label`）；
   - 新增输出端口 `OutputPortDef("triggered", "bool", "本次是否触发了人工弹窗等待")`。
2. **静态校验（`core/validation.py`）**：
   - 对 `flow.manual_gate` 的非空 `only_when` 执行 AST 语法与白名单运算符校验；若为结构化 `ConditionGroup` 则拒绝空条件组（防止空组恒为 `True` 或静默异常）。
3. **严格运行时语义（`engine.py` `_exec_manual_gate`）**：
   - 每次 `attempt` 严格按顺序执行：
     1. 记录 `attempt_before = ctx.snapshot_vars()`（含对象/值快照或写集追踪），执行 `node.children`；
     2. 优先检查 `ctx.is_stopped()` → 返回 `CANCELLED`（`triggered=False`）；
     3. 检查 `child_fail` → 直接返回 `raw_ok=False`（绝不因 `only_when` 跳过已失败的子节点！）；
     4. 若 `only_when` 非空：提取条件引用的全部变量名，**严格检查每个变量均存在于当前 `ctx.vars` 且为本轮子节点新产出/更新（`retry` 后若未重新产出则报错，绝不沿用上一轮旧 KPI！）**，再执行严格求值（绝不让 `missing == 0` 落入 `False` 静默放行！）；
     5. 求值为 `False` → 不等待，返回 `raw_ok=True, outputs={"decision": "auto_bypass", "attempts": attempt, "passed": True, "triggered": False}`；
     6. 求值为 `True`（或 `only_when` 为空）→ 调用 `wait_for_decision(...)`，返回 `triggered=True`（若 `retry` 则进入下一轮并清空/重测）。

**TDD 验证（`tests/test_manual_gate.py`）：**
- [ ] `rms_over_count=0` + `only_when="rms_over_count > 0"` → 不阻塞，`decision=="auto_bypass"`, `passed=True`, `triggered=False`。
- [ ] `rms_over_count=5` → 阻塞等待 → 点 `retry` → 第二轮 `rms_over_count=0` → 自动放行，`attempts==2`。
- [ ] `retry` 后第二轮未产出 `rms_over_count` → 节点 `FAILED`（禁止沿用第一轮旧值）。
- [ ] `only_when="missing_var == 0"`（缺值）→ 节点 `FAILED`，绝不静默 `auto_bypass`。
- [ ] `child_fail=True` + `only_when="rms_over_count > 0"` → 节点 `FAILED`，绝不放行。
- [ ] 空结构化条件组与非法语法 → 静态校验与运行时均拒绝。

---

### Task 3：`examples/ws1000-fpa-production-v2` 产测 2.0 样板工程（Track 3）

1. **5 个自包含零 Qt 脚本（`examples/ws1000-fpa-production-v2/scripts/`）**：
   - **`append_scan_point.py`**（解决 `flow.loop` 覆盖输出不累加列表的问题，零内核改动）：
     - 在循环内读取 `inputs.get("scan_points")`（`reset=True` 时清空），追加 `{integration_us, gpol_v, frame_rate_hz, mean_dn, rms_mean_dn}`，返回 `{"scan_points": updated, "scan_count": len(updated)}`。
   - **`cmax_knee.py`**（1:1 对齐 `optmeas-usb` `ProductionPointSelection.cpp::findProductionCmaxTurningPoint`）：
     - 严格递增等间隔 `integration_us`、GPOL 一致（`<= 1e-6`）、值域与 `>= 3` 点校验；二阶差分最小值法找 `Cmax` 转折点，同步算出 `half_well_dn`、`tint_half_well_us`、`recommended_hz`。
   - **`gpol3_select.py`**（1:1 对齐 `ProductionPointSelection.cpp::findProductionGpol3`）：
     - 电压严格递增、均匀步长、`>= 12` 点、5 点滑动平均、最陡下降段与两端平台/跨度（`>= 1000 DN`）校验、10% 斜率前缘回溯。
   - **`save_tiff.py`**（对齐 `72ee273`，纯 Python+NumPy 标准未压缩单页 TIFF，零新增依赖）：
     - `mean_image`（uint16/float32）与 `rms_image`（float32）原子 `os.replace` 落盘；相对 `output_dir` 严格约束在输出根目录内（拒绝 `..` 路径逃逸）。
   - **`export_html_report.py`**（对齐 `b32dcf6` + `e92b87d`）：
     - 原子输出 `<prefix>_test_information.jsonc` + 单文件离线 `<prefix>_report.html`（纯内嵌 SVG 扫描曲线 + 选点标注 + KPI 汇总表，无外链 CDN，同样约束输出路径不逃逸）。
2. **3 页签声明式 `examples/ws1000-fpa-production-v2/project.json`**：
   - Tab 1 `自动扫描与选点`：积分时间/GPOL 扫描参数、一键扫描 Cmax / GPOL3 按钮（循环内用 `append_scan_point.py` 攒点 → 调选点脚本 → 发布结果到会话变量供跨按钮导出）、4 KPI + 2 条 `LiveCurveCanvas`。
   - Tab 2 `室温条件门与图像`：室温测试按钮（`flow.manual_gate` 显式设 `only_when="rms_over_count > 0"`, `allow_auto_pass=false`, `result="self"`）+ 人工判定 5 键 + 均值/RMS 双 `plot2d` + 4 KPI。
   - Tab 3 `TIFF 与 HTML 报告`：导出 TIFF / 生成离线 HTML 报告按钮（验证跨按钮复用会话变量 `mean_image`/`rms_image`/`scan_points`/`cmax_result`/`gpol3_result`）+ 汇总表 + 日志。
   - 坐标严格 `16..1024 × 12..680` 无重叠，`validate_ws_project` 严格 `ok=True, errors=[], warnings=[]`。

**TDD 验证（`tests/test_fpa_production_v2.py`）：**
- [ ] 用 `test_ws_script` 验证全部 5 个脚本的精确向量（含 `Cmax`/`GPOL3` 边界拒判、TIFF 像素级回读一致、HTML 无外链且含关键数据）。
- [ ] 跑通工程全流程：积分时间扫描循环攒出多点 → `cmax_knee.py` 产出有效转折点 → 跨按钮交接导出 TIFF 与 HTML；条件门 `rms_over_count==0` 自动放行 vs `>0` 阻塞等待重采。
- [ ] `validate_ws_project` 零错误零告警 + 离屏渲染全部 3 个 Tab PNG 非空白校验。

---

## 3. 总体验收标准
1. 既有 29 组回归 + 新增 2 组测试全绿（预期 **620+ passed, 0 failed**）。
2. `docs/ws-mcp-server.md`（同步至 7 个 MCP 工具及 `test_ws_script` 边界说明）与 `docs/current-phase.md` 同步更新，零本机路径/串口硬编码。
3. `6.2astra` 独立对抗审查 **`Verdict: PASS`**。
4. 在当前 TC002A 实机台架验证 `ws1000-fpa-production-v2`（室温条件门 + TIFF/HTML 报告 + 积分时间扫描选 Cmax）。
