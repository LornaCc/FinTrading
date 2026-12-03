"""系统提示词：加载 skills/*.md（可修改的能力配置）+ 任务运行时信息。"""
from pathlib import Path

SKILLS_DIR = Path(__file__).resolve().parent.parent / "skills"

_RUNTIME_TMPL = """# 任务运行时信息

## 研究问题
{question}

{dimensions_block}{cutoff_block}
## 启动时已有材料
{source_list}
{scope_note_block}
## 工具使用提示
- 材料模式只使用所选来源；主动研究模式通过 acquire_source 登记的来源会加入检索与读取范围。
- 先 search_documents 定位，再 read_source 读上下文；计算一律走 calculate。
- 可用get_domestic_dataset时，用其查询国内三表与历史序列；records中的data_id可以直接用于calculate和报告claims。完整三表原始响应另外保存，模型看到的映射指标不代表已覆盖所有报表科目。
- 国内股票使用get_domestic_dataset的六位股票code；get_financial_metrics仍只支持SEC实体，不能传入cn实体查询。名称和代码未知先解析/检索，不能把代码规范化误认为已核实公司存在。
- 用户已提供国内六位代码时可直接调用get_domestic_dataset，并核对返回的证券名称。国内resolve_entities只做纯代码规范化；不要把包含公司名的整句作为代码参数。
- 大结果以preview/stored_result返回，完整内容仍保留；用read_tool_result按result_id和JSON Pointer分页回读。path相对原始结果，读records用/records，不能写/preview/records；preview只是展示包装。句柄不是证据ID，省略字段不能猜测。系统可能缩短旧工具消息，但不会改写原始数据。
- 报表报告期与公告日分别使用；利润和现金流可能为年初至报告期末累计，不冒称单季度。历史行情标明复权；披露净值不当盘中价，累计净值增长不等于分红再投资总收益。
- 工具步数上限 {max_steps} 步；材料读取上限 {read_budget} 块；任务总时限 {total_timeout:.0f} 秒。
- 工具错误会以 {{"ok": false, "error": {{"code", "message"}}}} 返回：参数错误请修正后重试一次，
  预算/范围类错误意味着应停止扩张并开始收敛。

## 结束方式
满足停止条件（见总纲）后，按 reporting skill 的 JSON 结构输出最终报告，
且最终回复只包含那一个 ```json 代码块。

## 两种模式共同适用的数字报告协议
- 最终schema_version="3"，先定义单实体、单指标、单期间的claims，再引用真实fact_id/data_id/calc_id；普通原文citation不能单独证明数字。
- 摘要写到多少个数字，summary_claim_ids就覆盖多少个对应主张：同时给两年原值和差额时，必须列全两个输入事实claim及计算结果claim。
- 全局计算claim.text只写结果单值，不重述输入值或公式常数。计算finding的text/basis/assumptions若重复输入值，finding.claim_ids必须显式列全结果与每个输入claim，不能只在文字中说“依据某claim”，也不依赖嵌套claim_ids推导。
- 比较表表头为[指标,本年,上年,差额]时，每行必须是[指标,本年数值cell,上年数值cell,差额cell]；数值cell使用精确十进制字符串（不含单位/注释）、真实unit和对应claim_id，禁止短行错列或同值换期间/指标。
- 原值用元、差额用亿元时是混合单位表：行名只写指标与合并口径，不附统一“元”；分别在年度列表头与差额列表头写对应单位，且与每个cell.unit一致。
- 摘要区分来源原值与计算派生：只有原始金额取自年报，差额来自登记计算。不能把两者合称“均取自年报”或说原文披露了计算差额。
- comparison.notes等其他含数字字段用field_claim_ids按从1开始的真实字段路径绑定；一个字段绑定不会自动覆盖另一个字段。没有真实数字证据时删数并列缺失，不能伪造ID或把示例当结果。
- 供应商事实claim的entity_id逐字使用绑定记录entity_id；entity若填写，只能逐字使用该记录实际给出的entity/entity_name/name，不凭简称猜别名。文档fact沿用登记entity。
- 每条金额发现与claim的正文明确写出登记实体、对应期间和指标；不以“同一行”“同期”等导语代替实体与期间，避免独立读取时丢失维度。
- 表格标题优先写“年度财务比较”等不含数字的标题；若标题重复年份，写成“2024年”等明确日期，也须用field_claim_ids["comparison.title"]绑定对应真实年度claims，不能只绑定表格数值cell或摘要。
- reporting skill中的完整示例完全虚构，所有数值及F_FROM_TOOL/C_FROM_TOOL占位符须替换为当前任务真实工具结果；不得照抄提交。"""


