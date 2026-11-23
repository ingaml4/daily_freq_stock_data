# 连板追踪

登录个人站 `/limit-board` 选择交易日。页面及收盘快报、17:16 复盘共用 `GET /api/limit-board?date=YYYY-MM-DD`，认证沿用站点 Cookie/Basic。没有对应归档返回 `status=waiting`、空名单和 `awaiting_published_archive`，不会用最近一天替代请求日期。省略日期读取最新归档；接口只读取 JSON 文件，不扫描行情库。

## 数据文件和更新

- `data/limit-board/YYYY-MM-DD.json`：页面与复盘的同一份结构化归档。
- `data/limit-board-source/YYYY-MM-DD.json`：同日收盘原始来源清单，包含抓取时间、URL、规范化摘要、原始文件摘要与两个池的完整响应。
- `data/limit-board-source/YYYY-MM-DD-sealed.json`、`YYYY-MM-DD-broken.json`：原始 HTTP 响应字节。

`emscan-limit-board.timer` 在北京时间工作日 15:10 和 17:05 运行，程序再核对现有缓存交易所日历。成功冻结的池复跑时不重复拉取，仅补失败的池。概念成分通过既有麦蕊批量同步和按周缓存复用，定时刷新 `chgn` 热门概念，读取时也可利用已有可信 `gn`。现有 `emscan run` 完成后，如存在当日源归档，再刷新同日研究报告的标签和本地历史校验；不改变 A/B/C 或已有收盘任务的成功条件。

```sh
# 当日收盘采集并生成；拒绝盘中或历史接口回填
python3 -m emscan.limit_board_source --date 2026-11-23 --collect --refresh-themes
# 只用已冻结来源与现有库重建，不联网
python3 -m emscan.limit_board_source --date 2026-11-23
```

安装独立任务使用仓库 `deploy/emscan-limit-board.service` 和 `.timer`，路径沿用现有 `/home/admin/daily_freq_stock_data`、`/bin/python3` 和 `/etc/emscan/emscan.env`。新增服务不替换现有日更或采集服务。停用可执行 `systemctl disable --now emscan-limit-board.timer`，已有归档仍可读。

## 口径

主来源为东财 `getTopicZTPool` 收盘封板池和 `getTopicZBPool` 触板未封池。只接受同日 15:00 后实际接收、日期一致、总数等于实际行数、代码无重复且摘要一致的响应。历史请求中的 `qdate` 不能单独证明请求日期，因此历史只读当日已冻结原档。收盘封板与触板未封分开；同股出现在两个池时不采信该炸板池。

`coverage.complete` 仅表示所述来源范围的名单完整，不等于全部 A 股。原始池数量、个人权限排除数、未支持市场排除数分别保存。默认个人样本排除 SH688/SH689，北交所和 ST 的完整市场覆盖未核验。源池中的股票保留供应商封板认定；本地规则不会用普通 10% 阈值替代 ST、新股或特殊交易制度。

逐股 `source_streak` 是东财 `lbc`，`streak_method=source_reported`；`verified_streak` 是独立使用未复权日线、参考昨收和缓存交易所日历的本地复核。周末节假日不打断，缺交易日数据不跳过，断板后重新累计。无足够历史时本地复核为空，不能据此推定首板。源数与本地完整证据冲突会列缺口。没有源池时，只发布既有价格制度规则能确认的日线样本并标明部分覆盖。

题材仅使用 `gn/chgn` 的可追溯概念成分；`hybk` 和 `sw/sw2` 行业不能替代概念。同名概念合并来源，同一证券同题材只算一次；多题材分别计数，合计可超过股票数。未归因股票单列。每个题材给封板数、首板数、二板以上数、最高板、锚点及解释：至少两只首板和两只接力是“首板与接力共振”；多只首板而无接力是“仅首板扩散”；高标但接力/首板稀少是“高标独强”。这是封板样本结构，不等同于题材全部成分上涨。上日必须有同源完整名单，才报告晋级与掉队。

## JSON 消费契约 v1.0

“收盘后快照封单额”逐股读取同一封板响应的 `fund`，保存为 `seal_amount_yuan`，有限且非负才使用，缺失保留 null；`seal_amount_observed_at` 为实际观察时间。它是涨停价买单队列金额，不是全天成交额，不推定精确 15:00 时点，也不能用它证明队列持续稳定。题材 `seal_amount_yuan` 只有全部已知才是完整合计；`seal_amount_known_yuan`、`seal_amount_known_count`、`seal_amount_missing_count` 表达已知部分，`highest_seal_anchor` 为已知封单额最高股票。金额只是补充依据，不替代首板与接力结构。

市场属性“小盘、中盘、大盘、超大盘、融资融券、基金重仓、QFII持股、社保重仓、陆股通活跃、MSCI中国、沪股通、深股通、昨日涨停、证金汇金、预盈预增、低价”不计入题材排行，原始归属及来源保留在逐股 `non_theme_attributes`，`mappings` 记录实际排除标签。“融资租赁”等业务题材不因包含融资二字被排除。页面可按全部封板或二板及以上排序，封单金额仍注明是全部封板的合计。

关键字段：`date`、`generated_at`、`status`、`publication_ready`、`coverage`、`counts`、`ladders`、`unknown_streak`、`touched_not_sealed`、`themes`、`previous`、`mappings`、`gaps`、`notes`。

`ladders` 从 1 到最高板保留空档，每项 `{height,count,stocks}`。股票有 `{secid,symbol,code,name,xueqiu_url,themes,streak,source_streak,verified_streak,streak_method,reason}`。`themes` 按封板数量排序，每项含 `{name,count,first_board,relay,unknown_streak,highest_board,anchors,strength,sources,previous}`。概念来源保存类别、节点代码、源名称和观察日期。读取统计前先核对 `date`、`publication_ready` 与 `coverage.market_scope`；`broken_pool_verified=false` 表示触板证据不足，不能把空列表当作零炸板。`previous.status != verified` 时不报告晋级/掉队数。

验证：`pytest tests/test_limit_board.py tests/test_limit_board_source.py tests/test_web.py`，以及 `pnpm --dir frontend build`。测试包括周末连续、缺历史、空梯队、权限排除、20% 制度、ST 未知、来源日期/SHA/总数/重复校验、两池冲突、概念去重、上日对比、源冻结和失败重试、HTTP 认证与显式日期。

## 2026-11-23 真实收盘验收

同日东财封板原池 146，个人权限排除 SH688 共 8，另有未支持市场 1，个人名单 137：首板 121、二板 13、三板 1、四板 0、五板 2。触板未封原池 24，个人范围 22。概念采用已完整取得的 698 个热门概念节点（79,661 条归属）；普通概念目录有 35 节点 HTTP 4xx，未冒充完整发布。

机器人概念 57 只（首板 54、二板以上 3，最高三板），封单已知合计 3,837,430,230 元。真视通、盛剑科技源连板均为五板，封单额分别 46,752,912、32,572,147 元；中京电子三板、102,269,830 元。金额源响应收到时间为 17:06:04.958945 +08:00。

该日返回 `publication_ready=true`，但 `status=degraded`、`coverage.complete=false`，因为来源包含未支持市场且不声称全 A 股覆盖。没有可信 11/20 原档，不计算晋级和掉队；请求 11/20 返回 waiting，不返回 11/23 结果。连板数采用来源报告，本地缺历史时 `verified_streak=null`。
