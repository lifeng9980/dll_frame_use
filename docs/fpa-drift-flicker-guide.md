# WS-1000 FPA 漂移 / 闪变离线长测操作指南

## 无黑体时的试运行

显式选择仿真工位，按下文预检与标定步骤操作。使用 `recipe/warmup_10x100.sim.recipe.jsonc` 时，只有观测前执行一次 3600 秒虚拟预热，35℃ 和 20℃ 标定仍检查温稳。进入观测后每 120 秒一个时槽，单工作点每槽 100 帧，10 组共 1200 秒，最后一组从第 1080 秒开始。默认不保存 RAW。万帧复核单独执行。

### 用现有帧文件做离线诊断

准备同极性、同量程、同工作点的数值型 NPY 文件，形状为帧数 × 高 × 宽。参考图与掩膜均为高 × 宽。参考图取独立批次的逐像元均值，不能填校正截距。掩膜非零为盲元，未提供时按全有效处理。NPY 本身无法确认帧号连续或参考图来源，运行前要核对采集记录。

```powershell
<venv-python> -m ir_test_runner.fpa_replay frames200.npy near.json --threshold-dn 70 --min-hits 5 --blind-mask blind.npy
<venv-python> -m ir_test_runner.fpa_replay burst10000.npy long.json --reference reference.npy --threshold-dn 70 --min-hits 5 --blind-mask blind.npy
```

第一条要求恰好 200 帧，前 100 帧求 B，后 100 帧评价。第二条内存映射读取已有序列，分块两遍计算，全部帧参与评价。已有输出文件不会覆盖。70 DN 和 5 帧仅为示例。诊断不产生放行判定。

| 字段 | 定义 |
|---|---|
| fixed_pixels | 评价均值与 B 的绝对差大于阈值的有效像元数 |
| temporal_pixels | 逐帧相对本像元评价均值的绝对偏差大于阈值，次数至少为 min-hits 的有效像元数 |
| reference_exceed_pixels | 同一批评价帧改用 B 作参考的超限像元数 |
| intersection_pixels | 同时满足固定偏移和时域条件的像元数 |
| transition_count | 所有有效像元在相邻帧间进入或离开时域超限状态的总次数，含块边界 |

长序列去自身均值可能削弱慢跳变，须结合独立 B 的结果观察。CLI 诊断和工程内的标准计算分别记录，计数规则不可混用。`drift.nearstate_check` 的标准独立 B 节点默认要求 100+100 帧。已有批次通过 `service_batch_ref` 引用，失效拒绝重采。只有显式设置 `capture.nearstate_mode` 为 `split_b` 才在日常采样中附加前后半段探索统计。缺少真实 ISP 输出时记录 unavailable。

本指南对应样板工程 `examples/ws1000-fpa-drift-flicker`，覆盖 **配方与预检 → 35→20→Bn 独立验证 → 27.5 °C 观测长测 → 全组比较与归档** 四个 Runner 页签。所有按钮都绑定真实的 `drift.*` 编排节点（`ir_test_runner/drift_modules.py`）和零 Qt 示例脚本，UI 不生成任何测量值。

> **能力边界（先读）**
> - 仿真模式的采集/温控/供电是**联调用仿真**，不是实机测量；`mean_dn` / `noise_sigma_dn` 等配方字段只是仿真场景提示，不参与真实标定 key。
> - 实机长测必须加载本机工位配置、使用 `clock_source=auto/wall`（真实硬件拒绝 `virtual`；离线 sim 配方显式使用 `virtual` 以便快速回归），并由 TE 确认阈值、满阱/70% 饱和防线与观测温度。
> - 平台**不会自动上电**：预检只读确认供电；未上电时预检会如实报“供电未确认”，这是正确行为。
> - 暂停只在节点派发前 / `flow.loop` 每轮开始前 / `drift.sample_slot` 采集前等安全边界生效，不会停在设备写/采集中间；取消优先于暂停。

---

