# WS-1000 Designer 详细实现规格（Python / PySide6）

本文是 [开发总纲](ws1000-development-spec.md) 的 Designer 分册，整合了原版手册覆盖项（`D-01`–`D-08`）、REA 对 WS-1000 1.3.1（`WsDesigner.exe`、`pages/designer.dll`、`pages/config.dll`、`core.dll`、`shared.dll`）的静态分析证据，以及面向 `src/ir_test_designer/` 的 Python / PySide6 实现级接口与验收标准。

- **边界与现状**：当前已完成范围见 [当前阶段说明](current-phase.md)；Runner 运行契约见 [Runner 开发规格](ws1000-runner-spec.md)。
- **分析口径**：以下原版类与接口均来自 PE 导入/导出表静态分析；像素阈值、颜色与默认快捷键等运行时参数标注为「本平台约定值」，需在桌面可见窗口实测确认。

---

## 1. 架构映射与模块划分

REA 导出表表明 WS-1000 Designer 采用 **Qt Creator `ManhattanStyle` 界面壳 + `QAbstractHost` 控件宿主机 + 独立 `Selection` 手柄覆盖层 + `QPropertyListView` 工厂属性表 + 5 类 `QUndoCommand`**。本平台将其映射为严格的 **无 Qt Core / PySide6 GUI 分层**：

| WS-1000 原版类（REA 证据） | 本平台 Python 模块 | 层级 | 核心职责 |
|---|---|---|---|
| `QSoftCore` / `QSolutionCore` / `QProjectCore` | `core/project.py` | Core（无 Qt） | 目录式工程模型 `ProjectSpec`、原子保存与往返加载 |
| `QHostFactory` / `QAbstractHost` / `QFormHost` | `core/widgets.py` | Core（无 Qt） | 12 类控件契约 `WidgetKindSpec`、`WidgetPropDef` 与注册表 |
| `QPageManager::CheckHostBinded` | `core/validation.py` | Core（无 Qt） | 重复 ID 检查、悬空引用、绑定删除前保护、静态诊断 |
| `ProcessNodeFactory` / `SharedParamSerializer` | `core/modules.py`、`core/conditions.py` | Core（无 Qt） | 流程模块目录、结构化条件 `ConditionGroup` 与 `ast` 白名单求值 |
| `QHostFactory::useForRunner` 渲染侧 | `gui/widget_factory.py` | GUI（共享） | Designer 预览与 Runner 共用的 PySide6 / `silx` 控件渲染工厂 |
| `Selection` / `WidgetSelection` | `gui/selection_overlay.py`、`gui/snap_engine.py` | GUI（Designer） | 独立 8 方向手柄覆盖层、主/辅选区、6px 对齐引导线与吸附 |
| `QAddHostUndoCommand` 等 5 类命令 | `gui/undo_commands.py` | GUI（Designer） | 统一 `QUndoCommand`（`CMD_ID` 1001–1005）与 `mergeWith` 合并 |
| `QPropertyListView` / `QPropertyFactory` | `gui/property_view.py` | GUI（Designer） | 分组树形属性表、按类型创建编辑器、多选 `<混合>` 批量编辑 |
| `TabBarEx` / `MiniSplitter` / `NaviBar` / `StyledBar` | `gui/main_window.py`、`gui/canvas.py` | GUI（Designer） | 四区工作台、多页签画布、`group_box` 容器嵌套 |
| `ProcessMgr` / `ProcessExec*` | `gui/flow_editor.py` | GUI（Designer） | 三段式流程编排（单元库 / 步骤树 / 内嵌属性与变量绑定） |
| 预览与运行入口 | `gui/preview_dialog.py` | GUI（Designer） | `Ctrl+R` 弹出式运行预览窗（无设计态边框，真实实例化 `silx`） |

---

## 2. D-01 解决方案、工程模型与持久化

### 2.1 原生工程与旧包兼容边界

