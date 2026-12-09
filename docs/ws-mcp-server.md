# WS-1000 本地 MCP Server 使用与架构说明

`ir_test_runner.ws_mcp_server` 是面向 **Codex / Pi / 其他 MCP 客户端** 的轻量本地 `stdio` MCP Server，用于在不占用户桌面屏幕的前提下查询工程结构、校验绑定与布局、原子修改工程文件（控件 / 参数 / **脚本** / **流程**）、离线验通候选脚本，并后台离屏生成页面预览截图。

---

## 1. 架构与解耦边界

```text
Codex / Pi / MCP Client
        │  stdio (JSON-RPC)
        ▼
ir_test_runner.ws_mcp_server        ← 薄路由层（顶层零 Qt）
        │
        ├── ir_test_runner.project_tools    (inspect / validate / edit / preview / 脚本编排)
        ├── ir_test_runner.script_tester    (隔离子进程离线契约测试，零 Qt)
        ├── ir_test_designer.core.project   (ProjectSpec / save_project 增量原子写盘)
        └── ir_test_runner.direct_hardware  (ModuleRegistry 全部已注册模块)
```

### 为什么后续界面性能优化不影响 MCP？
- **契约与渲染解耦**：`list_ws_modules`、`inspect_ws_project`、`validate_ws_project`、`apply_ws_project_edits`、`test_ws_script` 只依赖纯 Python 数据模型（`project.json` 与 `ModuleRegistry`），与 Qt/silx/OpenGL/三缓冲实现完全无关。
- **读入口统一走工程写锁**：`inspect_ws_project`、`validate_ws_project`、`render_ws_preview` 与运行器快照（`load_snapshot`）都经同一把 `project_write_lock` 下的单次快照读，提交进行中（新脚本已落盘、新清单尚未替换）绝不可能被读成混合状态。
- **离屏渲染复用运行器公开入口**：`render_ws_preview` 仅在函数内部惰性导入 `WsRunnerWindow` 并在 `QT_QPA_PLATFORM=offscreen` 下截屏；后续替换 2D 渲染控件、升级 OpenGL 或调整缓冲策略时，MCP 代码无需修改，反而可直接用它做视觉回归校验。
- **不热改正在打开的 Designer 进程**：第一版只做文件级原子编辑 + 写前校验，避免与手工编辑的撤销栈/脏状态产生并发冲突。

---

## 2. 暴露的 7 个 MCP 工具

| 工具名 | 作用 | 主要参数 |
|---|---|---|
| `list_ws_modules` | 查询全部已注册仪器/分析/控制流模块及其参数、输出端口定义 | 无 |
| `inspect_ws_project` | 查询工程的页面、控件、流程、脚本、参数、当前 `revision`（SHA-256），并自动反查 DMM 绑定变量的真实测量档位（如 `diode`）与单位（如 `V`） | `project_dir` |
| `inspect_detector_profile` | 解析探测器 `.jsonc` 配置，返回 `integration_mode`（`default` / `fields`）、命令字与全部分组 `config_data.fields`（含跨段位域与当前值），便于研发按 `field_id` 增补控件 | `profile_path` |
| `validate_ws_project` | 执行核心静态校验、悬空 `flow_id` 检查、未声明数据源告警与控件重叠布局提示 | `project_dir` |
| `render_ws_preview` | 在**独立离屏子进程**（强制 `QT_QPA_PLATFORM=offscreen`）渲染指定页签至专用临时预览目录并返回 `png_path`，并发安全且绝不覆盖工程文件或弹窗 | `project_dir`, `page_index=0`, `dark=False`, `sample_vars_json=""`, `include_synthetic_frames=False` |
| `apply_ws_project_edits` | 委托共享 `project_tools.edit_ws_project`：跨进程锁内校验 `expected_revision`（冲突返回 `conflict=True` 不丢改）、拒绝未知字段、校验通过后**只原子写** `project.json` 与本批次实际改动的脚本（未改脚本字节与换行符完全不变，改动脚本按原始字节写入） | `project_dir`, `operations_json`, `expected_revision=""` |
| `test_ws_script` | **离线脚本契约验通**：在 `python -I -B -X utf8` 隔离子进程中按测试向量执行候选脚本（载荷走 stdin、独立临时 `cwd`、超时强杀），可验未落盘源码（返回 `source_sha256`）或已落盘工程脚本 | `test_vectors_json`, `project_dir=""`, `script_id=""`, `script_content=""`, `entry="run"`, `timeout_s=5.0` |

### `apply_ws_project_edits` 操作一览

