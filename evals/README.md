# 金融任务评测

项目保留冻结的题面、金标、公开文档清单、领域评分器和执行脚本。题面提供给被测 Agent，金标只提供给评分器。历史执行数据库、抓取结果和请求日志由本机保存。

## 准备语料

在仓库根目录安装 `requirements-dev.txt` 后，下载 [公开文档清单](corpus/manifest.json) 中的原件。脚本核对文件字节数、SHA-256 和 PDF 页数。下载需要能访问官方来源。

```bash
.venv/bin/python scripts/prepare_eval_corpus.py --download
.venv/bin/python scripts/validate_eval_dataset.py --suite all
```

也可以按清单中的路径放入相同版本的文件，再离线校验。运行文件保存在 `data/eval-corpus/`。

## 运行评测

```bash
.venv/bin/python scripts/evaluate_retrieval.py --k 5 8 10 --output data/evaluations/retrieval-run
.venv/bin/python scripts/evaluate_agent.py --dry-run
```

检索评测记录目标命中、顺序、正文和必要的表头／单位覆盖。评测入口同时支持对保存的公开轨迹进行上下文可见性审计，以定位召回、回读或生成环节的错误。组件评分使用固定来源、物理页和文本锚点，结合财务维度检查最终答复的数值及引用。

真实模型试跑需要本机有模型配置，并显式启用 `--enable-model-calls`、指定新的结果目录。该入口用隔离数据库、固定业务时间和共享请求预算。程序评分与独立语义判断 分别记录。开发用例与 [BGE-M3 留出用例](versions/bge-m3-holdout-v1/README.md) 各有固定规则，小样本结果用于定位问题和回归。
