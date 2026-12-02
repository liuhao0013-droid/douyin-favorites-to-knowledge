# 指定收藏夹同步（本 fork 的改造说明）

本仓库基于上游 `tars1230/douyin-favorites-to-knowledge` v2.3.6 修改，**原 LICENSE 与版权声明完整保留**（MIT License, Copyright (c) 2026 Cheng Chen (tars1230)）。本文件说明本 fork 相比上游新增的能力与用法。

## 新增能力一览

| 文件 | 改动 |
|---|---|
| `src/douyin_favorites_knowledge/browser_collector.py` | 新增 `collects/list/` 与 `collects/video/list/` 两个端点；`BrowserCollector`、`_collect`、`collect_browser_favorites` 串入 `folder_id` / `folder_ids`（支持多夹一次批量）；`fetch_page` 在指定 folder_id 时切到 **GET + `collects_id`**；`list_folders()` 返回**名称 + 视频数（`total_number`）+ folder_id**；**风控加固**：launch args 压制自动化特征（`--disable-blink-features=AutomationControlled` + 去掉 `--enable-automation`）、页面级风控检测（滑块/验证页特征，HTTP 200 也可能被拦，命中即终止会话不重试）、分页间/条间随机延迟带硬下限、已入库条目跳过 play_url 刷新（账本前置过滤，`--force-refresh` 显式全量） |
| `src/douyin_favorites_knowledge/cli.py` | `sync`/`daily` 新增节奏参数（`--page-delay-min/max` 默认 2-6s、`--item-delay-min/max` 默认 1-3s、`--force-refresh`）；已入库条目读账本跳过 detail 请求 |
| `src/douyin_favorites_knowledge/workflow.py` | **命名改造**：新增 `note_filename()`（日期_作者_标题，不含 aweme_id）、`resolve_note_path()`（账本 `note_name` → frontmatter 扫描兜底）、`allocate_note_names()`（重名 -2）；`promote` 落盘写可读名并把 name 存进账本；`_note_path` 走寻址链。**删研判**：删 `ANALYSIS_FIELDS`、`_analysis()`、`normalize_item` 的 analysis、`render_note` 的 `## 要点`/`## 研判` 段、review schema 的 analysis 可选字段 |
| `src/douyin_favorites_knowledge/cli.py` | 新增 `list-folders`、`setup-folders` 子命令；`sync`、`daily`、`scan` 新增 `--folder-id`；未传时按配置 `sync_folders`（引导勾选的夹）同步；B 方案回填改用 `resolve_note_path` |
| `src/douyin_favorites_knowledge/config.py` | Config 新增 `sync_folders: tuple[str, ...]`（选中的 folder_id，仅存本机配置）；`load_config` 允许并校验该字段 |
| `src/douyin_favorites_knowledge/summary_provider.py` | **新增**：OpenAI 兼容接口的摘要生成器（`analyze-auto` 用），走 `/v1/chat/completions`，默认硅基流动免费模型 |
| `src/douyin_favorites_knowledge/xhs_collector.py` | **新增**：小红书收藏专辑采集器（独立 profile / 登录态）；`list_boards()` 扫描专辑、`board_notes()` 优先读 SSR `boardFeedsMap`（回退 DOM/接口）、`note_detail()` 经 `discovery/item` 直达后从 `__INITIAL_STATE__` 抽正文与视频流；页面级风控检测 + 分批限速 + 前置账本过滤。专辑名不写死 |
| `src/douyin_favorites_knowledge/workflow.py` | `AWEME_ID` 正则兼容小红书 24 位十六进制 note_id；新增 `platform`（douyin/xhs）字段，`source` 改为收藏夹/专辑的可读名称；账本 key 改为 `platform:aweme_id`；`source_url` 按 platform 生成（`xiaohongshu.com/explore/`） |
| `src/douyin_favorites_knowledge/config.py` / `cli.py` | 新增 `default_xhs_config_path()`（独立配置）；新增 `xhs-setup`/`xhs-login`/`xhs-list-boards`/`xhs-setup-boards`/`xhs-sync` 命令，复用同一套入库/摘要流程；配置新增 `sync_folder_names`（folder_id→名称，用于 source 字段） |

