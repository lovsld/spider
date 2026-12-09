# 采集系统 collector/

从 [全国建筑市场监管公共服务平台](https://jzsc.mohurd.gov.cn/data/company) 读取已公开的企业信息。只使用页面上的公开筛选和详情，不绕过验证码。出现验证时先尝试用 AI 返回的点击坐标完成点选验证，失败则停住，等你在可见浏览器里处理完再继续。

每家企业保存基础信息，以及这些栏目里的表格：企业资质资格、注册人员、工程项目、业绩技术指标、不良行为、黑名单记录、失信联合惩戒记录、变更记录。每条记录带 `source_query {qualification, province, city, county}`，标明它是在哪个检索组合下采到的。

## 安装

```bash
python3 -m venv .venv && source .venv/bin/activate   # 在仓库根目录
pip install -r collector/requirements.txt
playwright install chromium
```

## 运行：历史单组合（默认）

```bash
python collector/collect.py
# 资质：建筑工程施工总承包一级；属地：山东（省级）
# 输出：collector/data/mohurd_shandong_level1.json（中断重跑会断点续跑）
```

脚本会打开可见的 Chrome。若自动设置筛选失败，请在页面上手动选好条件并点击查询。结果列表里的企业注册属地需要都包含当前组合的属地，才会开始逐条打开详情。

## 运行：单个组合

```bash
python collector/collect.py --qualification <资质原文> --city 济南
python collector/collect.py --qualification <资质原文> --city 济南 --county 历下区
```

每个组合独立输出 + 独立 state 文件，放在 `collector/data/`，文件名由组合生成。

## 运行：全量遍历（山东）

```bash
python collector/collect.py --plan-only              # 先看计划：599 资质 x 17 地市，不打开浏览器
python collector/collect.py --plan-only --category D # 只看建筑业企业资质的计划
python collector/collect.py --traverse               # 正式遍历（市级 10,183 组合，OVERFLOW 下钻区县并去重）
python collector/collect.py --traverse --category 工程设计  # 只遍历一个类别（或用代码前缀 A/B/D/E）
python collector/collect.py --traverse --level county   # 直接按区县筛（会漏只登记到市级的企业，慎用）
```

遍历规则（详见 `docs/COLLECTOR.md`）：

- 组合 = 资质（`collector/qualifications.json`，平台字典 599 条，带代码与类别）× 山东 17 地市（平台区划字典，含莱芜）；市级满 450 下钻到该市的区县。
- 下钻时**采集去重**：区县组合会跳过父级市级组合已完整采集的企业（`[skip-dedup]`），不重开详情、不重复写文件。
- 每个组合按其类别点平台的资质类别（建筑业企业资质 → 界面「建筑业企业」），再在对话框里按名称选资质；每条记录的 `source_query` 带资质代码与类别。
- 结果属地校验用区划字典的全名（如 `山东省-济南市-历下区`），避免同名区县（市中区等）跨市误判。
- 平台单组合最多展示 30 页 × 15 条 = **450 条**。跑满 30 页的组合 state 会标记 `"status": "OVERFLOW"`，**不算采全**；市级 OVERFLOW 自动下钻区县，区县级仍 OVERFLOW 打印 `[overflow-county]` 留人工决定，不静默截断。
- 已 `complete` 的组合再次遍历会跳过；中断重跑按各组合 state 断点续跑。

## 运行：分组并行（多 worker）

按地市分组，每组一个进程并行跑（建议同时 ≤4 个）。每个 worker 用 `--worker` 命名后自动隔离：独立浏览器 profile（`playwright_profile_<worker>`）、独立 ready-flag、独立 STOP 文件；组合靠认领+心跳+锁防撞车（见 `docs/COLLECTION_DESIGN.md`）。

```bash
python collector/collect.py --traverse --city 济南 --worker jinan-1
python collector/collect.py --traverse --city 青岛 --worker qingdao-1
python collector/collect.py --status          # 随时看总进度（扫全部 state）
touch collector/data/STOP.jinan-1             # 优雅停掉 jinan-1（收尾当前组合后退出）
```

## 验证码：AI 自动点击 + 人工队列兜底

验证码出现时脚本会截图交给远程视觉模型，模型返回目标点击坐标（`click_points`）。脚本把坐标从截图换算回页面位置，按顺序点击所有目标，再点“确认”：

- 验证通过：自动继续采集。
- 置信度低于 `CAPTCHA_AUTO_SOLVE_MIN_CONFIDENCE`（默认 0.5）、点击后验证码仍在、或截图后验证码已换成新题：不硬猜，降级为人工处理。
- `CAPTCHA_AUTO_SOLVE=0` 可关闭自动点击，回到只评测、纯人工流程。

人工兜底仍不必陪等：遍历模式下，worker 撞验证码后先尝试自动点击，再等一个宽限期（默认 120 秒，`--captcha-grace` 可调），还没人处理就把该组合**停泊**进人工队列（state 标记 `needs_human`，已采记录与断点保留、认领释放），worker 继续跑下一个组合；普通遍历会自动跳过队列中的组合。单组合模式默认不设宽限（一直等到人工处理完）。

```bash
python collector/collect.py --human-queue   # 看队列：哪些组合在等人工、停泊时间、已采条数
python collector/collect.py --attend        # 集中处理：逐个打开停泊组合（用它原来的浏览器 profile），
                                            # 你在可见浏览器里过掉验证码，脚本自动续采；验证码没再出现的直接跑完
python collector/collect.py --status        # 总览含「待人工」计数
```

注意：验证码挑战绑定触发它的那个浏览器会话，所以 `--attend` 会用停泊时记录的原 profile 逐个打开处理 — 相当于把所有验证码攒到一次坐下来集中过完，而不是散在每个 worker 的等待里。

## 运行：增量刷新（平台数据更新后）

```bash
python collector/collect.py --traverse --refresh   # 先比列表指纹：未变的组合跳过详情，只采新企业
python web/ingest/import_db.py --check-schema      # 入库前先验数据库结构（导入时也会自动验，不过拒绝导入）
python web/ingest/import_db.py --migrate           # 首次/结构变更时执行 schema.sql 并登记版本
python web/ingest/import_db.py --data-dir collector/data  # 结构校验通过后才导入；记录结构不合格的会被隔离计数
```

刷新规则：指纹变了的组合记录 `missing_codes`（此前采过、本次列表没出现的企业，只标记不删）；详情内部的变化靠周期性不带 `--refresh` 的全量重采 + 入库 hash 版本化兜底。平台字典更新时先用 `filters.diff_qualifications / diff_counties` 对比新旧再换文件。

## 其他

- 进入详情页、切换栏目以及每次自动操作之间等待 0.5～0.8 秒。
- 验证码出现时通过 Bark 提醒一次：密钥放在仓库根目录的 `bark.url`（不提交），或环境变量 `BARK_URL`。
- 浏览器用户数据在仓库根目录 `playwright_profile/`（不提交）。
- `data/legacy/` 是早期实验数据（见 `docs/HANDOVER.md`），不要当正式数据导入。
