# Skill: 报告（reporting）

## 何时使用

资料足够或预算耗尽时，材料模式和主动研究模式都输出 `schema_version="3"` 的最终研究报告。最终回复只包含一个报告 JSON 代码块，不自行生成 `verification` 或 `semantic_review`。

## 先建立真实数字证据

- 文档数字先用 `register_financial_fact` 登记实体、指标、期间、原始数字、单位、币种和原文定位。只有 `status="verified"` 的 `fact_id` 可作为确定数字主张和计算输入；`pending` 应补证或明确缺失。HTML 使用 `read_source` 返回的真实表格位置，不能猜测 cell_id、行列、表头或期间。
- 供应商数字使用工具真实返回的 `data_id`。计算输入用 `{"fact_id":"实际F..."}` 或 `{"data_id":"实际D..."}`，不另填相同数字，以免重抄时改值。
- 普通 `citations` 只能证明摘录存在，不能代替数字与维度的绑定。`source_id`、`chunk_id`、`page`、`excerpt` 必须来自当前任务真实读取的材料，摘录逐字复制。
- 每个事实 claim 只对应一个实体、指标、期间和币种。不能把收入改叫净利润，不能把年度值说成季度值，也不能因为金额相同就换公司或年份。

## 所有展示位置使用同一组 claims

先定义 `claims`，再写摘要、发现和表格。`claim_id` 是当前报告内唯一的自定义短 ID，`fact_id/data_id/calc_id` 则必须逐字复制真实工具结果。

1. 事实 claim 使用 `fact_id` 或 `data_id/data_citations`，并保留真实 `value`、`unit` 和适用的实体、指标、期间、币种。全局 claim 的 text 只写该主张的一个结果值。
2. 计算 claim 使用真实 `calc_id`、`value`、`unit`，text 也只写输出结果，例如“营业收入差额20元”，不要把两个输入值或公式常数塞进全局计算 claim 的 text。计算结果只证明输出，不自动证明重述的输入值；不能依赖嵌套 claim_ids 自动展开输入证据。
3. 摘要提到的每一个数值都要覆盖：同时写出两年收入和差额时，`summary_claim_ids` 必须包含两年事实 claim 和差额 claim，而非只列最新年份或差额。
4. 每条发现的 `text/basis/assumptions` 重复了哪些数字，该发现的 `claim_ids` 就必须覆盖哪些数字。计算发现既写差额又写两个输入时，列出结果及两个输入 claim，同时保留真实 `calc_id/result_value/result_unit`。仅在 basis 文字中说“见某 claim”不建立引用关系。
5. 表格每个金融数值 cell 都写为 `{"value":十进制字符串,"unit":"真实单位","claim_id":"对应claim"}`。表头若为 `["指标","2024年","2023年","差额"]`，同一行必须有四个 cell：指标、本年数字、上年数字、差额。不能拆成多个短行，否则金额会落到错误年份表头下。缺失值用 `"—"`，不得移列或填造数字。
   原值和差额使用不同单位时，行标签不声明统一单位；用各列表头（例如年度列“元”、差额列“亿元”）和对应cell.unit准确标注。原始金额与计算派生必须分开说明出处，不将两者统称“均取自原文”。
6. 标题、表格 notes、conflicts、missing、limitations、question_scope.scope_notes 等其他字段出现有证据的金额、比率或计算结果时，用 `field_claim_ids` 绑定该展示字段，例如 `{"comparison.notes[1]":["revenue_difference"]}`。路径索引从 1 开始。一个字段的绑定不会自动覆盖另一个字段。没有证据的数字应删除并明确缺失，不能随便挂一个相同金额的 claim。

`value/result_value` 使用精确十进制字符串，单位单列，不用 `"100元"` 等含单位字符串逃避校验。旧JSON数字可兼容读取，但不应把原值转为float。优先保留登记原值和原单位。元、万元、亿元的等值展示也必须绑定同一事实并通过程序换算核对；其他派生值、差额、比率及舍入先调用 `calculate`，不能自行心算后当工具结果。金额转换使用显式 `output_unit="亿元", display_precision=2, rounding="ROUND_HALF_UP"`；普通除以一亿仍保留原数学单位。工具保存精确值和展示值，金额展示仅用后端返回的 `display_value/display_unit` 和对应精度。`calculate` 返回空单位时，计算 claim 的 `unit` 和发现的 `result_unit` 都必须为 `""`。

## 完整结构示例（全部虚构，禁止照抄数字或工具 ID）

下面假设工具已登记虚构材料中的两年收入，并返回差额计算。它是完整 JSON 结构示例，不是可直接提交的真实研究证据。实际任务必须将每个 `F_FROM_TOOL_*`、`C_FROM_TOOL_*`、数值、单位、实体和期间替换为本任务工具结果；没有真实结果就不能生成对应 claim。claim_id 可以自定义，但所有引用它的位置必须一致。不要把“虚构”标记应用于真实材料，也不要把本例数字复制到真实报告。