### 字段语义与账本 key

笔记 frontmatter 有两个来源字段，**不要混用**：

| 字段 | 取值 | 说明 |
|---|---|---|
| `platform` | `douyin` / `xhs` | 平台身份，**参与账本 key**，稳定不变 |
| `source` | 收藏夹/专辑的可读名称（如「灵感」「待读」） | 展示用，**不进账本 key**，收藏夹改名不会导致重复同步 |

账本 key = `platform:aweme_id`。旧版把平台/采集模式混在 `source`（collection/like/xhs）里，key 为 `source:aweme_id`；升级后保留旧 key 与 `SCHEMA_MIGRATED_V2` 标记兼容，首次同步自动识别为已入库，不会重复写入。小红书笔记的 `author` 从详情页 `.username` 抽取。小红书用独立账本与目录，与抖音互不干扰。

## 小红书收藏专辑同步

抖音之外的第二数据源。**专辑名不写死**，流程与抖音一致：扫描 → 勾选 → 同步。配置、账本、登录态、笔记目录全部独立。

**文件落点由你在 setup 时自己指定**：`xhs-setup` 会提示你输入笔记目录（非交互脚本请传 `--knowledge-dir`）。仓库不预置、不硬编码任何个人或默认知识库路径，`~/XHS Knowledge` 只是交互提示里的参考默认值，回车才采纳。

```bash
douyin-favorites-knowledge xhs-setup            # 交互提示你指定笔记目录（独立配置/账本）
douyin-favorites-knowledge xhs-login                                     # 扫码登录（独立 profile）
douyin-favorites-knowledge xhs-list-boards                               # 列出全部专辑（名字+条数+board_id）
douyin-favorites-knowledge xhs-setup-boards --select <board_id>          # 勾选；不带则交互
douyin-favorites-knowledge xhs-sync                                      # 采集→转录→入库→摘要
```

- 专辑列表来自 `v1/board/user` 兜底；专辑内笔记优先读页面 SSR `__INITIAL_STATE__.board.boardFeedsMap`（每条自带 noteId + xsecToken，滚动加载补全），回退 DOM 链接；详情页导航用 `discovery/item/<note_id>?xsec_token=`（webshare 来源）直达，正文三路 fallback 读 `__INITIAL_STATE__`（noteData → noteDetailMap → currentNoteId），再兜底 DOM 选择器。**零点击**：只做真实页面导航，不合成事件。
- **节奏与风控纪律**（详见 `docs/xhs-collection-redesign.md`）：条间 40-70s 随机、每 10 条批间长停 120-240s（`--note-delay-min/max`、`--batch-size`、`--batch-delay-min/max` 可调，条间下限硬约束 30s）；单会话默认上限 50 条（`--max-items` 覆盖）；**已入库笔记前置跳过**（读账本，`--force-refresh` 显式全量复核）；页面级风控拦截（HTTP 200 也可能被拦）命中即终止本轮，不退避不重试。
- 小红书 Web API 带动态签名（`x-s`/`x-t`），由页面自身 JS 生成。本采集器只在浏览器上下文读已登录会话与渲染结果，**不逆向、不硬编码签名算法**；登录态失效重跑 `xhs-login`。
- 图文笔记跳过语音转录（只存正文），视频笔记走 SenseVoice 并生成摘要；转录 emoji 保持平台原样。
- 环境变量：`XHS_FAVORITES_CONFIG`（覆盖独立配置路径）、`XHS_FAVORITES_PROFILE_DIR`（覆盖独立 profile 路径）；转录仍共用 `SILICONFLOW_API_KEY`。

## 首次使用引导流程

第一次扫码登录后，请先做这一步，**不要直接同步**——这样你只会把真正想要的收藏夹同步进来，而不是整个账号：

1. 列出当前账号**所有**收藏夹：名称 + 每个夹内视频数量（`list-folders`，字段 `total_number`）；
2. 从中勾选要同步哪些夹（可多选）：`setup-folders`（交互选择，或 `--select id1,id2` 非交互）；
3. 选中的 folder_id 存进**本机配置** `sync_folders`，之后 `sync`/`daily`/`scan` 不带 `--folder-id` 时按这个列表同步。

