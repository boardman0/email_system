# 软件数据架构图

```mermaid
flowchart LR
    U[用户输入<br/>正文/附件] --> UP[上传缓存<br/>tmp/ 目录]
    UP --> P1[files_to_text<br/>PDF/图片→OCR；表格→TSV+schema]
    P1 --> OCROUT[OCR_TEXT<br/>含页号/文件名]
    OCROUT --> PROMPT[业务 Prompt 构建<br/>module1/2/3]
    PROMPT --> LLM[(vLLM<br/>llm-model-main 等)]
    LLM --> POST[后处理<br/>截断检查、思维链过滤]
    POST --> RESP[响应体<br/>reply_text / markdown / translated_reply / raw_ocr_text]
    RESP --> USER[前端展示/HTTP JSON]
```

## 数据对象一览
| 数据对象 | 描述 | 产生方式/模块 | 存储形态 | 生命周期 |
| --- | --- | --- | --- | --- |
| EmailBody | 邮件正文文本 | 模块 1 输入 | 内存字符串 | 请求内存 |
| AttachmentRaw | 上传的原始文件 | 所有模块 | `tmp/` 中的临时文件 | 请求结束后清理 |
| OCR_TEXT | PDF/图片 OCR 文本；表格转 TSV+schema；保留页号/文件标记 | `files_to_text` + `ocr_pdf` | 内存字符串/中间文件 | 请求内存 |
| body_prompt/full_prompt | 模块 1 的语言/实体判定提示词 | 模块 1 | 内存字符串 | 请求内存 |
| module2_prompt/module3_prompt | 模块 2/3 的审核提示词 | 模块 2/3 | 内存字符串 | 请求内存 |
| Entities13 JSON | 模块 1 的 13 项字段抽取结果 | 模型输出 + 后处理 | pandas DataFrame → JSON | 请求内存 |
| Reply Markdown/文本 | 模块 1/2/3 生成的主输出 | 模型输出 + `build_reply_text` | 字符串 | 返回给用户 |
| translated_reply | 译文（模块 1/3） | `call_llm_translate_if_needed` | 字符串 | 返回给用户 |
| raw_ocr_text | 返回给用户核对的 OCR 原文 | 模块 2/3 | 字符串 | 返回给用户 |

数据持久化策略：
- 无数据库与长期存储；所有中间件在 `tmp/` 下创建并在请求结束或进程退出时清理。
- 模型与日志路径由 `project_settings.json` 指定（模型基路径默认 `../model`）。 