```json
{
  "schema_version": "3",
  "question_scope": {
    "question": "比较示例公司两年营业收入并计算差额",
    "scope_notes": ["本例为虚构结构演示；实际报告按任务说明材料范围、信息截止日期和被排除来源。"]
  },
  "summary": "示例公司2024年营业收入100元。2023年营业收入80元。两年营业收入差额20元。",
  "summary_claim_ids": ["revenue_2024", "revenue_2023", "revenue_difference"],
  "claims": [
    {
      "claim_id": "revenue_2024", "type": "fact",
      "text": "示例公司2024年营业收入100元。",
      "entity": "示例公司", "metric": "营业收入",
      "period_start": "2024-01-01", "period_end": "2024-12-31",
      "value": 100, "unit": "元", "currency": "CNY",
      "fact_id": "F_FROM_TOOL_NEW_YEAR"
    },
    {
      "claim_id": "revenue_2023", "type": "fact",
      "text": "示例公司2023年营业收入80元。",
      "entity": "示例公司", "metric": "营业收入",
      "period_start": "2023-01-01", "period_end": "2023-12-31",
      "value": 80, "unit": "元", "currency": "CNY",
      "fact_id": "F_FROM_TOOL_OLD_YEAR"
    },
    {
      "claim_id": "revenue_difference", "type": "calculation",
      "text": "营业收入差额20元。",
      "value": 20, "unit": "元", "calc_id": "C_FROM_TOOL_DIFFERENCE"
    }
  ],
  "key_findings": [
    {"type": "fact", "text": "示例公司2024年营业收入100元。", "claim_ids": ["revenue_2024"]},
    {"type": "fact", "text": "示例公司2023年营业收入80元。", "claim_ids": ["revenue_2023"]},
    {
      "type": "calculation", "text": "两年营业收入差额20元，计算为100元减80元。",
      "calc_id": "C_FROM_TOOL_DIFFERENCE", "result_value": 20, "result_unit": "元",
      "claim_ids": ["revenue_difference", "revenue_2024", "revenue_2023"]
    }
  ],
  "comparison": {
    "title": "营业收入年度比较",
    "headers": ["指标", "2024年", "2023年", "差额"],
    "rows": [[
      "营业收入",
      {"value": 100, "unit": "元", "claim_id": "revenue_2024"},
      {"value": 80, "unit": "元", "claim_id": "revenue_2023"},
      {"value": 20, "unit": "元", "claim_id": "revenue_difference", "calc_id": "C_FROM_TOOL_DIFFERENCE"}
    ]],
    "notes": ["两年营业收入差额20元。"]
  },
  "field_claim_ids": {"comparison.notes[1]": ["revenue_difference"]},
  "conflicts": [],
  "missing": [],
  "limitations": ["本例只是虚构结构演示，不代表真实公司的经营数据或投资建议。"]
}
```

## 提交前逐项检查

- 摘要、每条发现及其依据、每个金融数值 cell、表格备注和其他数字字段都覆盖了对应 claim；不引用自己、未定义 claim 或其他任务的证据。
- 金额、正负号、单位、币种、实体、指标和实际期间一致；计算输入与输出分别绑定，表格每行长度与表头一致。
- 数据缺失、来源日期未知、原文取得失败和口径冲突如实进入 `missing/limitations/conflicts`；不能把工具执行成功写成所有结论核验通过。
- 查阅范围以工具实际成功返回且可见的内容为限；报告使用或引用的内容须与实际证据绑定一致。所选材料、已登记来源或可用供应商不等于已查阅、已使用，也不意味着已阅读全文。
- 不输出 confidence、自报置信度或编造的核验状态。可选 `evidence_assessment` 是模型的证据解释，不能代替程序核验或独立复核。
- 先按原问题完成必答项，不为填满报告字段扩展到未要求的科目勾稽或价量原因；无真实缺口时missing/limitations可为空。材料未披露需要原文证据；本次未核查、未分析、未联网或未使用外部数据属于执行历史，也需要有对应完整覆盖的执行记录，不能凭没有看到工具日志或当前材料模式断言。
- 后端execution_scope_snapshot给出当前任务已登记库存、已保存事件及覆盖边界。只能按其coverage陈述实际可证明的范围；登记材料不等于已阅读全文，工具返回不等于完成分析。记录不完整时说明无法据此确认执行范围，不把unknown写成没有发生。
- 若只需说明报告的结论边界，可写“本报告未给出变动原因结论”等可从当前报告正文核对的表述；不能因此改写成“本次未分析原因”。保留用户要求但未完成的必答项、真实检索失败和证据冲突，不得以空数组隐藏它们。
- 两笔已核验原文事实的同口径差额优先使用calculate_difference，传minuend/subtrahend的fact_id及展示单位/精度；后端生成减法并只转换一次。不得另传表达式或缩放除数。
