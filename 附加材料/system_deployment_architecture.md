# 软件系统部署架构图

```mermaid
flowchart TB
    Admin[运维/部署人员] -->|同步代码/requirements.lock| CodeDir[~/email_system/code]
    Admin --> ModelDir[~/email_system/model<br/>llm-model-main/ocr/translation]
    Admin --> LogsDir[~/email_system/logs]

    CodeDir --> Venv[Python 3.12 venv<br/>pip install -r requirements.lock]
    Venv --> Uvicorn[Uvicorn 进程<br/>gradio_api.app:app<br/>监听 9000]
    Uvicorn -->|systemd 管控| Service[email_system_api.service]

    Uvicorn --> Gradio[Gradio UI<br/>/module1~3]
    Uvicorn --> FastAPI[FastAPI /api<br/>/health]
    FastAPI --> VLLMProc[vLLM openai.api_server<br/>端口 8000<br/>--max-model-len 32768]
    VLLMProc --> ModelDir
    GPU[CUDA 13.0 + GPU 驱动] --> VLLMProc

    Uvicorn --> LogsDir
    VLLMProc --> LogsDir
```

部署要点：
- 运行目录 `~/email_system`，包含 `code/`（当前项目）、`model/`（三套模型）、`logs/`。
- `email_system_api.service` 由 `systemctl enable --now` 管控启动/重启，日志通过 `journalctl -u email_system_api` 查看。
- 端口：HTTP 9000（Gradio/REST），本地 vLLM 8000（无需对外开放）；按需设置 `CUDA_VISIBLE_DEVICES` 绑定 GPU。 