## 1. 运行入口

1. 在 Designer 打开 `examples/ws1000-fpa-drift-flicker`（`validate_ws_project` 应零错误）。
2. 点击“运行”直接打开 Runner 窗口（不经过发布/预检阻塞）。
3. 在 Runner 标题栏“切换工位”加载本机 `station.local.json`；没有工位配置时保持仿真。
4. 按页签从左到右操作：配方与预检 → 独立验证 → 长测监控 → 全组比较与归档。

标题栏的“像素反转”开关是**唯一极性所有者**。配方导入后，`recipe_polarity` / `recipe_polarity_locked` 会锁定该开关：运行内外都不可手动切换，只有重新导入另一份配方才可能改变；无法识别的极性值会保持锁定并给出原因，绝不猜一个极性继续采。

---

## 2. 页 1：配方与预检

| 控件 | 绑定 | 说明 |
|---|---|---|
| 配方 JSONC 路径 | 参数 `df_recipe_path` | 相对工程目录解析；支持标准长测配方或二类工程导出的 `ws1000.workpoint_handoff` JSON 与 JSONC 文件 |
| 导入配方并预检 | 流程 `flow_df_import_preflight` | 节点：`drift.plan` → 极性只读脚本 → `drift.preflight`（完成后置 `ready` 就绪态，不产生设备写入） |
| 输出目录 | 参数 `df_output_dir` | 相对工程目录；实际产物写入 `<output_dir>/run_*/`，永不覆盖历史实验 |
| 离散工作点确认表 | `drift_work_points` | 展示工作点、温度、GPOL、积分时间、帧频、读出模式、来源与预检标定状态 |
| 预检与 SOP 核对日志 | `drift_preflight_log` | 同步展示阻断项及器件编号差异、候选规则未签批等 SOP 核对提示，并写入 `journal` 与离线 HTML 报告 |
| 预算/槽数/预检/时钟 KPI | `drift_budget_s` / `drift_slot_count` / `drift_preflight_ok` / `drift_clock_source` | 预算来自配方 `duration_s`，槽数为 `ceil(duration_s / slot_s)` |

### 2.1 配方结构（JSONC，允许整行 `//` 注释）

```jsonc
{
  "recipe_id": "ws1000-fpa-drift-flicker",
  "recipe_version": "1.0.0",
  "polarity": "normal",          // normal | inverted，锁定像素极性
  "polarity_locked": true,

  "high_c": 35.0,                // 35 °C 高点标定
  "low_c": 20.0,                 // 20 °C 低点标定 + 独立 Bn
  "hold_c": 27.5,                // 观测温度（长测 hold）
  "duration_s": 18000,           // 5 h 预算
  "slot_s": 300,                 // 分时槽周期
  "preheat_s": 600,              // 控温后预热/浸泡
  "bn_hold_s": 60,               // 20 °C 低点标定后到独立 Bn 的最短间隔（可配）
  "calib_frames": 100,
  "sample_frames": 100,
  "discard": 12,
  "clock_source": "auto",        // 离线 sim 配方使用 virtual；实机拒绝 virtual
  "saturation_guard_ratio": 0.70, // 70% 饱和防线；0=关闭
  "drift_limit_dn_per_min": 1.0,
  "flicker_limit": 0.5,
  "bn_rel_tolerance": 0.15,
  "bn_abs_tolerance_dn": 0.75,
  "work_points": [ /* 12 个工作点：3 温度 × 2 GPOL × 2 Tint */ ],
  "notes": [ /* 配方说明；会写入 journal/导出 */ ]
}
```

样板配方使用 **2×2 候选组合**：GPOL `3.0 / 3.3 V` × 积分时间 `3000 / 5000 μs`；每个组合在 35/27.5/20 °C 各有工作点，共 12 点，其中 27.5 °C 的 4 点为 hold 观测点。`DriftPlan` 的标定 key 由 `(point_id, gpol_v, integration_us, frames, discard, 尺寸/饱和阈值, 标定温度对)` 组成，同组合的 35/20/27.5 点共享 K/B，但标定索引逐点记录，因此“预热 / 低温复采 / 标定索引”不会串组合。