`folder_id` 和收藏夹名属于你的个人数据，只存本机 config.json，**请勿硬编码进仓库或提交**；`--folder-id` 可临时覆盖配置。

笔记目录同样在首次 `setup` 时由你交互指定（非交互用 `setup --knowledge-dir <目录>`）；仓库不预置任何个人或默认知识库路径。

## 用法

```bash
# 1. 登录抖音（需本人扫码，只在首次或登录过期时做）
douyin-favorites-knowledge login

# 2. 列出当前账号的收藏夹（名称 + 视频数 + folder_id）
douyin-favorites-knowledge list-folders

# 3. 首次引导：勾选要同步的收藏夹，写入本机配置（交互或 --select）
douyin-favorites-knowledge setup-folders
douyin-favorites-knowledge setup-folders --select <folder_id1>,<folder_id2>

# 4. 同步（不带 --folder-id 时按配置里选中的夹；带则临时覆盖）
douyin-favorites-knowledge sync

# 也可以先预览、再审核入库
douyin-favorites-knowledge scan --review review.json
douyin-favorites-knowledge review --review review.json --approve-all --approval approval.json
douyin-favorites-knowledge promote --review review.json --approval approval.json
```

知识库输出目录在 `setup` 时由你自己指定（默认建议一个本地 Markdown 目录）。

### 笔记命名

格式：`YYYY-MM-DD_作者_标题.md`（时间取 `observed_at` 采集日期；作者为空省略；标题清洗非法字符、换行折叠、截 60 字；重名加 `-2`）。**aweme_id 不进文件名**，寻址走两条：

1. 账本 `promotions.note_name` 按 `platform:aweme_id` 查落盘名（主路径，标题改了也不改名）；
2. 账本丢失时扫 `knowledge_dir/*.md` 读 frontmatter 的 `aweme_id/platform`（及旧 `source`）建兜底索引。

已有旧命名笔记可迁移：重命名 + 账本 `note_name` 更新，**hash 不重算**（文件名不进 hash）。迁移前建议备份账本 `ledger.sqlite3`。

### 研判字段删除

上游原生的 6 个 analysis 字段（`content_summary`/`value_judgment`/`deep_analysis`/`extensions`/`action_items`/`related_knowledge`）在本 fork 删除——它们是空壳（仓库无 prompt、无内置模型调用）。笔记只放**待处理的原始材料 + 转录**；把内容拆解成原子、沉淀进知识库是另一条流程。config/cli 的 analysis **adapter 阶段配置**保留（通用框架，供未来 agent 入口复用），只是不再渲染进笔记。

## 摘要（三入口，互不依赖）

摘要是**纯展示**的一段话（这篇讲什么），只写在笔记 H1 下方的 `## 摘要` 段，不进 frontmatter / content hash / 账本 / review。

### 入口一：`sync` 内置（默认开）

一条命令跑完整链路：**采集 → 转录 → review/promote 入库 → 对新入库笔记生成摘要并写回**。摘要环节放在 promote **之后**，原因：review 的 `validate_review` 严格校验 `note == render_note(item)` 且字段白名单固定，摘要塞进 item 会让入库校验失败；放在入库后写回则 frontmatter/content hash/账本/review 全部零改动。

```bash
douyin-favorites-knowledge sync               # 入库后自动生成摘要（默认开）
douyin-favorites-knowledge sync --no-summary   # 跳过摘要，只入库
```

- 只对**本次新入库**的条目生成（已有笔记的摘要不动，也不会重新调 API）；`--dry-run` 不生成。
- 缺 key 或 API 失败按条隔离：`sync` 仍返回 `committed`，笔记照常入库，结果里带 `summary_errors` / `summary_error_details` / `summary_skip_reason`，不会回滚。

### 入口二：agent 直用（零 API key）