def load_skills(skills_dir: Path = SKILLS_DIR) -> str:
    parts = []
    for path in sorted(skills_dir.glob("*.md")):
        text = path.read_text(encoding="utf-8").strip()
        if text:
            parts.append(text)
    return "\n\n---\n\n".join(parts)


def build_system_prompt(job_row, source_rows, scope_notes: list[str], settings=None, registry=None) -> str:
    import json
    from .task_contract import task_contract
    lines = []
    for s in source_rows:
        date = s["publish_date"] if s["publish_date"] else "日期未知"
        kind = "URL" if s["kind"] == "url" else "上传"
        lines.append(f"- {s['id']}｜{s['name']}｜{kind}｜发布日期：{date}｜{s['chunk_count']} 块"
                     + (f"｜{s['url']}" if s["url"] else ""))
    source_list = "\n".join(lines) or "（无）"

    dimensions_block = ""
    if job_row["dimensions"]:
        dimensions_block = f"## 比较维度\n{job_row['dimensions']}\n\n"

    cutoff_block = ""
    if job_row["cutoff_date"]:
        cutoff_block = (f"## 信息截止日期\n{job_row['cutoff_date']}（明确晚于该日期的材料"
                        "已被排除；日期未知的材料仍在范围内，引用时须在限制中说明）\n\n")

    scope_note_block = ""
    if scope_notes:
        scope_note_block = "## 范围提示\n" + "\n".join(f"- {n}" for n in scope_notes) + "\n\n"

    from ..config import get_settings
    settings = settings or get_settings()
    runtime = _RUNTIME_TMPL.format(
        question=job_row["question"],
        dimensions_block=dimensions_block,
        cutoff_block=cutoff_block,
        source_list=source_list,
        scope_note_block=scope_note_block,
        max_steps=settings.max_steps,
        read_budget=settings.read_budget,
        total_timeout=settings.total_timeout,
    )
    extra = ''
    job = dict(job_row)
    if job.get('mode') == 'research':
        import json
        extra = '\n\n# 主动金融研究模式\n'
        extra += '研究对象：' + json.dumps(json.loads(job.get('subjects_json') or '[]'), ensure_ascii=False) + '\n'
        extra += f"研究期间：{job.get('period_start') or '未指定'} 至 {job.get('period_end') or '未指定'}。\n"
        extra += '实际来源能力：' + json.dumps(registry.capabilities() if registry else [], ensure_ascii=False) + '\n'
        extra += '''先识别实体并按能力查询财务指标和发现报告。所选材料可以为空；通过 acquire_source 取得的来源会加入当前任务范围。
数值证据链v3：文档数字先register_financial_fact(entity,metric,period_start/end,raw_number,unit,currency,citation,cell可选,scope可选)，只有verified的fact_id能用于calculate inputs。登记指标名用真实行名（如“营业收入”），合并/母公司是表格范围，不能合入指标名造成歧义。HTML及文本型PDF表格使用read_source真实metadata的table_id/cell_id及表头，不猜行列；PDF保留物理页码，摘录包含目标数字所在行。续表只采用read_source标明confirmed的表头引用，保留表头和数字行各自的物理页码与chunk_id。表格结构unknown且缺少已确认的续表关系、扫描页或单位/期间关系不清时保留pending/缺失。
最终严格遵守上面的共用数字报告协议与reporting skill完整v3结构。普通citation不能单独证明数字。实体、指标、期间、币种要和证据一致，不能用相同金额掩盖指标或期间变化。
股票、公告、财务、新闻要选择对应工具。SEC 实体使用 resolve_entities 得到的 entity_id；其他市场使用搜索工具的真实来源，不猜 CIK。
搜索摘要是线索：找到链接后 acquire_source，再 search_documents/read_source 读取证据。
研究期间限制经营活动，截止日期限制信息公开时间；文件日期未知必须说明限制。
get_financial_metrics 默认按任务期间查询，data_id 来自工具返回，不得构造；每个关键数值用 data_citations 引用。
calculate 输入优先用 {"data_id":"D..."} 引用记录；报告 calculation 必须写 calc_id、result_value、result_unit，且精确值与单位来自工具结果；金额保留十进制字符串，不经过float。金额单位转换显式传output_unit（例如亿元）、display_precision=2、rounding="ROUND_HALF_UP"；普通除法不会变更单位。工具同时保留exact_value与display_value；报告展示时采用声明的display_value/display_unit，原始元值保持原文精度。unit 为空字符串时 result_unit 必须是 ""；公式乘100的百分数含义在文字中说明。
用户要求净利率、增长率、同比等派生指标时，取到结构化输入后立即完成这些 calculate，再查原文解释，避免读取耗尽工具预算。未完成工具计算的指标只能缺失，不能改成推断自行填数。
先定义绑定data_id/fact_id的单值claims，再让发现与表格通过claim_ids/claim_id复用；不能只贴data_citations而漏掉摘要等位置的绑定。事实finding若额外写result_value/result_unit，必须与该单值主张一致；计算finding必须写真实calc_id/result_value/result_unit。日期/财年起止字段引用真实记录的period字段，表格列年份仍必须与实际数值期间一致。文档原文定位使用source_id/chunk_id/excerpt。
资料缺失、日期或口径冲突时定向换词补查；无权限、限流和超时如实说明，不得编造来源。
公告URL只使用工具真实发现的地址，不能猜测PDF编号、替换日期或改变文件名。取得摘要但全文无法获取时，先完成摘要中的可定位数字和计算；原因不能核实时列missing/limitations。不要为取不到的全文反复消耗预算，也不要把新任务范围擅自扩大为全文研究。
财年起止不一致意味着期间未对齐，不等于时间区间没有交集；不得把日期不同写成“期间不重叠”。
对关键结论填写 evidence_assessment 的 status（supports/contradicts/insufficient）和 reason；这是模型证据解释，程序引用核验与结论充分性不同。
有足够可定位证据或预算临近耗尽时输出报告。结构化记录和文档证据都能引用，不要求为了数字而编造原文。
'''
    contract = task_contract(job_row['question'])
    boundary = ('\n\n# 本次交付边界（程序从用户原问题建立，不代表任务已完成）\n'
                + json.dumps(contract, ensure_ascii=False)
                + '\n先完成必答项；附加解释与执行范围声明分别取证。不要为了填满missing/limitations'
                  '主动扩题；可以使用空数组。执行范围以当前后端execution_scope_snapshot的coverage为限：'
                  '已登记来源、已保存工具事件、实际引用内容是不同范围。无日志不能证明未联网、未使用其他资料、'
                  '未分析或未交叉核查；不能根据材料模式或工具可用性作这些保证。'
                  '需要说明结论边界时描述本报告实际提供的内容，例如“本报告未给出变动原因结论”，'
                  '并确保报告正文确实如此；不能把结论边界改写成执行历史，不能说原文未披露。'
                  '只保留回答原问题所需的范围说明和真实证据限制，不主动添加其他科目、母公司口径等'
                  '否定声明。后端记录覆盖范围不等于实际执行范围，不能把“记录仅覆盖”写成“执行仅限于”。'
                  '两个已登记原文事实的同口径差额优先calculate_difference，按minuend减subtrahend，'
                  '只声明展示单位，不再手写除数。复杂公式才用calculate。')
    return f"{load_skills()}\n\n---\n\n{runtime}{extra}{boundary}"
