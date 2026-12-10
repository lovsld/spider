# 采集系统 collector/

从 [全国建筑市场监管公共服务平台](https://jzsc.mohurd.gov.cn/data/company) 采集已公开的建筑企业信息：按资质 × 山东地市（必要时下钻区县）遍历，逐家企业打开详情页，保存基础信息和 8 个栏目里的表格。

采集使用可见浏览器，只走页面公开筛选和详情，不绕过验证码。验证码出现时先尝试用远程视觉模型返回的坐标自动点选；失败会重试，仍失败则通知人工，并可在浏览器里手动完成后继续。

## 能力一览

- **企业详情采集**：基础信息 + 企业资质资格、注册人员、工程项目、业绩技术指标、不良行为、黑名单记录、失信联合惩戒记录、变更记录。
- **组合遍历**：资质字典 × 山东 17 地市；平台单组合最多 450 条，跑满自动标记 `OVERFLOW` 并下钻区县。
- **采集去重**：下钻区县时跳过父级市级组合已完整采集的企业，不重复打开详情、不重复写记录。
- **断点续跑**：每个组合独立 JSON + state，中断后重跑自动从未完成处继续。
- **增量刷新**：先比较列表指纹，列表没变的组合跳过全部详情页，只补采新企业。
- **多 worker 并行**：按地市分组跑多个进程，自动隔离浏览器 profile、ready flag 和 STOP 文件，组合通过认领/心跳/锁防撞车。
- **AI 自动解验证码**：截图 → 视觉模型返回点击坐标 → 换算页面坐标 → 按顺序点击并确认；失败自动重试 3 次。
- **AI 服务预检**：正式开跑前先检查服务连通性和模型能否推理，不可用则 Bark 通知并停止，不浪费时间开跑。
- **人工兜底队列**：遍历模式下超时未处理的验证码组合会被停泊，worker 继续跑别的组合；之后用 `--attend` 集中人工处理。
- **进度查看**：随时查看全部组合的完成、OVERFLOW、运行中、待人工数量。
- **入库与查询网站**：采集结果可导入 Postgres，由 `web/` 提供企业搜索和详情页。

## 环境要求

- Python 3.10+
- 可访问 `jzsc.mohurd.gov.cn` 的网络
- 可见桌面环境（Playwright 以有头模式打开 Chromium）
- 可选：远程 OpenAI 兼容视觉模型服务（用于自动解验证码）
- 可选：Bark 推送地址（验证码 / AI 预检失败时通知）

## 安装

在仓库根目录执行：

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r collector/requirements.txt
playwright install chromium
```

项目根目录的 `.env` 会自动加载；验证码 AI 配置可参考 `.env.example`。只做人工验证、暂不接 AI 时，可以直接跳过 `.env` 中的 AI 配置，运行时加 `AI_CAPTCHA_EVAL=0`。

## 快速开始

```bash
# 1. 先看遍历计划（不打开浏览器、不采集）
python collector/collect.py --plan-only

# 2. 跑默认历史单组合：建筑工程施工总承包一级 × 山东
python collector/collect.py

# 3. 只看进度
python collector/collect.py --status
```

默认会先做 AI 服务预检。若还没有可用的 AI 服务，预检会失败并 Bark/停止；首次只想人工过验证码时用：

```bash
AI_CAPTCHA_EVAL=0 python collector/collect.py
```

脚本会打开可见 Chromium。能自动设置筛选时会自己设置并查询；若自动筛选失败，请在页面上手动选好条件并点击查询，脚本会轮询结果列表，确认企业注册属地都属于当前组合后开始逐条采集。手动操作后可执行 `touch start_collect.flag` 让脚本重新检查结果列表。

## 配置

### 验证码 AI（`.env`）

在仓库根目录创建 `.env`，或直接设置同名环境变量。常用项：

| 变量 | 默认值 | 说明 |
| --- | --- | --- |
| `AI_API_BASE` | `http://100.95.148.100:12345/v1` | OpenAI 兼容接口地址，需包含 `/v1` |
| `AI_MODEL` | `auto` | 模型名；`auto` / 空 / `通过/v1/models获取` 时自动从 `/v1/models` 选模型 |
| `AI_API_KEY` | 空 | 接口密钥；也兼容 `OPENAI_API_KEY`、`DEEPSEEK_API_KEY` |
| `AI_TIMEOUT` | `300` | 单次验证码推理超时秒数 |
| `AI_CONNECT_TIMEOUT` | `min(AI_TIMEOUT, 15)` | 连接超时秒数 |
| `AI_CAPTCHA_EVAL` | `1` | 是否启用验证码 AI；设为 `0` 完全走人工 |
| `AI_PRECHECK` | `1` | 开跑前是否预检 AI 服务；设为 `0` 跳过 |
| `AI_PRECHECK_TIMEOUT` | `min(AI_TIMEOUT, 30)` | 预检超时秒数 |
| `CAPTCHA_AUTO_SOLVE` | `1` | 是否按 AI 坐标自动点击；`0` 只评测不点击 |
| `CAPTCHA_AUTO_SOLVE_MIN_CONFIDENCE` | `0.5` | 低于该置信度不自动点击，交给人工 |
| `CAPTCHA_EVAL_DIR` | `collector/data/captcha_eval` | 验证码截图、评测记录和报告目录 |
| `CAPTCHA_SELECTOR` | 空 | 自定义验证码容器 CSS 选择器（平台 DOM 变化时用） |
| `CAPTCHA_PROMPT_SELECTOR` | 空 | 自定义题目文本 CSS 选择器 |

可选的 Ground Truth 评分配置（只在做验证码识别准确率统计时需要）：

- `CAPTCHA_GROUND_TRUTH_FILE`：本地 JSON 文件。
- `CAPTCHA_GROUND_TRUTH_URL`：HTTP 接口，可用 `{challenge_id}` 占位。
- `CAPTCHA_GROUND_TRUTH_TOKEN`：接口 Bearer Token。

### Bark 通知

验证码或 AI 服务需要人工处理时发送 Bark 推送。二选一：

```bash
# 方式一：仓库根目录 bark.url 文件（不提交）
echo 'https://api.day.app/你的KEY' > bark.url

# 方式二：环境变量
export BARK_URL='https://api.day.app/你的KEY'
```

通知场景：

- 开跑前 AI 预检失败：发送「采集未启动：验证码 AI 服务未就绪」，进程以退出码 `2` 结束。
- AI 重试 3 次后仍无法完成验证码：发送验证码提醒，等待人工处理。
- 极验加载超时连续重试 3 次仍不恢复：发送验证码提醒。

### 数据库（入库 / 网站）

`db.conf` 在仓库根目录，网站和入库共用，模板见 `db.conf.example`；含 `ssh_host` 时经 SSH 隧道连 Postgres。`db.conf` 不提交。

## 使用方法

### 命令总览

| 命令 | 作用 |
| --- | --- |
| `python collector/collect.py` | 默认历史单组合（建筑工程施工总承包一级 × 山东） |
| `python collector/collect.py --qualification <资质> --city 济南` | 指定资质 × 地市 |
| `python collector/collect.py --qualification <资质> --city 济南 --county 历下区` | 指定资质 × 区县 |
| `python collector/collect.py --plan-only` | 只打印遍历计划，不开浏览器 |
| `python collector/collect.py --traverse` | 全量遍历（资质 × 山东地市，OVERFLOW 下钻区县） |
| `python collector/collect.py --traverse --category D` | 只遍历建筑业企业资质（也支持类别名/前缀 A/B/D/E） |
| `python collector/collect.py --traverse --level county` | 直接按区县遍历（会漏只登记到市级的企业，慎用） |
| `python collector/collect.py --traverse --worker jinan-1 --city 济南` | 分组并行的一个 worker |
| `python collector/collect.py --status` | 查看全部组合进度 |
| `python collector/collect.py --human-queue` | 查看因验证码停泊的人工队列 |
| `python collector/collect.py --attend` | 集中处理人工队列 |
| `python collector/collect.py --traverse --refresh` | 增量刷新：列表没变则跳过详情 |
| `python collector/collect.py --plan-only --category D` | 查看某一类别的遍历计划 |

### 1. 计划与单组合

```bash
# 先确认组合规模和类别
python collector/collect.py --plan-only
python collector/collect.py --plan-only --category 工程设计

# 单组合（自动生成独立输出与 state）
python collector/collect.py --qualification "建筑工程施工总承包一级" --city 济南
python collector/collect.py --qualification "建筑工程施工总承包一级" --city 济南 --county 历下区
```

单组合模式下每个组合独立输出 + 独立 state，放在 `collector/data/`，文件名由组合生成。默认历史组合仍使用 `mohurd_shandong_level1.json`。

### 2. 全量遍历

```bash
# 山东全部资质 × 17 地市
python collector/collect.py --traverse

# 只跑一个类别
python collector/collect.py --traverse --category 建筑业企业资质
python collector/collect.py --traverse --category D

# 直接按区县（会漏只登记到市级的企业）
python collector/collect.py --traverse --level county
```

遍历规则：

- 组合 = 资质（`collector/qualifications.json`）× 山东 17 地市（平台区划字典，含莱芜）。
- 平台单组合最多 30 页 × 15 条 = **450 条**。跑满会标记 `OVERFLOW`，不算采全。
- 市级 `OVERFLOW` 自动下钻该市区县；区县仍 `OVERFLOW` 打印 `[overflow-county]`，保留给人工决定。
- 已 `complete` 的组合再次遍历会跳过；中断重跑按 state 断点续跑。
- 下钻区县采集时会跳过父级市级组合已完整采集的企业（`[skip-dedup]`）。

### 3. 多 worker 并行（按地市分组）

建议同时不超过 4 个 worker。每个 `--worker` 会自动隔离：

- 浏览器 profile：`playwright_profile_<worker>`
- ready flag：`start_collect.<worker>.flag`
- STOP 文件：`collector/data/STOP.<worker>`

```bash
python collector/collect.py --traverse --city 济南 --worker jinan-1
python collector/collect.py --traverse --city 青岛 --worker qingdao-1

python collector/collect.py --status           # 总进度
touch collector/data/STOP.jinan-1              # 让 jinan-1 收尾当前组合后退出
```

组合通过认领 + 心跳 + 锁避免多个 worker 撞车；已有其他 worker 认领且心跳新鲜的组合会跳过。

### 4. 验证码与人工队列

AI 自动点击失败会重试；遍历模式下如果连续 3 次仍失败，或者等待人工超过宽限期（默认 120 秒），该组合会被停泊进人工队列，worker 继续跑下一个组合。

```bash
python collector/collect.py --human-queue   # 看：哪些组合、停泊时间、已采条数、哪个 worker
python collector/collect.py --attend        # 集中处理：逐个打开停泊组合，人工过验证码后自动续采
python collector/collect.py --status        # 总览里含「待人工」数量

# 调整遍历模式宽限期（秒）
python collector/collect.py --traverse --captcha-grace 300
```

验证码挑战绑定触发它的浏览器会话，所以 `--attend` 会使用停泊时记录的原 profile 逐个打开处理。单组合模式默认不设宽限期，会一直等人工处理完。

### 5. 增量刷新

```bash
python collector/collect.py --traverse --refresh
```

刷新时先扫描各组合列表并计算指纹：

- 指纹没变：跳过详情页，只更新检查时间。
- 指纹变了：只采新出现或有变化的企业，并把此前采过、本次列表未出现的企业记录到 `missing_codes`（只标记，不删除）。

详情内部变化靠周期性不带 `--refresh` 的全量重采 + 入库内容 hash 版本化兜底。

### 6. 入库与网站

```bash
python web/ingest/import_db.py --check-schema          # 验数据库结构
python web/ingest/import_db.py --migrate               # 首次/结构变更时建表
python web/ingest/import_db.py --data-dir collector/data  # 导入全部 mohurd_*.json
python web/app.py                                      # http://127.0.0.1:8000
```

入库按统一社会信用代码去重；同一企业内容变化时保留 current 行并做版本化，重跑同一文件只刷新 `last_seen_at`。详见 `web/README.md`。

## AI 自动解验证码流程

1. **开跑预检**：解析模型（必要时请求 `/v1/models`），再发送一次极小的文本推理请求，确认服务可连通且模型能回答。
2. **截图识别**：检测到验证码后截取验证码区域，连同题目、图片尺寸发送给视觉模型。
3. **坐标换算与点击**：模型返回 `click_points`（支持多个目标和顺序）；脚本按截图 clip / DPR 换算成页面坐标，点击前再次核对挑战 ID、题目和截图哈希，避免点击已刷新的旧题坐标。
4. **点击确认**：按顺序点击所有目标，再点极验「确认」。
5. **失败重试**：验证码仍在、置信度不足、AI 异常或挑战已变时，重新截图并重试；首次失败后最多重试 **3 次**，间隔 2 秒。
6. **转人工**：3 次重试仍未通过，发送 Bark 通知并等待人工；遍历模式超过宽限期会把组合停泊进人工队列。
7. **极验加载异常**：出现「智能验证检测中」或「请点击此处重试」时最多自动重试 3 次，之后停止并通知人工。

评测记录写在 `collector/data/captcha_eval/`：

- `records.jsonl`：每次识别的结果、耗时、置信度、`auto_click` 等。
- `report.json` / `report.md`：汇总报告。
- `latest.png`：最新验证码截图。
- `screenshots/`、`challenges/`：历史截图与挑战记录。

## 输出与断点

### 企业记录

每家企业一条记录，主要字段：

```json
{
  "company_name": "企业名称",
  "detail_url": "详情页地址",
  "企业基础信息": {
    "企业名称": "...",
    "统一社会信用代码": "...",
    "企业法定代表人": "...",
    "企业注册属地": "..."
  },
  "collected_at_utc": "2026-...",
  "source_query": {
    "qualification": "建筑工程施工总承包一级",
    "province": "山东",
    "city": "",
    "county": "",
    "code": "D101A",
    "category": "建筑业企业资质"
  },
  "企业资质资格": [],
  "注册人员": [],
  "工程项目": [],
  "业绩技术指标": [],
  "不良行为": [],
  "黑名单记录": [],
  "失信联合惩戒记录": [],
  "变更记录": []
}
```

`source_query` 标明记录是在哪个检索组合下采到的，便于审计覆盖面。

### 文件与 state

```text
collector/data/
  mohurd_<组合>.json          # 企业记录
  mohurd_<组合>.state.json    # 断点/完成状态，必须与 JSON 成对保留
  STOP.<worker>               # 优雅停止标记
  captcha_eval/               # 验证码评测记录
```

state 主要字段：`records`、`complete`、`last_company`、`source_query`、`pages_seen`、`overflow`、`status`，以及并发认领/心跳和人工队列标记（`needs_human`、`blocked_at`、`blocked_profile` 等）。

**搬动或备份数据时，JSON 与同名 state 必须一起搬**，否则断点会失效。

## 常见问题

### 开跑就退出，提示 AI 服务未就绪

预检失败会 Bark 并停止，说明当前 `.env` 的 `AI_API_BASE` 不可达、模型名不对或密钥无效。检查：

```bash
python3 -c "from collector.ai_captcha_client import AICaptchaClient; print(AICaptchaClient().precheck())"
```

如果暂时不想用 AI：`AI_CAPTCHA_EVAL=0 python collector/collect.py`；只想跳过预检：`AI_PRECHECK=0 python collector/collect.py`。

### 访问不到平台 / DNS 解析失败

先把系统 DNS 改成 `114.114.114.114` 再试。该平台在部分网络下默认 DNS 会解析失败。

### 自动设置筛选失败

脚本会打印应选条件并继续等待结果列表。请在可见浏览器里手动设置资质和属地，点击查询；确认结果列表正确后脚本会自动开始。必要时执行：

```bash
touch start_collect.flag
```

### 验证码一直过不去

- 先看 Bark / 控制台是否提示 AI 重试已用完。
- 到浏览器里手动完成验证码，脚本检测到验证码关闭后会继续。
- 遍历模式可用 `--human-queue` 查看停泊组合，之后 `--attend` 集中处理。
- 想完全关闭自动点击：`CAPTCHA_AUTO_SOLVE=0`；想完全关闭 AI：`AI_CAPTCHA_EVAL=0`。

### 组合跑满 450 条 / 数据不完整

查看对应 `.state.json` 的 `status`。`OVERFLOW` 表示平台截断，不算采全：市级会自动下钻区县；区县级仍 OVERFLOW 会打印 `[overflow-county]`，需要把条件继续切细或人工决定。

### 调快/调慢采集速度

```bash
python collector/collect.py --wait-min 0.3 --wait-max 0.5   # 更快，但更容易触发验证
python collector/collect.py --wait-min 1.0 --wait-max 1.5   # 更稳
```

## 测试

```bash
python3 -m pytest tests/ -q
```

测试不需要打开浏览器，覆盖筛选组合、采集去重、断点/并发、验证码 AI 评测、点击坐标换算、重试、预检和人工兜底等逻辑。

## 目录结构

```text
collector/
  collect.py              # 采集入口、遍历、并发、验证码人工兜底
  filters.py              # 资质/区划组合、组合 slug、OVERFLOW 下钻
  captcha_eval.py         # 验证码截图、AI 调用、坐标点击、评测报告
  ai_captcha_client.py    # OpenAI 兼容视觉客户端、模型发现、服务预检
  qualifications.json     # 平台资质字典
  shandong_counties.json  # 山东地市区县字典
  data/                   # 采集输出、state、验证码评测（不提交正式数据）
  README.md
tests/                    # 单元测试
docs/                     # 设计与交接文档
web/                      # 入库与查询网站
```

更多设计细节见 `docs/COLLECTOR.md`、`docs/COLLECTION_DESIGN.md` 和 `docs/HANDOVER.md`。

## 使用红线

- 只采集页面公开可见的企业信息，不绕过验证码、不破解接口。
- 保持可见浏览器和合理间隔（默认 0.5～0.8 秒），不要用高并发压平台。
- `playwright_profile/`、`.env`、`bark.url`、`db.conf` 和采集数据都不提交到仓库。