| 操作 | 载荷 | 关键约束 |
|---|---|---|
| `update_parameter` | `{"op": "update_parameter", "name": "...", "default": 5}` | 参数必须已存在 |
| `add_widget` / `update_widget` / `remove_widget` | 见下方示例 | 未知字段直接报错（防 typo 静默生效）、悬空 `flow`/`param` 绑定由校验拒绝 |
| `upsert_script` | `{"op": "upsert_script", "script": {"id","name","path","entry"}, "content": "...", "allow_overwrite_untracked": false}` | `content` 需通过 `ast` 语法 + **零 Qt 导入** + 顶层 `def <entry>` 预检；`path` 必须是 `scripts/*.py`（拒绝 `..`、绝对路径、符号链接/目录联接逃逸——包括 `scripts/` 本身被链接到工程外、大小写不敏感重名）；磁盘上已存在但未被清单跟踪的无主文件默认拒绝覆盖；`content` 按**原始字节**落盘（不重写 CRLF/LF） |
| `delete_script` | `{"op": "delete_script", "script_id": "...", "delete_file": false}` | `flows` 与 `subflows` 仍引用该脚本时拒绝删除；`delete_file=true` 时先把文件重命名为可回滚备份，提交全部成功后才真正删除，任何一步失败都连清单一起回滚 |
| `add_flow` | `{"op": "add_flow", "flow": {"id","name","group","nodes": [...]}}` | 拒绝重复 `flow.id`（含与子流程 ID 冲突）；节点递归解析 `FlowNodeSpec`，未知字段报错 |
| `update_flow` | `{"op": "update_flow", "flow_id": "...", "patch": {"name"?, "nodes"?}}` | 只允许改 `name` / `nodes`，保持整批原子校验 |

同一批 `operations` 内的所有变更会先在**内存候选工程**中全部应用，再对最终候选图统一校验并一次提交，因此「新建脚本 + 新建流程 + 新建按钮」可以在**一次调用**内原子完成。

```json
[
  {"op": "update_parameter", "name": "manual_wait_s", "default": 5},
  {"op": "update_widget", "widget_id": "w_kpi_mean_dn", "patch": {"title": "均值 DN"}},
  {
    "op": "upsert_script",
    "script": {"id": "scr_cmax", "name": "Cmax 转折点", "path": "scripts/cmax_knee.py", "entry": "run"},
    "content": "def run(ctx, inputs, params):\n    return {\"cmax\": 1234.5}\n"
  },
  {
    "op": "add_flow",
    "flow": {
      "id": "flow_cmax",
      "name": "Cmax 计算",
      "nodes": [
        {"id": "n_cmax", "module_id": "script.python", "name": "Cmax 转折点", "params": {"script_id": "scr_cmax"}}
      ]
    }
  },
  {
    "op": "add_widget",
    "page_id": "page_fpa_summary",
    "widget": {
      "id": "w_btn_cmax",
      "kind": "button",
      "title": "计算 Cmax",
      "x": 24,
      "y": 520,
      "w": 160,
      "h": 40,
      "bind": {"flow": "flow_cmax"}
    }
  }
]
```

### `test_ws_script` 测试向量格式

```json
[
  {
    "name": "转折点正常",
    "inputs": {"scan_points": [{"integration_us": 1000, "mean_dn": 100}, {"integration_us": 2000, "mean_dn": 400}]},
    "params": {"min_points": 3},
    "expected": {"cmax": 3800.0},
    "rtol": 1e-6,
    "atol": 1e-3,
    "expect_error": false,
    "check_files": ["out.tif", {"path": "report.html", "min_bytes": 1024}]
  }
]
```

- `expected`：按字典/序列递归比对，数值支持 `rtol` / `atol` 容差；`expect_error: true` 表示「该向量必须抛异常」。
- `check_files`：核对脚本在**临时工作目录**内产出的文件是否存在且非空（可带 `min_bytes`）。临时目录在每次调用后销毁，因此 TIFF/HTML 导出脚本可以被验通而**绝不污染工程目录**。
- 两种目标二选一：`script_content`（未落盘候选源码，返回 `source_sha256` 供提交前核对）或 `project_dir` + `script_id`（已落盘脚本）。

> **安全边界（务必阅读）**：`test_ws_script` 是**受信候选代码的功能契约回归工具，不是 OS 级安全沙箱**。`-I` 仅隔离解释器导入环境（不继承 `PYTHONPATH` 与用户 site），被测试脚本仍以当前用户权限运行文件/网络操作；它绝不获得硬件句柄。产线只部署经过审核签收的固定工程修订号。

---

## 3. 在 Codex / Pi / MCP 客户端中注册

在客户端的 MCP 配置文件中添加如下 `stdio` 服务项（将 `<venv-python>` 与 `<repo-root>` 替换为本机实际路径，勿写入入库文件）：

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

> 依赖要求：`<venv-python>` 环境中需安装 `mcp >= 2.0`（使用 `mcp.server.mcpserver.MCPServer`）。若只需在命令行或 CI 中直接调用，也可不走 MCP，直接使用独立 CLI：
> ```powershell
> <venv-python> -m ir_test_runner.project_tools_cli inspect examples/ws1000-fpa-production
> <venv-python> -m ir_test_runner.project_tools_cli validate examples/ws1000-fpa-production
> <venv-python> -m ir_test_runner.project_tools_cli preview examples/ws1000-fpa-production --page 0 --out tmp/preview.png
> ```

---

## 4. 验证命令

在当前仓库根目录执行：

```powershell
$env:QT_QPA_PLATFORM="offscreen"
<venv-python> -m pytest -q tests/test_ws_mcp_server.py tests/test_project_tools.py tests/test_mcp_jit_scripts.py
```
