# AGENTS.md

本文件是 `tradingview-capture-mcp` 的 AI 编码入口，Claude Code 与 Codex 都读这一份。修改代码前先读本文件，再按改动的风险读对应规范和真实代码。

## English summary

- This repository is public. Never commit real layout IDs, TradingView usernames, private indicator names or table contents, real screenshots, local absolute paths, IP addresses or tokens. Test fixtures are made up.
- The tool only exports chart data and screenshots. It never decides which symbols to capture and never uploads anything; callers do that.
- Hard rules: no arbitrary page scripts; the only page actions that change state are switching symbol and resolution (restored at the end) and, when a caller passes `history_from`, asking TradingView for older bars (`history.js`, which never moves the view or the zoom), and, only for the command `reopen-layout` and only while no tab shows the layout, opening that layout in a new tab (`open_layout.js`; no tab is navigated, reloaded or closed); the DevTools port listens on loopback only; stop only a process this tool started, never the user's TradingView; files 0600 and create-only.
- Verify with `uv run pytest -q`, `node --test "tests/js/*.test.mjs"`, `uv run ruff check`, `uv run ruff format --check` and `bash scripts/check-private-content.sh`.
- TradingView Desktop can stay open for the user. A batch uses one that runs with this tool's loopback-only port as it is and leaves it running; when none runs, it opens one with the port (and switches that stop background tabs from being slowed down) and, by default (`keep_open = true`), leaves it running too. It switches only the layout's tab and puts the symbol and resolution back.
- One capture at a time per TradingView Desktop. A lock keyed by the debugging port (`store.DesktopLock`, in `~/.config/tradingview-capture-mcp/locks/`, a fixed place that no setting moves) is taken by whatever drives the desktop: a capture, the doctor and `reopen-layout`. A second capture gets `BATCH_LOCKED` whatever config file or output root it was given: wait, or read a batch that exists, and never point another config or output root at the same desktop to get around it. Two captures switching one tab at once left it refusing every change of resolution (2026-12-31, Desktop 3.5.1).
- `RESOLUTION_REFUSED`: the chart said no to the requested resolution and kept its own, asked four times two seconds apart. The tool then asks it for a resolution every symbol has (a weekly chart, say) and reports the answer as `tabStuck`. A tab that refuses that too is stuck: before any symbol is captured the batch stops (ask the user to close the tab and reopen the layout, then `capture_retry`). In every other case that symbol alone fails. See "常见情况".
- The message of `BATCH_LOCKED` (desktop in use) and of a stuck tab's `RESOLUTION_REFUSED` says what to do, so a caller that sees nothing but the error can act on it. The MCP instructions (`mcp_server.INSTRUCTIONS`) keep every rule an agent acts on within their first 4,096 characters, because Claude Code shows no more of them (2027-01-02); what a field means comes after that and in the tool descriptions. `tests/test_mcp_server.py` checks both.
- `TV_ALREADY_RUNNING` now means TradingView Desktop runs without that port (opened from the Dock or Finder, full screen or not). The port can only be opened at launch, so ask the user to quit it with Cmd+Q, never kill it, then reopen it with the TradingView Capture launcher, `tradingview-capture open` or MCP `desktop_open` (or leave it closed), and call `capture_retry` on the same `output_dir`. See "常见情况" below.
- Keep only the current day's batches: after the day's captures (or before a new day's first one) call `output_prune` without `apply`, then with `apply=true`. It moves this tool's older batch folders to the macOS Trash and never deletes for good; never empty the Trash for the user.
- A required study hidden on the layout fails with `STUDY_HIDDEN`; `notExported` lists what the tool could not export, so an empty part of the data is never mistaken for nothing drawn.
- `history_from` (YYYY-MM-DD) loads each chart's history back to 00:00 UTC on that date before the read. `reached: false` together with an `endOfData` flag means TradingView sent everything it gives (`limit`: this account or timeframe gets no older bars; `end`: the data starts there); a load that does not finish fails that symbol with `NOT_READY_TIMEOUT`, reason `history`. See "常见情况".
- Each symbol's `image` evidence lists `collapsedStudies`: studies whose own pane is collapsed (or hidden behind a maximized pane), so `image.png` lacks that pane although their data is complete. `LAYOUT_NOT_FOUND` at startup usually means the network was down or the layout ID is wrong; retry with `capture_retry`. With TradingView already open, the layout's tab was closed or crashed: `tradingview-capture reopen-layout --layout <id>` opens it in a new tab and switches the window away from the tab in view, so tell the user first. A chart may show a symbol under its feed (`BATS:AAPL` for `NASDAQ:AAPL`); `identity.listedSymbol` keeps the listing. See "常见情况".
- `tests/test_scope.py` checks the hard rules on the source (which scripts may change the chart, the one script that opens a tab and the one module that runs it, the usual ways for a script to leave its own tab, no network or storage in the page, only `Runtime.evaluate`, no `pkill`, no `--remote-debugging-address`); change it together with the rules.
- The maintainer and the maintainer's own Claude/Codex sessions may merge to `main` directly; everyone else opens a PR that the maintainer reviews. Squash only, never force-push.

## 项目定位

- 名称：`tradingview-capture-mcp`；Python 包 `tradingview_capture_mcp`；命令行 `tradingview-capture`。
- 职责：驱动 TradingView 桌面版，把调用方指定品种的渲染图、与原生导出同列的 CSV、指标的表格 / 标签 / 线 / 框 / 绘图导出成文件，交给 AI 代理。
- 边界：不决定采哪些品种，不分析，不上传。数据怎么核对、怎么用、提交到哪里，都是调用方的事。
- 技术栈：Python 3.12+、uv、MCP Python SDK 2.x、websockets 17（同步客户端）、Pillow；页面脚本是 JavaScript。
- 设计与计划：`docs/superpowers/specs/`、`docs/superpowers/plans/`。

## 修改前阅读顺序

1. `README.md`：用法、输出、安全边界。
2. `docs/ai-coding/README.md`：规范索引。
3. `docs/ai-coding/AI_CODING_GUIDE.md`：模块关系、数据流、新增页面脚本的步骤。
4. `docs/ai-coding/AI_ENGINEERING_GUARDRAILS.md`：风险分级与完成标准。
5. `docs/ai-coding/SECURITY_CODING_SPEC.md`：端口、脚本、进程、文件、网络、日志、私有内容七条规则。
6. `docs/ai-coding/TESTING_SPEC.md`：三层测试与夹具规则。
7. 其余规范：目录结构、注释风格、设计模式。

## 硬规则

- 不执行调用方传入的任意脚本。页面脚本只有 `src/tradingview_capture_mcp/page/` 下随版本固定的几个，参数只以 JSON 字面量传入。
- 页面里会改变状态的动作只有三种：
  - 切换品种和周期（`switch.js`），收尾必须恢复原值；
  - 调用方传 `history_from` 时向 TradingView 要更早的 K 线（`history.js`，主图序列的 `requestMoreData`，与往左拖动图表时它自己发的请求相同），只多载入历史，不移动视图、不改缩放和任何属性，换品种就丢掉，所以不需要恢复；
  - 命令行 `reopen-layout` 把布局开到一个新标签页（`open_layout.js`，与点开一个本站链接相同）：只在没有任何标签页显示这个布局、并且有一个图表标签页答得上话时做，一次命令最多开一次；只收校验过形状的布局 ID，网址由脚本用固定的同站路径拼，不接受调用方传网址；原来的标签页不导航、不重新加载、不关闭，崩溃的那个也不碰。这个动作不加成 MCP 工具，采集流程也不自己做。
- 不点菜单，不改指标参数，不动绘图，不建警报，不打开 Pine 编辑器。
- 同一个桌面版同一时刻只许一个进程动它。凡是会驱动桌面版的入口（采集、`doctor` / `diagnose`、`reopen-layout`）开工前先拿这个桌面版的锁（`store.DesktopLock`，按调试端口一把，放在 `~/.config/tradingview-capture-mcp/locks/`），再拿输出根目录的批次锁；拿不到报 `BATCH_LOCKED`，锁文件打不开也建不了就拒绝采集（`INTERNAL_ERROR`），不许在没有锁的情况下继续。锁的位置取自系统的用户数据库，不随配置文件、输出根目录和 `$HOME` 变；不加配置项、环境变量或参数让它换位置或被跳过。新增会驱动桌面版的入口时同样先拿这把锁，并补一条“别的输出根目录下的采集占着它时被挡住”的用例。
- 调试端口只能监听 127.0.0.1 / [::1]；绝不传 `--remote-debugging-address`。桌面版开着端口就开着：`keep_open = true`（默认）时本工具启动的桌面版采完留给用户继续用，`false` 时采完退出。
- 只停止本工具启动的那个进程（`keep_open = false` 时采完退出它；刚启动的发现端口不在本机回环上时停掉它）；禁止 `pkill`、`killall`，禁止按进程名结束进程。已经开着的桌面版一律不关：带本工具端口（只监听本机回环、监听者就是 TradingView 进程）就接上去用，没带端口就报 `TV_ALREADY_RUNNING`，端口不在本机回环上就报 `CDP_NOT_LOCAL`。
- 输出文件一律 0600、只新建（`O_EXCL`），目录 0700；例外只有 `job.json` 和续跑时的 `capture-manifest.json`，两者原子替换。
- 子进程只用固定参数列表，不经 shell。
- 清理只把 `output_root` 下本工具在原处写下的批次（有本工具的 `batch.json`，且批次自己的 `job.json` 记的就是这个目录）交给 `/usr/bin/trash` 移到废纸篓，不永久删除，不跟随符号链接；副本、套着别的批次的目录和别的文件一律不碰；工具和代理都不清空废纸篓。新批次不能建在另一个批次里面。
- 不访问桌面版自身连接以外的网络；不读取、不保存 TradingView 凭据。
- 要留着的桌面版用 `/usr/bin/open -a` 经 macOS 自己的方式打开（它是用户会话里的普通应用，不是某个批次进程的子进程）；`keep_open = false` 时本工具直接启动它，环境去掉 `ELECTRON_*`、`DYLD_*`、`NODE_OPTIONS`、`NODE_PATH`，其余照传：宿主传下来的 `ELECTRON_RUN_AS_NODE` 会让桌面版以纯 Node 启动，没有窗口也没有调试端口。两种都带 `--disable-background-timer-throttling`、`--disable-renderer-backgrounding`、`--disable-backgrounding-occluded-windows`，免得后台标签或被挡住的窗口里图表的定时器被放慢（2026-11-19 实测：后台标签里 50 毫秒的定时器要等约 1 秒）。
- 上面关于页面脚本、DevTools 方法、调试端口和结束进程的规则由 `tests/test_scope.py` 扫描源码把关；改规则时同步改它，不要为了让它通过而放宽。

## 验证命令

```bash
uv run pytest -q
node --test "tests/js/*.test.mjs"
uv run ruff check
uv run ruff format --check
bash scripts/check-private-content.sh
```

活体测试只在本机、桌面版已登录时运行：`TRADINGVIEW_CAPTURE_LIVE=1 uv run pytest -m live -q`，私有输入从 `TRADINGVIEW_CAPTURE_LIVE_*` 环境变量读，不写进仓库。活体测试拿的是真实的桌面版锁（其余用例的锁都在各自的临时目录里）：这台机器上有别的采集在跑时它报 `BATCH_LOCKED`，等那一批结束再跑。

## 提交与合并

- 提交信息与 PR 标题用英文 Conventional Commits，例如 `fix(page): match the native export header`。
- 维护者本人，以及维护者本机用维护者账号运行的 Claude / Codex 会话，可以直接合并到 `main`；合并前本机验证命令必须全过，合并后看 CI，红了马上修。
- 其他人都要走 PR：CI 全绿、维护者审核确认是有益的改动并批准、评审对话全部解决。
- 只允许 squash 合并；禁止强推（含 `--force-with-lease`）和删除 `main`；任何代理都不得修改 ruleset 或仓库权限。
- 推送被拒时先 `git fetch`，在最新远端上 rebase 并重跑验证。

## 常见情况

使用或修改本工具时遇到下面这些情况，先按这里处理，不要自己猜。

- **`TV_ALREADY_RUNNING`**：桌面版开着，但没带本工具的调试端口（从程序坞、访达或聚焦搜索打开的），全屏还是窗口都一样。调试端口只能在启动时打开，所以接不上。`capture_start` / `capture_retry` 会当场报这个错，什么都不建：请用户用 ⌘Q 完全退出（只关窗口不够），再用 `TradingView Capture` 启动器（`tradingview-capture install-launcher` 装在 `~/Applications`）、`tradingview-capture open` 或 MCP `desktop_open` 重新打开，也可以先不开、让下一批采集自己带端口启动它（采完留着）；然后用同样的参数再调一次。采集开始后才这样打开、或命令行 `--foreground` 这类批次已经建好又因此停下的，对同一个 `output_dir` 调 `capture_retry`。不要替用户结束进程。带着端口开着的桌面版不会报这个错，采集直接接上去用。
- **本机 MCP 跑的是独立副本**：`uv tool install` 装在 `~/.local/bin/tradingview-capture`，不是仓库目录。修复合并进 `main` 后运行 `uv tool upgrade tradingview-capture-mcp`，再重开会话才生效；只想试本地改动时，临时把注册的命令换成 `uv --directory <仓库路径> run tradingview-capture mcp`。
- **刚启动的桌面版第一批慢**：桌面版刚启动时布局和指标要从服务器载入、重算，网络慢时几分钟都算不完，这一批的品种可能报 `NOT_READY_TIMEOUT`（`unstable`、`status:`）。2026-11-19 实测：刚启动时 60 秒内没稳定，5 分钟后接上去采同一个品种 15 秒就绪。所以默认 `keep_open = true`，让它一直开着；不要为此加大所有批次的 `ready_timeout_sec`，也不要去改就绪判断。
- **全屏**：不影响采集，工具不点界面；只影响截图尺寸（PNG 等于窗口大小乘以屏幕像素比）。
- **采集进行中**：采集只动显示这个布局的那个标签页：逐个切换品种和周期，收尾切回原来的品种和周期（视图回到最新的 K 线）。用户可以照常看别的标签页；在那个标签页里切品种会和采集打架（工具会重切，最多 3 次）。同一个布局开在两个标签页里报 `LAYOUT_NOT_UNIQUE`。同一个桌面版上一次只跑一批，第二批报 `BATCH_LOCKED`（见下一条）。后台标签页也能采：工具启动的桌面版带了不放慢后台的开关；接上的若是旧版本工具启动的（没带这些开关），后台标签页里就绪会慢，请用户用 ⌘Q 退出后用启动器重开。活体测试（`TRADINGVIEW_CAPTURE_LIVE=1 uv run pytest -m live -q`）在桌面版关着或带端口开着时都能跑。
- **`BATCH_LOCKED`**：这个输出根目录下、或这个桌面版上已经有采集、`doctor` 或 `reopen-layout` 在跑（后一种的明细里是 `port`，用的是哪份配置、写到哪个输出目录都一样）。等它结束再调，或者直接读已有的批次。**不要另写一份配置、另指一个输出根目录去绕开它**：2026-12-31 两批采集这样同时切同一个标签页，之后那个标签页对任何换周期的请求都回答“不行”，日线以外的周期此后一直采不到。也不要去删锁文件：持有它的进程一退出锁就自动放开，删掉只会让下一批和还在跑的那一批撞上。明细是 `INTERNAL_ERROR`、说锁打不开的，是 `~/.config/tradingview-capture-mcp/locks/` 读不了也建不了（多半是沙箱或权限），请用户处理，工具不会在没有锁的情况下采集。
- **`RESOLUTION_REFUSED`**：图表对换周期明确回答“不行”，周期也确实没变；工具隔 2 秒重问，问满 4 次才报（明细里 `shown` 是图上仍显示的周期，`asks` 是问了几次）。报之前它再让图表换到一个所有品种都有的周期（周线；图上显示的或要采的就是周线时用日线或月线），结果写在明细的 `tabStuck` 里：连这个也换不了是 `true`，标签页卡住了；换得了是 `false`，是图上这个品种换不了要采的周期。先看清单：
  - `state` 为 `stopped`、一个品种都没采成（`tabStuck` 为 `true`）：那个标签页自己换不了周期了（它已经显示的那个周期照常能采）。请用户在 TradingView 里关掉那个标签页、重新打开布局（关掉之后可以用 `reopen-layout`），再对同一个 `output_dir` 调 `capture_retry`。这个状态记在那个标签页的页面里（3.5.1 的程序如此，是图表自己的“正在换周期”标记没有复位），换新标签页就没有了；不要去改页面脚本，也不要加大 `ready_timeout_sec`。新标签页里照样整批停下，就不是标签页卡住：排在最前面的品种连周线这样的周期也换不了，把它拿掉再采。
  - 批次照常结束、只有个别品种报它：`tabStuck` 为 `false` 的是图上这个品种的事，例如这个账户拿不到它的日内数据，换个周期采它，或者不采；`tabStuck` 为 `true` 的是已经有品种采成之后标签页才卡住，批次没有停（一次自己会过去的拒绝不该连累后面的品种），后面的品种若也都报它，照上一条处理。
  - 图表没有明确说“不行”而周期不对的，仍是 `NOT_READY_TIMEOUT`（`reason` 为 `resolution`），和以前一样。
- **`STUDY_MISSING`**：布局里找不到 `required_studies` 里的指标（按子串匹配指标名）。对照错误明细里的 `missing` 和 `found` 核对传入的名字，或请用户在 TradingView 里把指标加回布局；这不是页面脚本的问题，不要去改 `page/*.js`。
- **`STUDY_HIDDEN`**：要求的指标还在布局里，但图例上的眼睛被关掉了。隐藏的指标照样计算，数据会有、截图里却没有，所以工具当场停下。请用户在 TradingView 里把它重新显示，再调一次；不要把它从 `required_studies` 里去掉来绕过。
- **只保留当天的批次**：每天采集用完后（或新一天第一次采集前），先调 `output_prune` 看清单，再带 `apply=true` 调一次。它只把今天以前、本工具建的批次目录移到废纸篓，从不永久删除；空间要等用户清空废纸篓才释放，代理不要替用户清空，也不要用 `rm` 代替它。采集进行中会报 `BATCH_LOCKED`，等批次结束。系统没有 `/usr/bin/trash`（macOS 15 以前）时报 `TRASH_UNAVAILABLE`，什么都没动，请用户手动处理。
- **价格轴上的标签**：主图价格轴上的标签来自主图窗格里的曲线，以及别的窗格里 `forceOverlay` 为真的曲线；`display` 含价格轴位（4）且指标的 `showLabelsOnPriceScale` 为真才显示。标签显示的是 `lastValid`：线在过去某根 K 停了，轴上就一直挂着那根 K 的值。K 线组（`plotcandle`）只在轴上显示收盘那一个值。数值按指标的 `format` 印，`volume` 格式会显示成 83.42K 这种样子。
- **`notExported` 不为空**：图上有工具还读不了的东西（例如渐变填色的上下沿、折线）。按缺口处理，不要当作图上没有；需要时再开发导出。
- **就绪证据**：开盘时 `digestMovingAtRead` 有值是正常的；`unchangedAfterSwitch` 有值时，要对照截图确认表格不是上一个品种的；`resolvedSymbol` 的交易所名以 `_DL` / `_DLY` 结尾表示延迟行情。
- **图表显示的是数据源名**：账户没有某交易所自己的实时数据时，图表用别的数据源显示它，例如请求 `NASDAQ:AAPL`、图上是 `BATS:AAPL`。这不是切错品种：`identity.listedSymbol`（TradingView 的 `pro_name`）仍是 `NASDAQ:AAPL`，工具按它认定切换成功，`resolvedSymbol` 照实记 `BATS:AAPL`。上市名也对不上时才报 `SYMBOL_NOT_FOUND`。
- **`collapsedStudies` 不为空**：这些指标所在的窗格在布局里被收起（或别的窗格被最大化），截图里没有那个窗格，数据照常导出（`forceOverlay` 的曲线仍画在主图上）。有的布局故意收起某个窗格，这不算失败，工具也不会停；但要对照截图核对的指标出现在这里时，请用户在 TradingView 里把窗格拉开，再重采。各窗格的高度、收起与最大化状态在 `data.json` 的 `view.panes`。
- **`LAYOUT_NOT_FOUND`**：没有标签页显示这个布局。接上已经开着的桌面版时，多半是那个标签页崩溃了、被关了或换成了别的布局：请用户在某个标签页里重新打开它，或者用下一条的 `reopen-layout`。刚启动的桌面版要从 TradingView 的服务器载入布局，启动时网络断了就会停在这里（2026-10-26 网络不稳时出现过）；布局 ID 写错或不在这个账户也一样。看明细：`targetList` 为 `false` 是调试端口的标签页列表都没取到；`chartPages` 大于 0 是开着别的布局。网络恢复后对同一个 `output_dir` 调 `capture_retry`；不要去改页面脚本。
- **`reopen-layout`（布局的标签页没了）**：`tradingview-capture reopen-layout --layout <布局ID>` 在没有标签页显示这个布局时，从一个答得上话的图表标签页把它开到新标签页，等到恰好一个标签页显示它才成功返回；本来就开着时什么都不做（`state` 为 `alreadyOpen`）。`state` 为 `openedNotLoaded` 是标签页在了，但 60 秒后图表还没载入完：请用户看一眼那个标签页，也可以照常采一次。桌面版没在运行时先用 `tradingview-capture open` 打开它（或直接跑采集），等一分钟让标签页恢复：还在恢复时运行会多开一个。TradingView 窗口里正在看的标签页会被切走，用户可能正在看图，先说一声再运行。它不关任何标签页：原来那个若停在出错页上，重开成功后也要请用户自己关掉；留着的话，在出错页上点重试或重启 TradingView 之后，它会回到原来的地址（按 3.5.1 的程序，没有实测），同一个布局开在两个标签页里，采集就报 `LAYOUT_NOT_UNIQUE`。出错时先看明细的 `opened`：`LAYOUT_NOT_FOUND` 且 `opened` 为 `true`，是开过了但 60 秒后没有标签页显示它（网络断了、桌面版中途退出，或布局 ID 不对、不在这个账户），先请用户看一眼 TradingView，不要接着反复运行（每运行一次就多留下一个停在出错页的标签页）；`CHART_TAB_NOT_FOUND` 是没有一个图表标签页答得上话，请用户打开任意一个图表再试；`TV_NOT_RUNNING` 是桌面版没在运行（它不启动桌面版，照上面说的先打开）；`CDP_ERROR` 是桌面版开着、但还没开标签页就读不到标签页列表，什么都没开，稍后再试；`BATCH_LOCKED` 是采集正在进行，等它结束；`TV_INTERNALS_CHANGED` 是布局出现在了原来的标签页里、没有新开：告诉用户那个标签页被换掉了，除非刚好是用户自己换的，这个版本的桌面版上别再用它。
- **`history_from`（载入历史）**：日期按 UTC 当天 00:00 算。结果看每个品种的 `history`：`firstBarTime` 和 `barsCount` 与 `chart.csv` 一致；`reached` 为 `false` 而 `endOfData` 有值（`limit`：TradingView 对这个账户、这个周期只给到这里；`end`：数据本来就从这里开始）不是失败，那就是 TradingView 能给的全部，照实告诉用户起点。载入和指标重算没在 `ready_timeout_sec` 内完成时，该品种报 `NOT_READY_TIMEOUT`（`detail.reason` 为 `history`；卡在指标重算时 `detail.studyReason` 写明哪个条件没满足）。`capture_retry` 沿用原批次的参数（同一个 `history_from` 和 `ready_timeout_sec`），只能补上偶发的慢；每次都超时，就把失败的品种用更大的 `ready_timeout_sec` 另开一批。不要为了拿历史去改页面脚本、拖动图表或调 TradingView 的"跳转到日期"：后者会移动视图、改缩放，截图就不是平常那一屏了。
- **改 MCP 使用说明或报错正文**：Claude Code 只把一个服务的使用说明显示到第 4,096 个字符（2027-01-02 实测，别的客户端的上限没有查过）。`mcp_server.INSTRUCTIONS` 里代理要照着做的规则都排在这之前，源码里有一行注释标出分界；新加的规则写在分界之前，字段释义写在分界之后或工具描述里，加完跑 `tests/test_mcp_server.py`（它核对规则的位置、分界的位置和全文只有 ASCII 字符）。调用方碰到就得知道怎么办的事（被锁挡住、标签页卡住），同时写进报错正文，不要只写在使用说明里。
- **`INVALID_ARGUMENT` 带 `unknown`**：传了工具不接受的参数名（多半是拼错，例如 `time_frame`）。按明细里的 `allowed` 改名再调；这个检查在 `mcp_server.py` 的 `_StrictServer.call_tool`，不要为了让旧调用通过而放宽它。
- **单元测试全过、真实桌面版却报 `TV_INTERNALS_CHANGED`**：多半是 `tests/js/fake_tv.mjs` 没模拟到真实结构。先用 `doctor` 找到失效项，再用本机临时脚本读出相关对象的结构（只读类型、键名和数量，不读内容；脚本不提交，工具运行时仍只执行随版本固定的页面脚本），把假数据改成真实结构、看测试失败，再修页面脚本。2026-10-14 的 `studies.primitives` 误判就是这样：真实图表上，指标没画标签、线或框时，那里是一个空表，而假数据没有模拟。

## 桌面版升级后的修复流程

桌面版不锁版本。自检失败时工具报 `TV_INTERNALS_CHANGED` 并停止，不会自动退回截图读图。Claude / Codex 可以按下面五步修：

1. 运行 `uv run tradingview-capture doctor --layout <布局ID>`（或 MCP `diagnose`），拿到失效的检查项和附近的字段结构；报告里没有图表内容。
2. 在分支上修改 `src/tradingview_capture_mcp/page/*.js`，先在 `tests/js/` 补一个能复现结构变化的用例（用编造的数据），看它失败，再修到通过。
3. 跑全部验证命令，再用一个品种做活体自检。
4. 按"提交与合并"合并，发版并在 `CHANGELOG.md` 记下对应的桌面版版本；本机运行 `uv tool upgrade tradingview-capture-mcp` 更新 MCP 用的副本。
5. 新版本的第一批会在 manifest 里标 `desktopVersionChanged`，提醒调用方逐项核对。

修复只改"怎么读"，不改输出格式；确实要改输出格式时升主版本号并在 PR 里写明。

## 禁止事项

- 禁止把真实布局 ID、TradingView 用户名、私有指标名、真实表格内容、真实截图、本机绝对路径、IP 地址、令牌写进代码、测试、文档、提交信息、issue 或 PR。维护者的私有词清单放在 `~/.config/tradingview-capture-mcp/private-terms.txt`，由提交前钩子和 `scripts/check-private-content.sh` 检查。
- 禁止新增上传、提交或调用外部业务接口的功能；这超出本项目的职责。
- 禁止为了让测试通过而放宽端口、进程、文件权限或私有内容检查。
- 禁止在 `diagnose` 或日志里输出表格原文、标签文字或截图。