| 编号 | 界面与操作 | Python 实现契约 | 验收标准 |
|---|---|---|---|
| **D-01.1 新建与打开** | 菜单 `文件 -> 新建 / 打开 / 保存 / 另存为 / 关闭`；标题栏显示工程名与 `*` 脏标记；失败提示含文件路径与原因（手册 p.4–5）。 | 原生工程采用目录式 `project.json` + 相对路径 `scripts/*.py`。旧工程适配层独立于 `core/legacy_ws.py`，保留 `.wssln` / `.wsproj` 原文、稳定 ID 映射与不透明 `.db` 字节，不污染原生模型。 | 打开 `LGC6122U-V1.0.0.10` 副本能识别 11 窗体与 4 窗体双工程并正确切换；缺失/损坏文件返回可定位错误。 |
| **D-01.2 原子保存与回存** | 脏文档关闭前提示保存/丢弃/取消；另存为生成独立副本。 | `save_project()` 校验脚本相对路径防 `..` 越界，先写 `.tmp` 再 `os.replace`。旧包回存仅改写受支持节点，保留未知属性顺序与 `.db` 原字节；遇到旧格式无法表达的新增项（如 Python 节点）先弹窗提示并引导另存为原生工程。 | 原生工程保存重开往返无损；旧包空操作保存逐字节一致，单改一个 `text` 后可由原版 Designer 重开。 |
| **D-01.3 容器与扩展字段** | 不支持的旧控件在画布保留可选中占位框，属性表展示原始类型与位置。 | `WidgetSpec` 保留 `parent_id: str = ""`（空串为页面根画布，非空为所属 `group_box` ID）与 `props: dict[str, Any]`（透传未知属性）。 | 修改邻近字段后未知属性与绑定引用全部保留。 |

---

## 3. D-04 工作区布局、DPI 与三层焦点隔离

### 3.1 四区工作台（对齐 WS-1000 `NaviBar` + `MiniSplitter` + `StyledBar`）

```text
┌─────────────────────────────────────────────────────────────────────────┐
│ MenuBar: 文件 | 编辑 | 视图 | 工程 | 调试 | 帮助                         │
│ StyledBar (36px): 新建 打开 保存 | 撤销 重做 | 校验 预览(Ctrl+R) | 对齐工具 │
├──────┬───────────────────┬───────────────────────────────┬──────────────┤
│ 模式 │ 左侧 Dock (240px) │ 中央多文档编辑区 (弹性)         │ 右侧属性表    │
│ 导航 │ Tab1: 工程导航    │ [界面设计] TabBarEx 多页签      │ (300px)      │
│ 48px │ Tab2: 控件框      │   ├ 主操作页 x | NUC x | +     │ QTreeWidget  │
│      │   (可拖入/双击)   │   └ QScrollArea(PageCanvas)   │ ├ 基础属性    │
│ 设计 │                   │ [流程编排] 单元库 | 树 | 属性  │ ├ 几何位置    │
│ 流程 │                   │ [Python]   源码编辑器          │ ├ 数据绑定    │
│ 脚本 │                   │ [工程配置] 资源/参数/DUT       │ └ 交互动作    │
│ 配置 │                   ├───────────────────────────────┤              │
│      │                   │ 底部 Dock (160px): 问题(N) | 日志             │
└──────┴───────────────────┴───────────────────────────────┴──────────────┘
```

### 3.2 DPI、字体与三层焦点规则

| 编号 | 规则与实现细节 | 验收标准 |
|---|---|---|
| **D-04.1 DPI 与字体** | 全局 QSS 统一用 `pt`（`font-size: 9pt;`），启动时若 `app.font().pointSize() <= 0` 则显式设置 `QFont("Microsoft YaHei UI", 9)`，彻底消除 `QFont::setPointSize(-1)` 警告；最小设计客户区 `1280×760`，100%/125%/150% 缩放下画布通过 `QScrollArea` 滚动保持逻辑坐标一致。 | 1440×900 与 1920×1080 可见窗口下无字体警告、无面板遮挡。 |
| **D-04.2 三层快捷键与焦点** | **Layer 1（文本输入）**：焦点在 `QLineEdit`/`QPlainTextEdit`/`QTextEdit`/`QAbstractSpinBox`/`QComboBox` 时，`Ctrl+C/V/X/A/Z/Y`、`Delete`/`Backspace`、方向键仅作用于文本输入。<br>**Layer 2（画布/流程树）**：非文本焦点时，`Ctrl+Z/Y` 撤销重做、`Ctrl+C/X/V` 剪贴板（粘贴偏移 `+16px` 并重新分配 ID）、`Ctrl+A` 全选、`Delete`/`Backspace` 删除、`↑↓←→` 1px 微调、`Shift+↑↓←→` 8px 步长、`Esc` 取消拖拽或清空选中。<br>**Layer 3（窗口全局）**：`Ctrl+S` 保存、`Ctrl+R` 弹出预览窗、`F5` 工程校验。 | 在属性输入框按 `Delete` 不删画布控件；焦点在画布时按 `Delete` 触发绑定检查并删除选中控件。 |
| **D-04.3 问题定位** | 底部 `问题` 表展示 `ValidationIssue(severity, location_kind, location_id, message, parent_id)`，双击自动切到对应页面/控件、流程/节点或脚本并选中目标。 | 构造悬空流程引用、未注册模块与非法脚本路径，双击均可精准跳转；修复重验后诊断清零。 |