```bash
# 1) 列出待分析的笔记（含转录正文），任何 agent 读它即可生成摘要
douyin-favorites-knowledge analyze-pending
# 已带摘要的默认隐藏；--include-summarized 可全列

# 2) 把摘要幂等写入笔记 H1 下方的 ## 摘要 段
douyin-favorites-knowledge analyze-apply --aweme-id <ID> --summary "这段讲什么……"
# 或 --note <笔记路径> / --summary-file <文件>；--dry-run 只预览
```

关键设计：先剥离已有 `## 摘要` 段再重建，重复 apply 字节一致（`unchanged`）；再次 apply 用新文本直接替换旧摘要；`_saved_voice_transcript_fields` 从 `### 转录` 抠转录，摘要在其上方不影响解析。

### 入口三：API 自动摘要 `analyze-auto`

```bash
# 用 OpenAI 兼容接口自动生成摘要（默认硅基流动 Qwen/Qwen3-8B 免费模型）
douyin-favorites-knowledge analyze-auto
# 只处理指定条 / 覆盖已有摘要 / 只预览不写：
douyin-favorites-knowledge analyze-auto --aweme-id <ID> --force --dry-run
# 换模型或端点：--model <模型名> --endpoint <chat/completions 地址>
# 前置：环境变量 SILICONFLOW_API_KEY（与转录共用同一把 key）
```

模型输出经 `<think>` 剥离 + `assert_safe_value` 双重过滤；转录默认最多送 16000 字符（超出截断并在结果里标 `truncated:true`）。API key 只走环境变量，不写进配置或笔记，错误信息经 `safe_error_message` 脱敏。单条 API 失败被隔离成 `status:error`，不中断其它条目、不写坏笔记。

## 转录错别字校对（免费双模型共识）

转录完成后、写摘要之前，可对 ASR 错字做一轮**零成本**校对。原理：两个长期免费的模型（`deepseek-ai/DeepSeek-R1-0528-Qwen3-8B` + `XingChenAGI/Xing4.0-29B`）各自只输出一份「错误清单」，**只有两边都报的才自动应用**；单方建议只写进笔记的 `### 校对建议` 区块供人工确认，绝不自动改正文。模型不重写全文，所以口头禅、emoji、语气、分段不会被误删。

```bash
# 对已入库笔记跑校对（默认会重跑已校对条目补漏；已修的错字因锚消失自动跳过）
douyin-favorites-knowledge proofread
douyin-favorites-knowledge proofread --dry-run              # 只打印计划
douyin-favorites-knowledge proofread --aweme-id <ID>         # 只处理一条
douyin-favorites-knowledge proofread --skip-done             # 跳过已校对条目
# 小红书独立账本用 --config 指向其配置文件：
douyin-favorites-knowledge proofread --config <XHS_CONFIG>
```

