# WS-1000 本地 MCP Server 使用与架构说明

`ir_test_runner.ws_mcp_server` 是面向 **Codex / Pi / 其他 MCP 客户端** 的轻量本地 `stdio` MCP Server，用于在不占用户桌面屏幕的前提下查询工程结构、校验绑定与布局、原子修改工程文件并后台离屏生成页面预览截图。

---

## 1. 架构与解耦边界

```text
Codex / Pi / MCP Client
        │  stdio (JSON-RPC)
        ▼
ir_test_runner.ws_mcp_server   ← 薄路由层（顶层零 Qt）
        │
        ├── ir_test_runner.project_tools   (inspect / validate / render_project_preview)
        ├── ir_test_designer.core.project  (ProjectSpec / save_project 原子写盘)
        └── ir_test_runner.direct_hardware (ModuleRegistry 全部已注册模块)
```

### 为什么后续界面性能优化不影响 MCP？
- **契约与渲染解耦**：`list_ws_modules`、`inspect_ws_project`、`validate_ws_project`、`apply_ws_project_edits` 只依赖纯 Python 数据模型（`project.json` 与 `ModuleRegistry`），与 Qt/silx/OpenGL/三缓冲实现完全无关。
- **离屏渲染复用运行器公开入口**：`render_ws_preview` 仅在函数内部惰性导入 `WsRunnerWindow` 并在 `QT_QPA_PLATFORM=offscreen` 下截屏；后续替换 2D 渲染控件、升级 OpenGL 或调整缓冲策略时，MCP 代码无需修改，反而可直接用它做视觉回归校验。
- **不热改正在打开的 Designer 进程**：第一版只做文件级原子编辑 + 写前校验，避免与手工编辑的撤销栈/脏状态产生并发冲突。

---

## 2. 暴露的 6 个 MCP 工具

| 工具名 | 作用 | 主要参数 |
|---|---|---|
| `list_ws_modules` | 查询全部已注册仪器/分析/控制流模块及其参数、输出端口定义 | 无 |
| `inspect_ws_project` | 查询工程的页面、控件、流程、参数、当前 `revision`（SHA-256），并自动反查 DMM 绑定变量的真实测量档位（如 `diode`）与单位（如 `V`） | `project_dir` |
| `inspect_detector_profile` | 解析探测器 `.jsonc` 配置，返回 `integration_mode`（`default` / `fields`）、命令字与全部分组 `config_data.fields`（含跨段位域与当前值），便于研发按 `field_id` 增补控件 | `profile_path` |
| `validate_ws_project` | 执行核心静态校验、悬空 `flow_id` 检查、未声明数据源告警与控件重叠布局提示 | `project_dir` |
| `render_ws_preview` | 在**独立离屏子进程**（强制 `QT_QPA_PLATFORM=offscreen`）渲染指定页签至专用临时预览目录并返回 `png_path`，并发安全且绝不覆盖工程文件或弹窗 | `project_dir`, `page_index=0`, `dark=False`, `sample_vars_json=""`, `include_synthetic_frames=False` |
| `apply_ws_project_edits` | 委托共享 `project_tools.edit_ws_project`：跨进程锁内校验 `expected_revision`（冲突返回 `conflict=True` 不丢改）、拒绝未知字段、校验通过后仅原子写 `project.json`（不重写未改脚本） | `project_dir`, `operations_json`, `expected_revision=""` |

### `apply_ws_project_edits` 操作格式示例
```json
[
  {"op": "update_parameter", "name": "manual_wait_s", "default": 5},
  {"op": "update_widget", "widget_id": "w_kpi_mean_dn", "patch": {"title": "均值 DN"}},
  {
    "op": "add_widget",
    "page_id": "page_fpa_summary",
    "widget": {
      "id": "w_lbl_note",
      "kind": "label",
      "title": "备注",
      "x": 24,
      "y": 520,
      "w": 240,
      "h": 32
    }
  }
]
```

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
<venv-python> -m pytest -q tests/test_ws_mcp_server.py tests/test_project_tools.py
```
