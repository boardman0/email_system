# 软件功能列表

## 模块能力概览
| 模块 | 目标 | 输入 | 核心处理 | 输出 |
| --- | --- | --- | --- | --- |
| 模块 1 - 邮件回复 | 判断是否需要回复并生成多语言邮件草稿 | 邮件正文 text；可选多附件（PDF/图片/CSV/Excel/TXT） | 语言检测 → 意图判断（排除营销/垃圾）→ 13 项要素抽取 → 回复模板渲染 → 必要时翻译 | `reply_text`、`reasoning`、`should_reply`、`language`、`translated_reply` |
| 模块 2 - 单文件关务 OCR 审核 | 判断单份附件中的单证齐全度与一致性 | 单个附件 | OCR（保留页号）→ token 估计与分页截断 → 按提示生成 Markdown 审核报告 | `markdown`、`raw_ocr_text` |
| 模块 3 - 多文件危险品一致性校验 | 以多附件为单位比对危险品/重量/尺寸等字段 | 多个附件 | 多附件重分页合并 → token 控制 → LLM 对跨文件字段比对 → 日语翻译 | `reply_markdown`、`translated_reply`、`raw_ocr_text` |

## 通用功能特性
- 统一前端：三套 Gradio Blocks 页面分别挂载 `/module1~3`，并通过 FastAPI 提供 `/docs`。
- 统一 API：FastAPI 路由 `/api/module*/run`，以 `X-API-Key` 校验（默认 `email_service`），支持跨域配置。
- 附件解析：`util.attachment.files_to_text` 对 PDF/图片走 OCR，表格类转 TSV+schema，再交给本地 vLLM 抽取。
- 模型管理：`vllm_manager.ensure_model_main` 自动拉起/探活本地 vLLM，主模型用于推理，翻译/ocr 模型可独立。
- 资源与并发：共享 `tmp/` 目录做上传与中间文件缓存，Gradio 队列按配置限制并发与排队长度。