- 前置：环境变量 `SILICONFLOW_API_KEY`（与转录/摘要共用同一把 key）；两个校对模型长期免费，不产生费用。
- `sync` 对新采集的条目会自动跑校对；失败不会阻断入库，会在结果里列 `pending`，提示手动跑 `proofread` 补漏。
- 校对结果只改转录正文与 `transcript_source`（加 `+free_consensus` 后缀），并同步重写账本 hash；`### 校对建议` 区块是**纯展示**，不进 hash。
- 重跑是幂等的：两模型输出有随机性，多跑几轮能抓到前一轮漏掉的错字。
- 不想要这功能：配置里写 `"proofreading": {"enabled": false, "provider": "none"}`（`light` 模式默认强制关闭）。
- 想换更强的校对模型：设环境变量 `SILICONFLOW_FREE_PROOFREAD_MODELS`，两个逗号分隔的 OpenAI 兼容模型 id（如硅基流动账号里可用的付费模型）。默认那两个长期免费；换用收费模型前先到[价格页](https://siliconflow.cn/pricing)确认单价，费用自理。共识规则不变，仍然是两个模型都报才自动改。

### 人工采纳建议后的账本对齐 `rehash`

如果你照 `### 校对建议` 手动改了笔记里的转录或正文，笔记内容和账本 hash 就会不一致，下一次 `sync` 会判定 `promoted item changed` 并停在这条。用 `rehash` 对齐：

```bash
douyin-favorites-knowledge rehash                          # 默认只预览漂移清单，不写
douyin-favorites-knowledge rehash --aweme-id <ID>           # 只看指定条目
douyin-favorites-knowledge rehash --aweme-id <ID> --apply   # 确认无误后写回账本
douyin-favorites-knowledge rehash --config <XHS_CONFIG>     # 小红书独立账本
```

确认过的术语写进账本旁的 `canonical_terms.json`（自动回流，不进版本库），下次校对不再当「词典外写法」标记。

## 接口适配说明（供排查同步失败）

上游字段映射是照公开端点清单写的，与抖音真实接口有出入。本 fork 按实际抓包修正：

| 位置 | 上游（公开清单） | 本 fork（实测修正） |
|---|---|---|
| `list_folders()` 响应字段 | `data.folders/collects/...`，id 取 `id/folder_id/...` | **`data.collects_list`**，id 取 **`collects_id_str`**（`collects_id` 是大整数，JS 会丢精度，必须用 `_str` 版）；名称 `collects_name` |
| `fetch_page()` 指定夹 | POST + `folder_id` 参数 | **GET + `collects_id` 参数**（POST 可能被风控 403） |
| 请求时机 | `navigate()` 后立即 fetch | **需等约 3 秒**让页面脚本建立签名上下文；`list_folders()` 和 `_collect()` 都已加 `wait_for_timeout(3000)` |

抖音私有接口随时可能变更，上游作者无义务跟进修复；如遇 403，请按上述三点先自查。

### 反复同步报 `promoted item changed` 的根因

`play_url`/`play_urls`（CDN 临时地址）**不进 hash**——`workflow.py::normalize_item` 是白名单构造，该字段在入库前就被丢弃。真正导致 hash 变化的是**转录结果非确定性**：语音识别模型对同一段音频两次输出可能不同（个别字词和字数差异），从而让 hash 不一致。本 fork 用 B 方案修复：`cli.py` 的 `_saved_voice_transcript_fields()` 与 `_apply_stages_skipping_promoted()` 在采集后按 `platform:aweme_id` 查账本（兼容旧 `source:aweme_id`），**已入库条目从已存笔记回填 transcript/transcript_source/transcript_status，不再调转录 API**；只有新条目才转录。回填只动转录三字段，标题/描述/作者保持采集值——描述真变时拒绝回填，drift 检测仍生效。

## 测试

`synctest` 相关测试覆盖：摘要写入幂等/替换/frontmatter 与 hash 不变/B 方案回填解析、sync 内置摘要的自动写入与 `--no-summary` 开关、API 失败不回滚、dry-run 不生成（API 调用全部 mock，不烧额度）。Windows 上 `tearDown` 清理 sqlite 临时文件可能出现 `WinError 32` 的清理噪音，与断言无关。

## 隐私与安全（上传/分享前必读）

- 不要把 `SILICONFLOW_API_KEY`、抖音浏览器 profile / cookies、`config.json`、`review.json` / `approval.json`、真实收藏导出与生成的个人笔记、飞书 webhook 提交进仓库；Key 和 webhook 都只从环境变量读取。
- 不要硬编码自己的 `folder_id` 或收藏夹名（属于个人数据），走命令行参数或本机配置；文档和测试用例里的收藏夹名、视频 ID 必须使用中性合成示例。
- 校对器输出的「错误清单」和测试里的错字案例，只用通用合成例子；不要把自己收藏转录里的真实句子、作者昵称、专有名词写进代码注释或测试。
- 人工采纳术语后生成的 `canonical_terms.json` 存于账本旁、含个人词表，已被 `.gitignore` 排除，不要提交。
- 本仓库 **MIT 授权**：允许修改与再发布，但必须保留原 `LICENSE` 文件与版权声明；若在 README 中说明来源，请注明「基于 tars1230/douyin-favorites-to-knowledge 修改」并附原项目链接。
- 项目按"现状"提供、无担保；依赖的抖音私有接口不受上游维护承诺覆盖。