### 2.2 70% 饱和防线

配方 `saturation_guard_ratio`（默认 `0.70`，`0` 表示关闭）按 TE 确认的满阱 DN 判定：

- `well_fill_ratio = mean_dn / saturation_dn`；
- 安全条件 `well_fill_ratio ≤ 0.70`；
- `saturation_gap = well_fill_ratio − 0.70`，`>0` 超限，行 `verdict=fail` 并带中文 `note`；
- 另给硬饱和 `saturated_ratio`（≥ `saturation_dn` 的像元比例）与有效像元比例；
- 缺少输入或 `guard=0` 时 `invalid`，**绝不静默 pass**。

> **阈值量级风险**：`drift_limit_dn_per_min`、`flicker_limit`、`bn_abs_tolerance_dn`、`bn_rel_tolerance` 等出厂值只是**配方示例**。由于 Bn 可能是绝对 DN 偏置，也可能是相对大偏置的比例量，直接套用示例阈值可能过松/过紧；实机必须由 TE 按器件与工位确认量级后再写入配方，平台不会把这些示例值当作验收结论。

示例中的 `mean_dn` 只是仿真提示；实机满阱、积分时间与 70% 阈值必须由 TE 确认后写入配方/工位，平台不会替用户判定“实机 70% 合格”。

### 2.3 预检输出

- `drift_preflight_ok`：只读供电、温度回读、输出目录可写、工作点/预算结构全部通过；
- `drift_preflight_issues` / `drift_preflight_warnings`：失败项与“尚未标定/温度未到 hold”等提示；
- 预检**不写结果、不启动采样、不上电**；`preflight_ok=false` 时示例流程经 `preflight_assert.py` 硬门槛以 **`FAILED`** 收尾（`drift_state=failed`、状态栏红色），不会显示“完成/绿色”。

---

## 3. 页 2：35 → 20 → Bn 独立验证

三个按钮对应三个独立阶段，每组各自判定，不累计：

| 按钮 | 流程 | 节点 | 输出 |
|---|---|---|---|
| ① 35 °C 高点标定 | `flow_df_stage_35` | `drift.plan` → `drift.preflight` → `drift.calibrate(stage=high)` | 35 阶段标定行、`drift_series_35` |
| ② 20 °C 低点标定 | `flow_df_stage_20` | 同上，`stage=low`（复用 35 阶段数据） | 20 阶段标定行、`drift_series_20` |
| ③ Bn 独立验证 | `flow_df_stage_bn` | 同上，`stage=bn`（生成 K/B + `calibration_ids`） | Bn 行、`drift_calibration_ok` |
| ④ Bn 复验 | `flow_df_verify_bn` | `drift.verify_bn` | `drift_bn_passed` / `drift_bn_rows` / `drift_bn_dn` |

- `drift_stage_complete` 只在 **bn**（或 `stage=all`）时为真；high/low 阶段完成只表示该阶段数据已落盘。
- Bn 验证未通过会阻断后续长测（`require_bn_pass=true`），状态栏与日志显示原始残差/容差，绝不静默放行。
- 每阶段行数据来自 `drift_verify_rows`；表格显示温度、组合、状态与 Bn 残差。Bn 复验行单独显示参考值/残差/是否通过。
- 页面曲线为真实标定行/序列的 **指标 XY（均值 vs RMS）**；没有样本时显示空图而不是伪造曲线。

---

## 4. 页 3：长测监控（三态 + 备注 + 最近批图）

