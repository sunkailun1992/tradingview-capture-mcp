# 把布局重新开到一个新标签页：reopen-layout（0.6.0）

## English summary

A capture needs one tab that shows the caller's layout. When that tab crashes or is closed, every capture waits 60 seconds and fails with `LAYOUT_NOT_FOUND` until someone opens the layout again. `tradingview-capture reopen-layout --layout <id>` does that one step: when no tab shows the layout, it has a chart tab that still answers open the layout in a new tab, once, and waits until exactly one tab shows it. It navigates, reloads and closes no tab, never starts TradingView Desktop, holds the batch lock throughout, and reports only a state or error code, two tab counts, whether it opened a tab, and the seconds it took. It is a command-line command only: the fewer ways to change the user's window, the better.

## 背景

- 采集只在显示那个布局的标签页里进行。标签页的页面进程崩溃后，桌面版把它换成自己的出错页，布局就从标签页列表里消失；没有人发现时，定时采集会一批接一批地报 `LAYOUT_NOT_FOUND`。
- 0.5.0 时认为桌面版的标签页只能点界面打开，超出本工具允许的动作。后来查明不用点界面：图表页面里打开一个本站链接，桌面版就在同一个窗口里新建标签页载入它，原来的标签页不变。

## 决定

| 当时 | 做法 |
|---|---|
| 布局 ID 形状不对 | 碰桌面版之前就报 `INVALID_ARGUMENT` |
| 采集正在进行（批次锁被占着） | `BATCH_LOCKED`，什么都不做 |
| 桌面版没在运行 | `TV_NOT_RUNNING`（新固定码），不启动它；没带端口、端口被占、端口不在本机回环上照旧报 `TV_ALREADY_RUNNING`、`PORT_IN_USE`、`CDP_NOT_LOCAL` |
| 桌面版开着，但还没开标签页就读不出标签页列表 | `CDP_ERROR`，什么都不开 |
| 布局开在 1 个标签页 | 什么都不做，`state` 为 `alreadyOpen` |
| 开在 2 个以上，不管是一开始就这样还是开过之后 | `LAYOUT_NOT_UNIQUE`，不替用户关任何一个 |
| 一个都没有，有图表标签页答得上话 | 从它那里开一次，等到恰好 1 个、图表也载入了，`state` 为 `opened`；60 秒后恰好 1 个但还没载入完，`state` 为 `openedNotLoaded` |
| 一个都没有，图表标签页也都答不上话 | `CHART_TAB_NOT_FOUND`（新固定码），什么都不开 |
| 开过了，60 秒后没有标签页显示它，或那时标签页列表读不出（说明文字分得开） | `LAYOUT_NOT_FOUND`，`opened` 为 `true` |
| 布局出现在借用的那个标签页里 | `TV_INTERNALS_CHANGED`，`opened` 为 `true` |

- **“开在几个标签页”用采集那一套判断**（`cdp.layout_pages`），两边数出来的一定一样。
- **先问再借**：列表里的标签页可能已经卡住。逐个限时执行只读的 `alive.js`，答得出图表接口的才借用。每个最多约 15 秒，问到有一个答得上为止；不设总时限，否则前面卡住两个，后面活着的就轮不到。
- **动手前再读一次列表**：问的这段时间里用户可能已经自己打开了布局。
- **只开一次**：连不上那个标签页，或页面明确回答没有开，才换下一个；回答丢了按“开过”处理，只看标签页列表，绝不再发第二次。
- **地址出现不等于载入了**：新标签页先以布局的地址列出来，网络断了或布局不在这个账户时，随后会换成出错页。所以要等它答得出图表和品种，再数一遍仍恰好 1 个，才报 `opened`。服务器回 5xx、限流或验证页时桌面版不换出错页，那个标签页一直留着布局的地址；等满 60 秒时恰好 1 个但答不出图表，就报 `openedNotLoaded`，不说已经载入。
- **“没在运行”不与“列表读不出”共用一个码**：调用方只认固定码，不读说明文字。前者要请用户先打开桌面版，后者稍后再试，是两句不同的话。采集遇到没在运行时自己启动桌面版，所以以前没有这个码。
- **不带私有内容**：结果和错误只有固定码、固定的说明文字、两个个数、有没有开过和秒数。

## 怎么开标签页

- 页面脚本 `open_layout.js` 只有一处 `window.open`，网址是所在页面的站点加 `/chart/<布局ID>/`，参数只有布局 ID。执行时带 `userGesture`：不带的话，浏览器内核可能当成弹窗拦下。
- 依据是只读桌面版 3.5.1 的程序包（没有连接、没有启动）：本站链接按导航规则开成新标签页并成为当前标签页，交易面板与聊天的地址才开成弹窗，外站链接交给系统浏览器。页面拿不到新窗口的引用，所以脚本的回答只说明请求发出了，结果看标签页列表。
- 浏览器级的 `Target.createTarget` 如果可用，就不用执行页面脚本，更好。但它在 3.4.1（2026-11-19）和 3.5.1（2026-12-27、2026-12-28）上都返回 `Not supported`，所以没有换。
- 2026-12-28 在桌面版 3.5.1 上做过活体检查，结果见 `CHANGELOG.md` 0.6.0 的“验证范围”。

## 不做的

- 不加成 MCP 工具，采集报 `LAYOUT_NOT_FOUND` 时也不自动去开。要不要开、多久能再开一次由调用方决定。
- 不关、不刷新崩溃的标签页，不点出错页上的重试，不改布局。
- 不在这个命令里启动桌面版：刚启动时标签页还在恢复，这时开会多出一个。

## 风险

- 用户正在看图时会被切走；文档写明，调用方要先说一声。按程序包里的写法，新标签页会成为当前标签页。活体检查时原来在看的那个确实不再可见，新标签页自己的页面在报 `opened` 那一刻也还报不可见，所以文档只写“正在看的会被切走”，不说新标签页就是当前的那一个。
- 停在出错页上的标签页（崩溃、载入失败、找不到页面）记着原来的地址。按程序包里的写法（没有实测），在崩溃或载入失败的出错页上点重试，会把它们全部恢复到原来的地址；桌面版保存的标签页状态里写的也是原来的地址，重启后会照它恢复。两种情况下布局原来那个都与新开的重复，采集随后报 `LAYOUT_NOT_UNIQUE`。没有找到联网后自动恢复的写法。文档请用户在重开之后关掉它。
- 断网时旧的图表标签页照样答得上话，每运行一次就多留下一个停在出错页的标签页。频率由调用方管，文档写明报 `LAYOUT_NOT_FOUND` 后先看一眼再说。
- 页面卡住，或页面进程不是崩溃而是被系统结束时（3.5.1 只给 `crashed`、`oom` 两种原因换出错页），它仍以布局的地址列着，这个命令会说本来就开着；采集会因为等不到图表接口报 `TV_INTERNALS_CHANGED`。
- 桌面版升级后可能改变本站链接的开法。不再新开标签页的话，等满 60 秒报 `LAYOUT_NOT_FOUND`；改成在原来的标签页里载入的话，报 `TV_INTERNALS_CHANGED`。两种都不说成功，但第二种情况下原来的图表已经被换掉了。用户刚好在这时自己把借用的标签页换成这个布局，也会报后一种，说明文字里写了这个例外。
