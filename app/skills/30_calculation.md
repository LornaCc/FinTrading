# Skill: 计算（calculation）

## 何时使用
需要派生指标（增长率、差值、比率、倍数、占比等）时。

## 做法
1. 先取证：接口数值使用真实 data_id；文档数值先 register_financial_fact，传实体、指标、明确期间、raw_number、原始单位/币种及 citation。HTML表格使用 read_source 返回的真实 cell.table_id/cell_id，不能猜行列。只有 status=verified 的 fact_id 能参与财务计算；pending 不可用，要补明确表头/币种/期间或列缺失。
2. 把登记ID作为 inputs 传入，如 {"revenue":{"fact_id":"F..."}} 或 {"revenue":{"data_id":"D..."}}，
   expression 用变量名书写，例如 "(rev_2024 - rev_2023) / rev_2023 * 100"。
3. 把工具返回的 calc_id 记入对应发现的 calc_id 字段；报告中复述工具返回的
   result 与 unit，不要自行心算后另写一个数。

## 规则
- 所有对外呈现的计算结果必须来自 calculate 工具；禁止在文本里直接给出未经工具的运算结果。
- 不重新填写已经登记的数值和单位；工具从ID读取。旧 {value,unit,citation} 只能验证摘录中的数字，不等于指标/期间绑定，最终财报核验不能仅依赖这种输入。
- 无量纲数除以有单位数会产生倒数单位，当前工具明确拒绝，不可把结果继续标为原单位。
- 单位不兼容、除零、缺值等报错时：回到取证步骤补查口径，而不是换个写法硬算。
- 治理、战略、技术选型等定性问题不需要强行调用计算工具。

## 停止条件
所需派生指标都已获得 calc_id，或工具明确报错且无法补齐输入（记入缺失/限制）。