---

## 4. D-02 画布操作手感（状态机、8 手柄与对齐吸附）

### 4.1 独立 8 手柄覆盖层（`gui/selection_overlay.py`）

不通过修改目标控件 QSS 边框来表现选中态，而是仿 WS-1000 `Selection` / `WidgetSelection` 在 `PageCanvas` 顶层维护独立覆盖层：

```python
class HandlePos(Enum):
    TOP_LEFT = 0; TOP = 1; TOP_RIGHT = 2
    RIGHT = 3; BOTTOM_RIGHT = 4; BOTTOM = 5
    BOTTOM_LEFT = 6; LEFT = 7

class ResizeHandleOverlay(QWidget):
    HANDLE_SIZE = 7  # 7x7 px 手柄方块，外扩 3px 不遮挡内部控件
    # is_primary=True : 实心蓝 #2563eb（作为对齐/等宽等高基准对象）
    # is_primary=False: 白底蓝边 #93c5fd（多选跟随对象）
```

### 4.2 鼠标交互状态机

```mermaid
stateDiagram-v2
    [*] --> IDLE
    IDLE --> PENDING_DRAG: 左键按控件体 (记录 press_pos, orig_rects)
    IDLE --> RESIZING: 左键按 8 手柄之一 (记录 handle_pos, orig_rect)
    IDLE --> RUBBER_BAND: 左键按画布空白区 (启动 QRubberBand)

    PENDING_DRAG --> IDLE: 释放且位移 < 4px (仅更新选中集合)
    PENDING_DRAG --> DRAGGING: 位移 >= startDragDistance(4px)

    DRAGGING --> DRAGGING: 移动 -> compute_snap() -> 绘制对齐引导线 -> 多选实时跟随
    DRAGGING --> IDLE: 释放 -> 提交 1 条 GeometryBatchCmd (+ 可选 HostParentChangedCmd)
    DRAGGING --> IDLE: 按 Esc -> 还原 orig_rects, 清空引导线, 不入撤销栈

    RESIZING --> RESIZING: 移动 -> 按 8 方向计算新矩形(最小 40x24) + 吸附
    RESIZING --> IDLE: 释放 -> 提交 1 条 GeometryBatchCmd
    RESIZING --> IDLE: 按 Esc -> 还原 orig_rect, 不入撤销栈

    RUBBER_BAND --> IDLE: 释放 -> 命中相交控件集合 (按 Ctrl 合并选区)
```

### 4.3 对齐引导线与吸附引擎（`gui/snap_engine.py`，纯算法可单测）

```python
@dataclass(frozen=True)
class GuideLine:
    orientation: Literal["vertical", "horizontal"]
    pos: int
    start: int
    end: int

@dataclass(frozen=True)
class SnapResult:
    dx: int
    dy: int
    guides: tuple[GuideLine, ...]

def compute_snap(
    moving_rect: QRect,
    peer_rects: list[QRect],
    *,
    grid_step: int = 8,
    threshold: int = 6,
    disable_snap: bool = False,  # 按住 Alt 键临时禁用吸附
) -> SnapResult: ...
```

- **吸附规则（本平台约定值）**：
  1. 按住 `Alt` 时 `disable_snap=True`，返回 `(0, 0, ())`，允许 1px 自由定位；
  2. 否则分别检测 X 轴（左/中/右）与 Y 轴（顶/中/底）与所有同级 `peer_rects` 的距离，取 `|delta| <= 6px` 的最小差值吸附，并生成红色虚线引导线（`#ef4444`，1px `DashLine`）；
  3. 某轴未命中边线时回落到 `grid_step = 8px` 网格吸附；画布背景在设计态绘制 16px 浅灰点阵（`#cbd5e1`）。

### 4.4 容器嵌套（`group_box`）与排版对齐

- **容器重挂**：拖入新控件或拖动释放时命中顶层 `kind == "group_box"` 容器（排除自身及子孙），转换局部坐标并通过 `HostParentChangedCmd` 记录父级变化；移动 `group_box` 时子控件整体跟随。
- **排版工具栏**：`左对齐`、`水平居中`、`右对齐`、`顶对齐`、`垂直居中`、`底对齐`、`等宽`、`等高`、`同大小`、`水平等距`、`垂直等距`、`置顶`、`置底`。所有对齐与等尺寸操作以 **主选（`primary`）控件** 为基准，打包为单条 `GeometryBatchCmd` 入撤销栈。

### 4.5 撤销栈 5 类命令契约（`gui/undo_commands.py`）

