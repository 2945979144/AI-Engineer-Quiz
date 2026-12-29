# 素材检索与结果导出

[工作分支](https://github.com/2945979144/AI-Engineer-Quiz/tree/feature/asset-search-export) · [开发方案](docs/search-plan.md) · 基线 3aa137c

## 在干净目录运行

以下命令使用 PowerShell。首次启动前生成演示数据，后续启动跳过生成步骤。

```powershell
git clone -b feature/asset-search-export https://github.com/2945979144/AI-Engineer-Quiz.git
cd AI-Engineer-Quiz
uv venv --python 3.12
uv pip install -e '.[dev]'
$env:KEEPSTACK_AI_ENABLED = "false"
$env:KEEPSTACK_OCR_ENABLED = "false"
$env:KEEPSTACK_HOST = "127.0.0.1"
uv run --no-sync python -m pytest -q -rs
uv run --no-sync python -m tests.harbor_demo
uv run --no-sync python -m keepstack
```

macOS / Linux 可将环境变量设置改为 `export KEEPSTACK_AI_ENABLED=false KEEPSTACK_OCR_ENABLED=false KEEPSTACK_HOST=127.0.0.1`。演示脚本要求空素材库。如已有数据，请先将 KEEPSTACK_DATA_DIR 指向新的空目录，生成和启动时使用同一路径。自动化测试使用独立临时库。

## 用两页数据验收

1. 打开 http://127.0.0.1:8000，使用题目默认的 `admin` / `admin` 登录。演示库有 17 张图片。
2. 搜索 `harbor`，集合选 Harbor Campaign，类型选 image。选择 Include all，依次输入 `approved` 和 `campaign`，每次点 Add。切换到 Exclude any，添加 `internal`。
3. 默认降序共 13 条。第一页是 Harbor 13 至 02，第二页仅 Harbor 01。从第二页点击 Export all CSV，文件应含表头和全部 13 条记录。切换 Oldest first 后回到第一页，从 Harbor 01 开始。
4. 再排除 `approved`，列表为空，CSV 仅保留表头。点击对应标签可移除条件。打开任一匹配素材，新增 `internal` 标签后，该素材应从结果和下一次导出中消失。

## 实测

- Windows、Python 3.12.16，独立克隆并安装开发依赖，pytest 通过 36 项、失败 0 项、跳过 2 项。跳过的是上游可选视觉模型和 OCR 测试。3 条弃用警告来自 FastAPI 启动事件和 Starlette 测试客户端。
- [接口测试](tests/test_search.py)覆盖同时间跨页、组合条件、非法分页、CSV 回读、鉴权及通过 PATCH 和标签接口更新后的查询与导出。前后比较完整的 UUID 序列。
- 本地 Edge 验证了上述 13 条结果的分页、第二页全量下载、反向排序、延迟旧请求、清空条件、列表失败重试和导出失败提示。另用原始 seed 的 24 条素材验证了登录、修改标题、加标签和重新检索。浏览器检查在本地完成，未加入 CI。

## 复审与回归

- 两个 PATCH 交错执行时，未提交的标题对其他读者不可见。完成后，列表和 CSV 只命中最终标题。特殊标签 `photo/news` 的两种删除方式均通过测试。
- 原 Python 调用支持 `status="active"`。HTTP 列表仍支持 `mode=semantic`，页面与 CSV 仅提供关键词检索，显式请求语义导出会返回 422。
- Edge 故障注入验证了标签删除失败提示、集合和标签建议分别加载及独立重试。可选的[浏览器测试](tests/filter_options.cjs)仅用于验证筛选选项，不参与应用启动。启动上述演示服务后，在另一终端从仓库根目录执行以下命令（需 Node.js 和本机 Edge）。Playwright Core 仅装入临时目录。

```powershell
$deps = Join-Path $env:TEMP "keepstack-browser-test"
npm install --prefix $deps --no-save --ignore-scripts playwright-core@1.66.1
$env:NODE_PATH = Join-Path $deps "node_modules"
node tests/filter_options.cjs
```

## 设计与限制

- 保留原技术栈，无新增运行时依赖。列表和导出共用 AssetQuery。包含标签按去重后的完整名称计数，排除用 NOT EXISTS。仅返回 active。沿用 FTS5 前缀分词，纯标点和空白均视为无关键词。侧栏统计覆盖整个活跃素材库。
- 列表每页 12 条，按创建时间和唯一 id 排序。切换条件立即取消旧请求。页面仅提供关键词搜索。编辑素材和标签时，主表与 FTS 索引在同一写事务内更新。标签删除支持查询参数 name 和原路径形式。
- CSV 为带 BOM 的 UTF-8。tags 是按名称排序的 JSON 字符串数组，空标签为 []。导出使用同一排序，不使用分页参数。按素材合并标签后同步生成完整文件，内存开销随结果大小增长。未实现跨请求快照或异步大批量导出。
- 本题要求的功能均已实现。未在 Linux 或 Python 3.10 上实测。
