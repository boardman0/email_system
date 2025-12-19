# 软件接口定义文档

## 安全与通用约束
- 认证：所有 `/api/**` 路由需请求头 `X-API-Key`（默认值 `email_service`）。前端可选 Basic Auth（由 `project_settings.json` 控制）。
- 内容：文件上传通过 `multipart/form-data`，文本字段用 `Form`；响应均为 JSON，错误时返回 HTTP 4xx/5xx。
- CORS：允许源由 `project_settings.json` 的 `api.cors_origins` 配置（默认 `*`）。

## HTTP API
| 接口 | 方法 | 入参 | 返回 | 备注 |
| --- | --- | --- | --- | --- |
| `/health` | GET | 无 | `{ "status": "ok" }` | 无需认证，存活探针 |
| `/api/health` | GET | 头：`X-API-Key` | `{ "status": "ok" }` | 受保护探针 |
| `/api/module1/run` | POST | Form：`text`；File(可选，多个)：`files[]`（PDF/图片/CSV/Excel/TXT） | `reply_text`、`reasoning`、`should_reply`、`language`、`translated_reply?`、`raw_intent?`、`raw_language?` | 语言/意图判定 + 13 要素抽取 + 回复生成 |
| `/api/module2/run` | POST | File(必填，多个也可)：`files[]` | `markdown`、`raw_ocr_text` | 单附件 OCR 审核，返回 Markdown |
| `/api/module3/run` | POST | File(必填，多个)：`files[]` | `reply_markdown`、`translated_reply?`、`raw_ocr_text` | 多附件危险品一致性校验，附日语译文 |

## Gradio 页面
| 路径 | 功能 | 说明 |
| --- | --- | --- |
| `/module1/` | 邮件回复 | 文本框 + 多附件上传，显示回复/理由/语言/翻译 |
| `/module2/` | 单证 OCR 审核 | 单附件上传，显示 Markdown 审核结果与原始 OCR |
| `/module3/` | 多文件一致性校验 | 多附件上传，展示比对结论和日语翻译 |

## 典型调用时序（以模块 1 为例）
```mermaid
sequenceDiagram
    participant Client
    participant FastAPI as FastAPI/Gradio
    participant Pipeline as Module1 Pipeline
    participant Attach as 附件解析+OCR
    participant VLLM as 本地 vLLM

    Client->>FastAPI: POST /api/module1/run<br/>text + files (multipart)
    FastAPI->>FastAPI: Basic Auth / API Key 校验 & 队列
    FastAPI->>Pipeline: run_pipeline(text, stored_paths)
    Pipeline->>Attach: files_to_text()
    Attach-->>Pipeline: body_prompt, full_prompt
    Pipeline->>VLLM: 实体抽取 / 意图 / 回复生成
    VLLM-->>Pipeline: tokens + finish_reason + 内容
    Pipeline-->>FastAPI: reply_text, reasoning, intent, language, translated?
    FastAPI-->>Client: JSON 响应
```