| 命令类 | `CMD_ID` | `mergeWith` 规则 | 触发场景 |
|---|---|---|---|
| `AddDeleteWidgetsCmd` | `1001` | 不合并 | 拖入/双击添加、单选/多选删除、粘贴 |
| `GeometryBatchCmd` | `1002` | 同 `widget_ids` 且 `source == "nudge"` 时合并 | 拖动、8 方向缩放、对齐分布、方向键微调 |
| `PropertyChangedCmd` | `1003` | 同 `widget_ids` 且同 `prop_key` 时合并 | 属性表连续编辑 SpinBox / 文本 / 绑定 |
| `HostParentChangedCmd` | `1004` | 不合并 | 控件拖入/拖出 `group_box` |
| `PageMutationCmd` | `1005` | 不合并 | 新建/删除/重命名/重排页面 |

---

## 5. D-03 & D-05 控件契约、渲染工厂与属性检查器

### 5.1 无 Qt 控件目录（`core/widgets.py`）

```python
@dataclass(frozen=True)
class WidgetPropDef:
    key: str          # "title", "min_val", "max_val", "items", "read_only"...
    label: str        # 中文显示名
    group: str        # "基础属性" | "外观" | "数据绑定" | "动作"
    type: str         # "str" | "int" | "float" | "bool" | "enum" | "color" | "flow_ref" | "cmd_ref" | "param_ref" | "source_ref"
    default: Any = None
    choices: tuple[str, ...] = ()

@dataclass(frozen=True)
class WidgetKindSpec:
    kind: str
    display_name: str
    category: str     # "容器与基础" | "输入与操作" | "状态与结果" | "科学图表"
    default_size: tuple[int, int]
    is_container: bool = False
    properties: tuple[WidgetPropDef, ...] = ()
```

| 类别 | 首版 12 类控件 | 设计态 / 运行态渲染策略（`gui/widget_factory.py`） |
|---|---|---|
| 容器与基础 | `group_box`、`label` | 原生 `QGroupBox` / `QLabel`；`group_box` 承载 `parent_id` 子控件 |
| 输入与操作 | `button`、`number_input`、`text_input`、`combo`、`checkbox` | 原生 Qt 输入控件；按钮可绑定 `flow_id` 或 `command`，输入控件可绑定 `param_id` |
| 状态与结果 | `status_led`、`kpi`、`log` | 轻量状态卡片与只读日志框，运行态接收 `source` 数据源订阅 |
| 科学图表（`D-03`） | `plot1d`、`plot2d` | **`design_mode=True`**：轻量占位框（显示尺寸与 `source`，零 `silx` 冷启动导入）；<br>**`design_mode=False`**：延迟导入并实例化 `silx.gui.plot.Plot1D` / `Plot2D`（自带伪彩 LUT、ROI、剖面切分与缩放平移） |

### 5.2 分组树形属性表（`gui/property_view.py`）

- 采用两列 `QTreeWidget`（`属性` / `值`），顶层为灰色分组行（`基础属性`、`几何位置`、`外观`、`数据绑定`、`动作`），子行按 `WidgetPropDef.type` 动态创建编辑器。
- **多选编辑**：取选中控件共有属性交集；值一致时直接展示，不一致时显示 `<混合>`；修改任一属性推入单条 `PropertyChangedCmd` 批量应用并支持一步 `Ctrl+Z` 撤销。
- **绑定与唯一性保护**：删除已绑定控件或含绑定控件的页面前调用 `find_widget_bindings` / `find_page_bindings` 弹窗确认；修改 ID 前调用 `is_id_unique` 拦截冲突。

---

## 6. D-06 & D-07 配置、流程编排与结构化条件

### 6.1 三段式流程编排（`gui/flow_editor.py`）

- **左栏（单元库）**：按 `ModuleSpec.category` 分组 + 搜索过滤，双击或拖拽插入；
- **中栏（步骤树）**：带类别图标、`参数摘要` 列、中文 `执行条件`（`前置流程单元成功则执行` / `总是执行` / `前置流程单元失败则执行`）与 `结果规则`（`操作本身` / `强制成功` / `结果取反`）；`flow.branch` 自动生成 `THEN (成立)` / `ELSE (否则)` 槽位；右键菜单支持上方/下方/内部插入、复制、用循环包裹、上移/下移、删除，全部接入 `QUndoStack`；
- **右栏（内嵌属性）**：参数支持 `常量 / 变量(${param})` 切换；顶部提供 `[分组下拉] [流程下拉]` 管理（对应 `ProcessMgr`）。

