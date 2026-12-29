# SIMPLIS Agent Bridge (`simplis-agent-bridge`)

[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)
[![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-blue.svg)](pyproject.toml)
[![MCP: FastMCP stdio](https://img.shields.io/badge/MCP-30%20tools%20(stdio)-teal.svg)](#本地-mcp-server30-个工具)

[English](README.md) | 简体中文

**面向 Windows 商业版 SIMetrix / SIMPLIS（≤ 9.1）的本地 AI Agent 自动化仿真、闭环自动整定、蒙特卡洛扫参与确定性原理图生成工具链及 FastMCP Server。**

> **免责与合规声明**  
> 本项目为**非官方开源社区工具**，与 SIMetrix Technologies Ltd. 及 SIMPLIS Technologies Inc. 无任何隶属、背书或赞助关系；`SIMetrix` 与 `SIMPLIS` 为各自权利人的注册商标。  
> 本仓库**不包含**任何商业软件二进制、加密模型、厂商符号库或授权绕过代码，仅调用本机已合法授权并手动打开的商业版 GUI 公开命令行/脚本接口，供单用户本机桌面辅助使用。使用者须自行遵守其 SIMetrix/SIMPLIS 软件许可协议（EULA）。

---

## 核心特性

1. **≤ 9.1 全兼容，零源工程污染**：不依赖 SIMetrix 9.2+ 内嵌 Python API，完全基于 `SxCommand.exe` / `SIMetrix.exe /i /s` + 原生 `.sxscr` 脚本 + 磁盘 CSV/LOG 交换；所有仿真均在 `workdir/<job_id>/` 隔离副本执行（支持多层 `.sxcmp`/`.sxsch` 子电路与 `.INCLUDE`/`.LIB` 递归暂存，安全适配只读 NAS/UNC 仓库）。
2. **闭环验证与自动调参**：支持 POP / AC Bode / TRAN 自动化仿真与默认静默后台画图（不弹多余波形窗、使用 `CloseSheet /noerr /force` 无未保存弹窗）；POP 不收敛时自动触发原生 `.TRAN` 热身 + `.OPTIONS POP_USE_TRAN_SNAPSHOT` 快照自愈；内置对数空间 Nelder-Mead 补偿器自动整定与 E24 标准值规整。
3. **确定性原理图生成与安全增量改图**：通过「YAML 拓扑规格 → Python 确定性布局编译器 → `.sxscr` → `.sxsch` + `Netlist /diag` 校验」解耦 LLM 与坐标，基于本机实测校准引脚表（`pin_calibrator.py`）支持双轨功率级、隔离型半桥 LLC、整体连线控制模块及加密 IC 模板挂载；另提供纯 ASCII/GUI 双模式增量改图（`schematic_patcher.py`）。
4. **30 工具本地 stdio FastMCP Server + 顶层解析设计/S-Z-FRA 稳定性 + `.sxcmp` 组件全生命周期**：涵盖第一性原理功率定型与补偿综合（`simplis_design_calc`）、时域 Lock-In FRA 频响提取（`simplis_analyze_fra`）、理论/POP-AC/FRA 三轨物理归因比对与 Z 平面极点/LCO 判据（`simplis_compare_stability`）、全局最小 GM 环路评估、中英双语器件检索、原理图 NetGraph 连通性 Diff，以及可下钻 `.sxcmp` 组件生成、YAML 清单行级回写、父图实例同步与本地所见即所得 HTML 弹窗编辑器。

---

## 效果示例

### 项目总览海报（一图看懂能力与实测效果）

![SIMPLIS Agent Bridge 项目简介海报](docs/assets/poster_overview_zh.png)

### 闭环同步 Buck（12V → 1.05V / 1.2 MHz）自动建图与 5 组 L/C 扫参对比

由 YAML 自动编译生成双轨功率级 + Type-III 整体连线原理图，并自动完成 5 组电感/电容工况的环路 Bode 与 `0.3A ↔ 2.7A` 负载阶跃对照（共 10 次隔离 SIMPLIS 仿真，耗时 22 秒）：

| 自动生成的闭环同步 Buck 原理图 | 5 组 L/C 扫参 — 闭环 Loop Gain（Bode 叠加） |
| :---: | :---: |
| ![Generated Closed-Loop Sync Buck Schematic](docs/assets/buck_closed_loop_schematic.png) | ![5-Case L/C Sweep Bode Overlay](docs/assets/buck_lc_sweep_bode.png) |

**5 组 L/C 扫参 — 0.3A ↔ 2.7A 负载阶跃多色叠加波形（总览 + 上/下阶跃放大 + 电感电流）**

![5-Case L/C Sweep Load Transient Overlay](docs/assets/buck_lc_sweep_transient.png)

---

## 前置条件

1. Windows 环境并已安装合法授权的商业版 **SIMetrix / SIMPLIS（≤ 9.1）**（Free Elements 免费版因官方禁用脚本接口而不支持）。
2. Python 3.11+（执行 `pip install -r requirements.txt` 或 `pip install -e .`）。
3. 运行涉及 GUI 的工具前，请**预先手动打开一个 `SIMetrix/SIMPLIS` 窗口**（零 GUI 只读工具如查库、静态 lint、指标提取、日志诊断在未开 GUI 时也可直接运行）。

---

## 快速开始

```powershell
# 1. 安装依赖
pip install -r requirements.txt

# 2. 环境体检并生成本机 config.yaml（请先打开一个 SIMetrix GUI 窗口）
python -X utf8 src/env_probe.py

# 3. [首次使用“从零生成原理图”前执行一次]
#    对本机 SIMetrix 常用符号执行实测引脚校准 -> 生成 data/symbol_pins.json
python -X utf8 src/pin_calibrator.py
```

### 常用命令行入口

```powershell
# 零 GUI 静态原理图检查与跨层 .VAR/.GLOBALVAR 解析
python -X utf8 src/runner.py --schematic "<path/to/circuit.sxsch>" --lint-only

# 零 GUI 检索本机 .sxslb 符号与 .lb/.lib 子电路模型
python -X utf8 src/library_index.py "vco" --simplis-only

# 隔离运行单次 POP + AC + TRAN（支持器件属性 / .VAR 覆写与 POP 自动自愈）
python -X utf8 src/runner.py `
  --schematic "<path/to/circuit.sxsch>" `
  --analyses pop,ac,tran `
  --param C1.C=330u --var FXOVER=80k

# 提取 AC Bode / TRAN 指标 + 自定义 .meas 表达式 + 功率级效率/ZVS 分析
python -X utf8 src/metrics.py `
  --ac-csv workdir/<job_id>/ac_bode.csv `
  --tran-csv workdir/<job_id>/tran.csv `
  --meas il_rms="rms(IL)" --power-stage `
  --bode-png output/bode.png --tran-png output/tran.png

# 网格 / Corner / 蒙特卡洛+极值扫参 -> Markdown 报告 + 叠加/分布图
python -X utf8 src/sweep.py --sweep-config examples/sweep_config.yaml
python -X utf8 src/sweep.py --sweep-config examples/monte_carlo_config.yaml

# 闭环补偿器自动整定（含 E24 标称化与前后 Bode 对比图）
python -X utf8 src/auto_tune.py --tune-config examples/auto_tune_config.yaml

# YAML -> 确定性 .sxsch 建图 + Netlist /diag + 预览 PNG + SIMPLIS 验证
python -X utf8 src/schematic_gen.py `
  --spec examples/buck_spec.yaml `
  --out output/sync_buck_generated.sxsch `
  --preview-png output/sync_buck_generated_preview.png `
  --verify-sim --tran-png output/sync_buck_generated_tran.png

# YAML -> 可下钻层次化组件 .sxcmp（外层块符号 + 内部 modport 端口 + TabValueDialog 弹窗）
python -X utf8 src/component_gen.py `
  --spec examples/component_vr_ctrl_36pin_side.yaml `
  --out output/VR_CTRL_36PIN_SIDE.sxcmp `
  --parent-demo output/VR_CTRL_36PIN_SIDE_demo.sxsch

# 启动本地所见即所得 HTML 组件编辑器（仅监听 127.0.0.1，随机 token 保护）
python -X utf8 src/component_editor.py --root "<path/to/workspace>" --port 8765

# 修改 .sxcmp 后将新模板/可见性同步到父图已放置实例（保留实例自定义参数值）
python -X utf8 src/component_instance_sync.py "<component.sxcmp>" "<parent.sxsch>"
```

---

## 本地 MCP Server（30 个工具）

| MCP 工具 | 是否需要 GUI | 功能说明 |
| :--- | :---: | :--- |
| `simplis_check_env` | 可选 | 检查本机安装、存活 GUI PID、4 秒响应探活与 `config.yaml` |
| `simplis_gui_control` | 是 | 枚举 SIMetrix 窗口、自动清理模态确认窗与非模态报错/状态窗、或截取实时现场图（支持 `return_image=True`） |
| `simplis_get_active_context` | 是 | 获取当前打开的原理图列表、激活图纸路径、已选器件与内存中已加载的数据组 |
| `simplis_inspect_hierarchy` | 否 | 只读解析多层 `.sxsch`/`.sxcmp` 层次树、`.VAR`/`.GLOBALVAR`、顶层器件与探针（支持 `schematic="active"`） |
| `simplis_lint_schematic` | 否 | 静态原理图检查（缺失子块/包含文件、`.PRINT ALL`、缺 `PSP_NPT`、跨层变量遮蔽与冲突） |
| `simplis_summarize_topology` | 否 | 零 GUI 反向语义拓扑提取（重建引脚-网络邻接表；传 `compare_with` 可做两图 NetGraph 连通性 Diff） |
| `simplis_search_library` | 否 | 中英双语检索本机 `.sxslb` 符号与 `.lb`/`.lib` 模型（支持「数字PID/斜坡/光耦/波特探针」等 55+ 中文别名） |
| `simplis_patch_schematic` | ASCII: 否 / 挂载: 是 | 安全增量改图（`set_prop`/`set_var`/`strip_print_all`/`disable_probe`/`add_vprobe`/`add_shunt_rc`/`add_ac_injection`） |
| `simplis_design_calc` | 否 | 顶层第一性原理定型（Buck/多相/Boost/Buck-Boost/Flyback/LLC）、Type-II/III/OTA/数字 PID 综合与 PCM/ACOT 稳定性校核 |
| `simplis_run_sim` | 是 | 隔离副本跑 **SIMPLIS**（含 POP 快照自愈与报错窗静默清理）或 **SIMetrix SPICE**（`.OP`/`.DC`/`.AC`/`.TRAN`），支持 `schematic="active"` |
| `simplis_query_results` | 是 | 免重跑查询现有内存组或磁盘 `.sxdat`：列向量、按需补导漏探节点 CSV、提取 POP/稳态工作点汇总 |
| `simplis_extract_metrics` | 否 | 提取 AC Bode（$f_c$/PM/全穿越点全局最小 GM）与 TRAN 指标并出图（支持 `.csv.gz` 与 `return_image=True`） |
| `simplis_analyze_fra` | 否 | 时域 Lock-In 正交 DFT 频响提取（支持非线性/数字/ACOT/Verilog 环路单频或多正弦相干扫频与 Bode 出图） |
| `simplis_compare_stability` | 否 | S/Z 域闭环极点与 LCO 极限环校核，以及理论 / POP+AC / FRA 三轨 Bode 对比与物理偏差归因（延时 ns / 增益偏置 / 高频差异） |
| `simplis_measure` | 否 | 安全 AST `.meas` 表达式引擎（`rms`/`avg`/`integ`/`freq`/`duty`/`pp`/`pk`）与功率级应力/效率/ZVS 分析 |
| `simplis_sweep_params` | 是 | Grid / Corner / Monte Carlo + Worst-Case 扫参（3σ 良率与分布直方图，支持 `async_mode=True`） |
| `simplis_auto_tune` | 是 | 对数空间闭环补偿器自动整定 + E24 标称化 + 前后 Bode 对比图（支持异步与内联图像返回） |
| `simplis_jobs` | 否 | 异步后台任务管理（`list` / `status` / `cancel`），状态持久化落盘 |
| `simplis_build_schematic` | 是 | YAML 拓扑编译为确定性 `.sxsch` + `Netlist /diag` 校验与预览图（支持 `return_image=True`） |
| `simplis_build_component` | 是 | 从 YAML 编译生成可下钻 `.sxcmp` 层次化组件（坐标/四边布局、内部 `modport` 与 `TabValueDialog` 参数弹窗） |
| `simplis_component_read` | 否 | 读取任意已有 `.sxcmp` 生成可编辑 YAML 清单（`simplis-component-edit/v1`，不改动子电路） |
| `simplis_component_read_yaml` | 否 | 直接读取编辑清单 YAML 或组件构建 YAML（零 GUI） |
| `simplis_component_bind_yaml` | 否 | 将构建 YAML 中的 `parameter_dialog` 无损绑定到已有 `.sxcmp` 生成可回写清单 |
| `simplis_component_preview` | 否 | 校验编辑清单并预览受影响外层符号与 `.GLOBALVAR` 行级 diff（不落盘） |
| `simplis_component_apply` | 否 | 仅增量回写受影响外层符号与 `.GLOBALVAR` 行（带字节级备份、`.lck` 锁与陈旧校验，子电路逐字节不变） |
| `simplis_component_sync_instances` | 否 | 修改 `.sxcmp` 后同步刷新父图 `.sxsch` 已放置实例的 `SIMPLIS_TEMPLATE` 与显示属性（默认保留实例参数值） |
| `simplis_component_editor_start` | 否 | 启动本地 `127.0.0.1` 令牌保护的所见即所得 HTML 组件参数/布局编辑器，返回可点击 URL |
| `simplis_component_editor_stop` | 否 | 停止本 MCP 进程启动的本地 HTML 组件编辑器服务 |
| `simplis_exec_script` | 是 | 带安全护栏的原生 `.sxscr` 脚本逃生舱（超时保护、防误改原图与变量回读） |
| `simplis_diagnose_log` | 否 | 将 SIMPLIS `.err` / `.dbg` 日志归类为结构化根因与修复建议 |

### MCP 接入配置示例（Claude Code / Antigravity / Cursor）

```json
{
  "mcpServers": {
    "simplis": {
      "type": "stdio",
      "command": "python",
      "args": [
        "-X",
        "utf8",
        "<path/to/simplis-agent-bridge>/src/mcp_server.py"
      ],
      "env": {
        "PYTHONIOENCODING": "utf-8"
      }
    }
  }
}
```

> 仓库同时附带 [`skill/SKILL.md`](skill/SKILL.md)，可直接放入 Agent Skill 目录复用完整的 SIMPLIS 9.1 操作规程与避坑清单。

---

## 运行离线验证门禁与单元测试（无需安装 SIMPLIS）

```bash
# 运行完整 5 阶段离线验证门禁（py_compile + ruff + 领域反模式/契约检查 + 全量单测 + 泄漏审计）
python -X utf8 scripts/verify.py

# 或单独运行全量离线单元测试：
pytest tests/ -v
python -X utf8 -m unittest discover -s tests -p "test_*.py" -v
```

---

## 致谢

- 层次化 `.sxcmp` 组件生成、YAML 清单增量编辑、父图实例同步与所见即所得 HTML 编辑器模块吸收并融合自社区贡献 [williamszy/simplis-agent-bridge](https://github.com/williamszy/simplis-agent-bridge)（已在本仓库适配 `CloseSheet /noerr /force`、隔离目录、零外部依赖离线测试与 `verify.py` 门禁）。
- 顶层第一性原理定型计算器（`design_calc.py`）、S/Z 域与三轨稳定性物理归因引擎（`stability.py`）、时域 Lock-In FRA 思路、全局最小 GM 判据、中英双语器件别名及扩充 SIMPLIS/Verilog 错误码诊断规则吸收适配自 [Liuxd-1230/simplis-automation](https://github.com/Liuxd-1230/simplis-automation)（MIT License）。

---

## 开源协议

本项目基于 [MIT License](LICENSE) 开源。