| 控件 | 绑定 | 语义 |
|---|---|---|
| 启动长测 | 流程 `flow_df_long_run` | `drift.plan` → `drift.preflight` → `drift.begin_hold` → `flow.loop(count=slot_count)` 子节点 `drift.sample_slot` → 缺口聚合 → HTML/CSV 导出 |
| 暂停 | `props.drift_action=pause` | 对活动 `RunContext` 调 `request_pause`；下一安全边界停住，已提交行不丢 |
| 继续 | `props.drift_action=resume` | `ctx.resume()`，继续同一 run |
| 停止 | `props.drift_action=stop` | 协作取消（取消优先于暂停）；当前节点未 `mark_committed` 的输出回滚，已提交行保留 |
| 记录备注 | `props.drift_action=note` | 写入 `ctx.vars["drift_note_requests"]`，服务在下一安全边界 drain 成 journal note「[操作员备注] …」，CSV/HTML 都带上；运行中 100 ms 轮询不会清空正在编辑的备注框（画布输入值优先于过期的运行参数快照） |
| 最近批均值/RMS 图 | `drift_last_mean_image` / `drift_last_rms_image` | 服务每槽发布；无新批时保留上一批，不重复伪造 |
| 趋势曲线 | `drift_series_hold` | hold 组（27.5 °C）逐槽漂移趋势 |
| 最后采样时刻 | `drift_sampled_until_s` | 最后一槽的采样截止时刻（与“已完成预算 6s/5h”分开显示，避免把最后采样时刻误当成总时长） |

状态栏会显示：工作点序号/总数、当前点 ID、已运行/预算秒数、漏槽数、暂停原因与“将在下一安全边界继续”。长测完成后，“已运行”KPI 与 RunReport 同源（等于预算 elapsed，如 5 h 虚拟长测为 18000 s），最后采样时刻单独列在“最后采样时刻”KPI（如 17700 s），并可在 `drift_completion_note` 中看到“最后一槽截止 / 槽覆盖 / 预算”的完成说明。

服务发布的主要变量（零 Qt，UI 直接绑定）：

```
drift_state / drift_message / drift_power_ok
drift_point_id / drift_point_index / drift_point_total / drift_group / drift_temp_c / drift_gpol_v / drift_tint_us / drift_frames
drift_slot_index / drift_elapsed_s / drift_budget_s / drift_remaining_s / drift_missed_slots / drift_sampled_until_s / drift_coverage_s / drift_completion_note
drift_last_committed / drift_committed_count / drift_batch_id
drift_last_mean_image / drift_last_rms_image
drift_rows（含 well_fill_ratio/saturation_gap/verdict） / drift_series_35 / drift_series_20 / drift_series_hold / drift_series_bn
drift_notes / drift_preflight_ok / drift_preflight_issues / drift_work_points / drift_budget_summary
recipe_polarity / recipe_polarity_locked
```

**跨槽暂停**：暂停期间物理时间不会冻结；恢复后按真实时间判断下一槽，错过的槽记入 `drift_missed_slots`，不会把漏采槽伪装成已采。

**取消后安全收尾**：每个原子提交行由 drift 节点调用 `ctx.mark_committed()`；取消时引擎保留已提交行、回滚未提交输出（回归：`tests/test_runner_foundation_control.py::test_cancel_keeps_already_committed_rows_and_never_fabricates_missing_ones`）。

---

## 5. 页 4：全组比较与归档

- **全组比较表** `drift_rows`：全部 12 个工作点（35/27.5/20 °C × 2×2 组合），`samples=0` 表示该点仅完成标定、未进入长测；hold 点 `samples` 为逐槽提交数。
- **观测组指标 XY**：`drift_series_hold`（27.5 °C hold 组逐槽均值 vs RMS）。
- **观测组缺口** `drift_gap_hold`：`max(drift_dn_per_min − drift_limit, flicker_index − flicker_limit)`；**`>0` 超出限值/不合格，`≤0` 是安全余量**。
- **Bn 残差缺口** `drift_gap_bn`：`|bn_residual_dn| − max(bn_abs_tolerance_dn, bn_rel_tolerance·|bn_reference_dn|)`；`>0` 超容差。
- **分组汇总表** `drift_group_summary`：35 / 20 / 27.5 / bn 四组的样本数、末次指标、最大缺口、判定。没有可判定样本时输出 `invalid`，不填 0 假装安全。
- **导出**：
  - `flow_df_export_csv`：UTF-8-SIG CSV，含 `point_id/group/drift_dn_per_min/flicker_index/verdict/clock_source` 等列；
  - `flow_df_export_html`：单文件离线 HTML，内嵌 SVG/表格，**零 `<script>`、零外链**；
  - 路径落在 `<工程>/<output_dir>/run_*/`，同秒/重名自动 `-2/-3`，永不覆盖。
  - 产物同时带 `clock_source`（wall/virtual）与 `notes`，便于复盘时间来源与人工备注。

