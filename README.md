# FinTrading

FinTrading 是一个面向个人使用的本地金融 Agent。它用同一个对话处理行情查询、材料问答和多轮追问，耗时的财报研究交给独立后台任务。报告把财务数字绑定到原文、结构化数据或计算记录，支持回查出处。

## 功能

| 场景 | 支持的操作 |
| --- | --- |
| 行情对话 | 按名称或代码查询 A 股、美股、指数、ETF 和场外基金已披露净值。出现多个候选时先确认标的。 |
| 财报研究 | 发现公告、读取原文、查询已配置的财务数据源，按实体、指标和期间比较数据，生成带引用和缺口说明的报告。 |
| 材料问答 | 上传文本型 PDF、Markdown 或 TXT，检索并回读证据，登记财务事实，计算差额或比率。 |
| 基金账户 | 按用户录入的持仓、现金和配置目标计算仓位偏离，读取已披露净值，显示监测结果。 |
| 研究与证据工作台 | 查看任务进度、来源、计算输入、核验结果和执行日志。报告可以导出 Markdown 或 JSON。 |

## 快速开始

需要 Python 3.10 或更新版本，并且 Python 的 SQLite 支持 FTS5。首次安装可以用 FTS5 完成材料检索。BGE-M3 是可选的本地检索后端。

```bash
git clone https://github.com/LornaCc/FinTrading.git
cd FinTrading
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
if [ ! -e .env ]; then
  cp .env.example .env
  chmod 600 .env
fi
```

编辑本机的 `.env`，设置 `MODEL_API_BASE`、`MODEL_API_KEY`、`MODEL_NAME`。通用适配器使用 Chat Completions 接口。使用 DeepSeek 时，可从 [DeepSeek 配置模板](.env.deepseek.example) 复制参数，并在本机填写密钥。

```bash
bash scripts/dev.sh
```

| 入口 | 用途 |
| --- | --- |
| [对话首页](http://127.0.0.1:8000/) | 行情、投资问答和研究委派 |
| [研究工作台](http://127.0.0.1:8000/research) | 管理材料，指定研究期间和信息截止日，查看引用和任务状态 |
| [基金账户](http://127.0.0.1:8000/portfolio) | 维护自录持仓和监测条件 |
| [健康检查](http://127.0.0.1:8000/api/health) | 检查服务是否启动 |

用 [虚构演示材料](demo_materials/) 体验证据链。进入研究工作台，上传并选中两份公司材料，选择仅分析所选材料，然后问“比较星澜科技和云谷软件 2024 年的营业收入，给出两家公司原值、差额和出处”。报告可展开核对输入和计算记录。

## 按需接入数据源

| 组件 | 配置 |
| --- | --- |
| SEC EDGAR | 在本机设置 `SEC_USER_AGENT`，填应用名和联系邮箱，用于美股官方提交记录和支持的结构化指标。 |
| Tavily | 设置 `SEARCH_PROVIDER=tavily` 与 `SEARCH_API_KEY`，启用公开网页、新闻和公告发现。正文引用来自取得的原文。 |
| 国内结构化数据 | 安装 `requirements-data.txt` 并设置 `DOMESTIC_DATA_ENABLED=true`。获取受支持的三表指标、历史日线和基金披露数据。 |
| BGE-M3 | 安装 `requirements-dense.txt`，将 [固定版本权重](https://huggingface.co/BAAI/bge-m3/tree/5617a9f61b028005a4858fdac845db406aefb181) 放在本机，设置 `DOCUMENT_SEARCH_BACKEND=dense` 和 `BGE_M3_MODEL_DIR`。已有材料可运行 `.venv/bin/python scripts/backfill_document_embeddings.py` 补建索引。 |

服务默认监听 `127.0.0.1`。会话、研究、账户和材料保存在本机的 `data/`，可用 `DATA_DIR` 指定目录。当前是单用户工作台。所选证据片段按任务发给已配置的模型接口，凭据由服务端读取。

## Agent 怎样执行

1. **路由和上下文。** FastAPI 保存用户消息，服务端恢复话题、近期对话和已确认的投资条件，按意图和来源能力筛选本轮工具。对话模型选择直接回复、澄清、调用行情和材料工具，或用 `start_financial_research` 创建关联研究任务。
2. **工具循环。** 模型返回工具名、参数与调用 ID，Python 执行器验证范围、参数和预算。结果或结构化错误按 `tool_call_id` 回灌。超长结果完整落库，模型通过引用按需回读。
3. **证据与计算。** 后台研究找到公告或材料，回读正文和表格。文档事实与结构化数据分别使用 `fact_id` 和 `data_id`。计算记录 `calc_id` 关联输入、公式和结果。
4. **核验与交付。** 程序核对出处、财务维度和计算。独立语义复核判断证据是否支持相应主张。结果和缺口一并保存，前端轮询任务和事件。
5. **执行边界。** 聊天按 `request_id` 去重，任务通过原子状态更新领取。工具、读数和时限有独立预算。达到取证上限时基于现有证据收尾，重启遗留运行任务标记为 `interrupted`。

[执行架构和上下文](docs/agent-execution-design.md) · [对话编排](app/assistant/runner.py) · [研究执行器](app/agent/runner.py) · [报告核验](app/agent/verify.py)

## 开发与验证

```bash
.venv/bin/python -m pip install -r requirements-dev.txt
.venv/bin/python -m pytest -q
for test_file in tests/frontend_*.mjs; do
  node "$test_file"
done
```

前端回归使用 Node.js。缺少可选公开 PDF 或本地历史产物时，跳过对应的来源与回放测试。评测说明包含如何下载固定公开语料，核对原始 PDF 与案例金标，并分开评估检索覆盖、模型实际看到的证据和最终答复。 [评测入口](evals/README.md)
