# AI 编码指南

## English summary

- Data flows one way: caller arguments → `capture.run_capture` → `driver.ChartDriver.run(<page script>)` → files in the batch directory → `results` readers → CLI and MCP.
- Page scripts are the only code that touches TradingView's internals. Add one by writing the `.js` file, listing it in `page.SCRIPTS`, and testing it with the fake chart model in `tests/js/`. Only `switch.js` (symbol and resolution) and `history.js` (older bars, asked for only with `history_from`) change the chart; `open_layout.js` opens the layout in a new tab and runs only for `reopen-layout`.
- One process at a time drives a TradingView Desktop: `store.DesktopLock`, keyed by the debugging port and kept outside the output root, is taken before the output root's `BatchLock` by a capture, the doctor and `reopen-layout`.
- MCP tools and CLI commands are thin wrappers over the same functions; add both together, unless agents have no use for the command or it opens a tab in the user's window (`reopen-layout`).
- Versions follow SemVer; changing output files or MCP parameters is a breaking change.

## 模块关系

```text
cli.py / mcp_server.py        两个入口，参数校验之后调用同一套函数
        │
jobs.py                       后台进程（posix_spawn + setsid）、进度、续跑
        │
capture.py                    批次流程：自检 → 逐品种切换、等待、（载入历史）、提取、截图、写文件 → manifest
      │            │          │             │
readiness.py  history.py  images.py  diagnostics.py
        │
driver.py                     ChartDriver / DesktopControl 接缝；CdpDriver、RealDesktop
   │            │
desktop.py     cdp.py         接上带端口开着的桌面版或带端口打开它、放手；DevTools 客户端
        │
page.py + page/*.js           固定页面脚本：alive、ready、switch、history、extract、screenshot、diagnose、open_layout
        │
store.py / config.py / errors.py / validation.py   写文件与两把锁（桌面版锁、批次锁）、配置、错误码、输入格式
results.py                    读批次、读品种数据、裁图
launcher.py                   生成双击打开桌面版的 TradingView Capture.app（只有命令行 install-launcher）
prune.py                      只保留当天的批次：列出更早的批次，或移到废纸篓
reopen.py                     没有标签页显示布局时把它开到新标签页（只有命令行 reopen-layout），直接用 desktop.py 与 cdp.py
```

## 数据流

1. 调用方传入布局 ID、TradingView 代码、周期、输出目录、必需指标。
2. `capture.run_capture` 先拿这个桌面版的锁（`store.DesktopLock`，按调试端口，和配置文件、输出根目录无关），再拿输出根目录的批次锁；然后建目录，接上带端口开着的桌面版（没开就带端口打开它），跑 `diagnose` 自检。`doctor` 和 `reopen-layout` 按同样的顺序拿这两把锁。
3. 每个品种：`ready` 记下切换前的指纹 → `switch`（图表对换周期明确说“不行”、周期也没变时，隔 2 秒重问，问满 4 次报 `RESOLUTION_REFUSED`，报之前再问一个所有品种都有的周期，分辨是标签页卡住还是这个品种换不了；重问都在 Python 里做，不在页面里等） → 轮询 `ready` 直到必要指标齐全且 `readiness.judge` 判定就绪 →（传了 `history_from` 时）轮询 `history` 要更早的 K 线，直到 `history.load_history` 判定载入完，再等 `ready` 判定指标重新算完 → `extract` 一次读完；若主图身份及数据有效但暂缺必要指标，使用原期限的剩余时间重新等待和抽取 → 完整后才 `screenshot`。
4. 文件先写进 `raw/.<名>.partial-<次>/`，全部成功后整目录改名为 `raw/<名>/`；失败的半成品移到 `attempts/<次>/`，从不删除。
5. 收尾恢复原品种和周期；只有本工具打开且 `keep_open = false` 的桌面版才退出，其余留着；写 `capture-manifest.json`（`desktop.launched`、`desktop.leftOpen` 记下这一批是否打开了桌面版、是否留着）。

## 新增或修改页面脚本

1. 在 `tests/js/` 用 `fake_tv.mjs` 的假图表模型写一个失败的用例；数据一律编造。
2. 写或改 `src/tradingview_capture_mcp/page/<名>.js`：只读，参数只从 `ARGS` 读，返回可 JSON 化的值。
3. 新脚本要加进 `page.SCRIPTS`；不依赖 `common.js` 的脚本还要加进 `_STANDALONE`。
4. 跑 `node --test "tests/js/*.test.mjs"` 与 `uv run pytest -q`。
5. 能改变图表状态的只有 `switch.js`（品种和周期，收尾恢复）和 `history.js`（只多载入更早的 K 线，不动视图和缩放，换品种即丢弃）；`open_layout.js` 不动图表，只把布局开到一个新标签页，只有 `reopen.py` 用它。任何新脚本都不得改变状态。等待一律在 Python 里轮询，不在页面里用定时器：桌面版窗口在后台时，页面的定时器可能被推迟十几秒。

## 新增 MCP 工具或命令行子命令

- 先在 `results.py`、`jobs.py`、`capture.py` 或 `desktop.py` 写好函数和测试，再在 `mcp_server.py` 和 `cli.py` 各加一个薄包装。只管本机安装、对代理没有用的命令（`install-launcher`、`mcp`、`run-job`）只有命令行；`reopen-layout` 会在用户的窗口里开标签页，也只有命令行：能改变页面状态的入口越少越好。
- MCP 工具名和参数名用 snake_case；错误一律抛 `CaptureError`，入口负责转换成 `ToolError` 或 JSON 错误输出。
- 工具只能导出或读取数据；任何上传、提交或调用外部业务接口的工具都不在本项目范围内。

## 版本号

- 语义化版本：修复升修订号，兼容的新能力升次版本号，改输出文件结构或 MCP 参数升主版本号。
- 版本号同时改 `pyproject.toml` 与 `src/tradingview_capture_mcp/__init__.py`，并更新 `CHANGELOG.md`。