---

## 6. 关闭后重新打开：查看原归档（不扩建断点续采）

长测产物全部落在工程目录下，关闭 Runner 不会删除：

```
<工程>/<output_dir>/run_<时间戳>/
├─ drift_journal.json          # 计划指纹、提交行、missed/notes/导出路径
├─ calibration_index.json      # 每个工作点的 K/B + Bn 记录
├─ calibration/stage_*.npz     # 35/20/Bn 阶段统计
├─ drift_points.csv            # 全组比较 CSV（UTF-8-SIG）
└─ drift_report.html           # 单文件离线 HTML
```

重新打开 Runner 只是**新会话/新实验**：平台当前**不做断点续采**，也不会自动把旧 `run_*` 当成当前结果。查看原归档的真实用法：

1. 关闭 Runner（或直接打开资源管理器）；
2. 进入 `<工程>/<output_dir>/run_<时间戳>/`；
3. 双击 `drift_report.html` 离线查看全部表格/曲线/备注；CSV 可直接用 Excel 打开；
4. 需要新实验时重新点“启动长测”，会生成新的 `run_*` 目录，旧归档保持不变。

> 页面 4 的“CSV 路径/HTML 路径”显示的是**本次会话**最近一次导出的绝对路径；重开窗口后不会显示旧路径，请按上面的目录结构查找。

## 7. 验证命令

在仓库根目录（`<venv-python>` 为项目虚拟环境解释器）：

```powershell
$env:QT_QPA_PLATFORM = "offscreen"
<venv-python> -m pytest tests/test_fpa_drift_flicker_e2e.py tests/test_ws_drift_ui.py tests/test_ws_runner_close_event.py -q
<venv-python> -m pytest -q
<venv-python> -m ir_test_runner --smoke
```

`tests/test_fpa_drift_flicker_e2e.py` 覆盖：4 页签/1008 栅格/零错误校验、真实按钮→`drift.*` 节点绑定、配方极性锁定、35/20/Bn 三阶段独立标定、27.5 °C 4 工作点长测、暂停+备注+继续、CSV/HTML 离线导出与路径锚定。仿真只用于契约回归，报告不构成实机验收。

---

## 8. 已知限制

1. 真实硬件必须由工位提供供电只读确认、黑体控温、采集能力；缺失时严格模式直接失败，不会降级为仿真。
2. 仿真下的 mean/RMS 曲线是确定性场景数据，不能用于 NETD、漂移/闪变指标的实机结论。
3. `noise_1f` / `flicker_index` 已接入指标组的纯算法实现，但实机阈值与 golden 验收仍需指标/TE 确认；行 `note` 会标注临时/未对齐状态。
4. 70% 饱和防线已按 `well_fill_ratio ≤ 0.70` 判定；实机满阱 DN、积分时间与阈值仍须 TE 确认。
5. 协作暂停只对串行流程生效；`flow.parallel` 分支会在整个并行节点 join 后才响应暂停，禁止在并行分支内做长时间设备采集。
6. `bn_hold_s` 默认 60 s（20 °C 低点标定后到独立 Bn 的最短间隔，可配）；示例阈值均为 TE 待确认量级，绝对 DN 与相对大偏置两种口径不可混用。
