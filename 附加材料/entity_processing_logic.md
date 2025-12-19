# 实体处理逻辑（模块 1）

## 流程图
```mermaid
flowchart TD
    Start[收到 text + files] --> Check{正文是否为空?}
    Check -->|空| Err[# 返回“请输入邮件正文”]
    Check -->|有内容| Parse[files_to_text<br/>OCR/表格结构化]
    Parse --> BodyPrompt[构建 body_prompt<br/>仅正文]
    Parse --> FullPrompt[构建 full_prompt<br/>正文 + 各附件文本]
    BodyPrompt --> Lang[LLM 语言检测]
    FullPrompt --> Entities[LLM 13 项实体抽取]
    FullPrompt --> Intent[LLM 意图识别<br/>是否需回复]
    Entities --> Render[build_reply_text<br/>按模板生成回复]
    Intent --> Render
    Render --> Trans{是否需要翻译?}
    Lang --> Trans
    Trans -->|是| Translate[call_llm_translate_if_needed]
    Trans -->|否| Output[输出]
    Translate --> Output[reply_text / reasoning / should_reply / language / translated_reply?]
```

## 13 项字段规则
| 字段 | 抽取/填充规则 |
| --- | --- |
| Transport Mode | 根据原文推理（如 Sea/Air/Road/） |
| Pickup Address | 原文逐字复制；不得与港口混淆 |
| Port/Airport of Loading | 仅港口/机场名称；不可用街道地址替代 |
| Delivery Address | 原文地址；保持换行/标点 |
| Port/Airport of Discharge | 仅港口/机场名称；与到货地址区分 |
| Incoterm | 根据原文推理 |
| Weight | 保留单位与格式（如 12,000 kg）；多值则按出现顺序列数组 |
| Dimensions | 保留原格式与单位（如 120x80x90 cm）；不可推测 |
| Container Type | 仅在出现集装箱规格/类型时填写（如 40HQ），否则空 |
| Containerized Transport | 仅当出现“containerized/FCL/LCL”等触发词时填写 Yes/No，否则空 |
| Stackable | 仅当出现 stackable/stack/不可叠等明确字样时填写 Yes/No，否则空 |
| Cargo Description | 货描逐字复制；多行保持顺序；无则空 |
| Dangerous or Not | 按明确信息填 “Dangerous/Not Dangerous”；无信息则空，不推断 |

补充要点：
- 所有值保持原语种、大小写、标点与单位；不得翻译或猜测缺失信息。
- Excel/CSV 超过 5 行时，按表头汇总关键信息并注明“详情见附件”；表格单元格换行用 `\n` 占位。
- 若 LLM 返回 `finish_reason=length` 或检测到上下文截断，则向前端返回“缩短正文/移除附件”提示。 