### 6.2 结构化条件表达式（`core/conditions.py`，无 Qt）

```python
@dataclass
class ConditionItem:
    left: str     # 如 "${mean_dn}" 或字面量
    op: str       # "==" | "!=" | "<" | "<=" | ">" | ">=" | "in" | "contains"
    right: Any

@dataclass
class ConditionGroup:
    logic: Literal["and", "or"] = "and"
    items: list[ConditionItem] = field(default_factory=list)
```

- `eval_condition_group(group, env) -> bool` 纯操作符分派，**严禁 `eval()`**；
- 兼容旧版单字符串条件：仅通过 `ast.parse(..., mode="eval")` 白名单节点（`Compare`/`BoolOp`/`UnaryOp`/`Name`/`Constant`）只读求值，校验期直接拦截非法语法。

---

## 7. D-08 预览、发布入口与实现依赖方案

### 7.1 预览与发布边界

- **弹出式纯界面预览（`Ctrl+R`）**：`PreviewDialog` 按多页 Tab 渲染 `ProjectSpec`（`design_mode=False`），加载真实 `silx` 图表且不带设计态边框；关闭预览后不影响画布选中状态与撤销栈。
- **模拟运行与发布（P3 / P6 衔接）**：Designer 内模拟运行调用 `ir_test_runner` 无 Qt 引擎；发布向导（P6）在通过 `validate_project()` 零阻断错误后，导出不可变发布快照（`project.json` + `scripts/` + 资源 + SHA-256 清单），物理裁剪 Designer 模块。

### 7.2 Python / PySide6 依赖对照表

| 能力域 | WS-1000 原版（C++） | 本平台依赖（Python） | 选型与合规说明 |
|---|---|---|---|
| 桌面框架与编辑 | Qt 5.15.2 (`Qt5Widgets/Gui/Core`) | `PySide6 >= 6.6` | LGPLv3 动态链接合规；原生提供 `QUndoStack`、`QRubberBand`、`QTreeWidget`、拖放 |
| 1D/2D 科学绘图 | OpenCV 4.5.4 + SDL2 + FFmpeg + Qt Charts | `silx >= 2.0` + `numpy >= 1.26` | MIT / BSD；延迟导入保冷启动，原生支持 2D 伪彩/ROI/剖面切分 |
| 持久化与发布包 | SQLite3 (`sqlitecipher`) + XML + `QuaZIP` | 标准库 `json`、`pathlib`、`zipfile`、`hashlib` | 零三方依赖；开发期明文易 diff，发布期校验和防篡改 |
| 表达式求值 | 自研 `ExpressionParser` | 标准库 `ast`（白名单） | 零依赖，无代码注入风险 |
| 设备与算法 | `shared.dll` + `ARUVCLib` + 播放 SDK | 冻结 `IR_station.dll` / `IR_analysis.dll`（P3–P5） | 保持 C ABI 不变，经单一设备 owner 调度 |

---

## 8. 分步实施与自动化验收清单

| 迭代 | 涉及文件 | 交付项 | 必测用例（`pytest -q`） |
|---|---|---|---|
| **Step 1：共享控件契约与渲染工厂** | `core/widgets.py`、`gui/widget_factory.py`、`core/project.py` | 12 类 `WidgetKindSpec`（含 `group_box`）、`WidgetSpec.parent_id`、抽离共享渲染函数 | `core` 零 Qt 导入；新增注册控件自动出现在控件框；Designer 预览复用同一工厂 |
| **Step 2：8 手柄覆盖层、吸附引导线与容器嵌套** | `gui/selection_overlay.py`、`gui/snap_engine.py`、`gui/undo_commands.py`、`gui/canvas.py` | 8 方向缩放、主选实心蓝基准、6px 对齐引导线、`Alt` 禁用、`Esc` 取消、`group_box` 重挂与撤销 | `compute_snap` 纯算法单测；8 手柄缩放、Esc 取消不入栈、多选主选对齐与一步撤销 |
| **Step 3：契约驱动属性树与结构化条件** | `gui/property_view.py`、`core/conditions.py`、`gui/flow_editor.py` | 分组树形属性表、多选 `<混合>` 批量编辑、结构化条件编辑器 + `ast` 白名单求值 | 非法表达式拦截单测；多选改共有属性合并撤销单测 |
| **Step 4：衔接 `ir_test_runner`（P3）** | `src/ir_test_runner/snapshot.py`、`context.py`、`engine.py` | 不可变快照、无 Qt 状态机、6 类模拟节点与 `--headless` CLI | 无 Qt 跑通组合流程轨迹、迟到回调过滤与取消终态 |
