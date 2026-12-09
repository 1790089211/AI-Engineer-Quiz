# SUBMISSION.md

## 题目

AI 应用开发工程师 测试题：素材检索与结果导出
改造现有素材管理应用，支持组合筛选、分页和 CSV 导出。

## 运行与验证步骤

```bash
# 依赖（Python 3.10+）
uv venv --python 3.12
uv pip install -e '.[dev]'

# 启动（关闭 AI/OCR 可选，保持纯离线）
export KEEPSTACK_AI_ENABLED=false
export KEEPSTACK_OCR_ENABLED=false
uv run --no-sync python -m keepstack seed
uv run --no-sync python -m keepstack
# 打开 http://localhost:8000，admin / admin

# 测试
uv run --no-sync python -m pytest -q
```

## 实测结果

浏览器实测（http://localhost:8000，seed + 追加 harbor 场景数据，admin/admin）：

| 场景 | 结果 |
|---|---|
| 登录 | 通过（修复上游 `api()` 缺陷后，见下） |
| 关键词搜索 `harbor` | 4 条；deleted、无关键词的素材被排除 |
| 组合筛选：集合「Campaign Assets」+ include `approved,campaign` + exclude `internal` | 2 条（`City skyline harbor`、`Harbor campaign map`）；缺 campaign、含 internal 的被正确排除 |
| 生效条件展示 | 筛选栏 chip 显示 `collection:4 +approved,campaign -internal`，可一键清除 |
| 分页 | 29 条 active / 每页 12 → 3 页（12+12+5），页间 0 重叠，prev/next 边界禁用正确 |
| CSV 导出 | 带鉴权（未登录 401）；筛选/排序与列表一致；tags 用 `\|` 连接；中文、逗号、引号、换行全部正确转义（`"港湾中文海报, with comma"` 等）；零匹配仍输出表头 |
| 修改后反映 | PATCH 改标题/描述后，新关键词查询与导出均反映修改 |

自动化测试：`python -m pytest -q` → **44 passed, 2 skipped**（skip 为 vision/OCR 本地模型未装）。
覆盖：组合筛选（含同标签 include+exclude 返回空、重复标签不影响、标签全名精确匹配、仅 active）、多页无重复无遗漏、同创建时间稳定分页、关键字尊重所选排序、导出一致性（列表 vs 全量导出）、导出鉴权/表头/转义/零行、修改后查询与导出一致性。

## 主要取舍

1. **多标签分隔符用 `\|`**（`tags` 列：`approved|campaign`），避免与字段内可能出现的逗号冲突；已在表头注释与 SUBMISSION 中说明。
2. **导出仅支持 keyword 模式**。语义搜索（mode=semantic）不在本题验收范围（题目明确"只验收关键词搜索，可隐藏语义搜索入口"），列表切到语义模式时导出按 keyword 逻辑执行，保证筛选一致。
3. **稳定排序**：所有排序追加 `id ASC` 作为次级键，保证同创建时间下分页确定、不跨页重复/遗漏（SQLite `ORDER BY created_at DESC, id ASC`）。
4. **计数用 `COUNT(DISTINCT a.id)`**：多个 include 标签各自 JOIN 时避免笛卡尔积导致 total 虚高。
5. **筛选逻辑单一来源**：`search._build_filter()` 同时供列表查询与导出查询使用，保证"列表与导出一致"。
6. **非法分页参数**：`offset` 带 `ge=0` 校验（负值返回 422），前端页码 clamp 到 ≥1；超尾页返回空而非报错。

## 修复的上游缺陷

- **`api()` 缺省 `method: "POST"`**（`web/app.js`）：所有 `{ json: ... }` 请求（登录、加标签、建集合、分享、建用户）未显式指定 method，fetch 默认 GET → 405。影响本题（登录是前提），已修复：`json` 请求默认 POST。
- 题目 README 明示"已有实现可能存在缺陷。影响本题要求的需要修复"——此为影响最大的一个。

## 限制及未完成项

- **无跨请求快照**：分页与导出的一致性在"数据不变"前提下验收（题目允许，不要求跨请求快照）。
- **筛选选项统计数字不联动**：facet 计数为全库统计，未做联动（题目明确"不能误标为当前匹配数"，当前未展示为匹配数）。
- **AI/OCR 功能未接入**：跑在 `KEEPSTACK_AI_ENABLED=false` / `KEEPSTACK_OCR_ENABLED=false` 下（题目不要求模型接入）。
- **中文/逗号/引号/换行转义**：浏览器实测 + pytest 双重覆盖（`test_export_csv_roundtrip_escaping`）。
- 未改语义搜索入口 UI（题目允许隐藏，当前保留原样）。
