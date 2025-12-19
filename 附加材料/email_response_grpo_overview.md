# 邮件回复任务的 GRPO 强化学习微调概览



## 训练流程

```mermaid
flowchart LR
    A["加载 email_response 数据
batch = 128
prompt_len = 4096, resp_len = 1024"] --> B["Actor"]
    B -->|vLLM rollout n = 3
tensor_model_parallel = 2| C["每个 prompt 生成 3 条回复"]
    C --> D["自定义奖励 compute_score
严格 JSON 解析 + LLM / 启发式近似"]
    D --> E["组内奖励均值 = baseline"]
    E --> F["GRPO 优势 = r_i - baseline"] 
    F --> G["Actor 反向传播
ppo_mini_batch = 128
micro_batch / gpu = 32"]
    G --> H["KL 正则对齐参考模型
coef = 0.001, type = low_var_kl"]
```

## 关键配置

| 模块 | 关键配置 | 取值 |
| --- | --- | --- |
| 数据 | 训练/验证文件 | `dataset/email_response/train.parquet` / `test.parquet` |
|  | 全局 batch / rollout 次数 | `data.train_batch_size=128`，`actor_rollout_ref.rollout.n=3`（每条 prompt 生成 3 个样本） |
|  | 长度 | `max_prompt_length=4096`，`max_response_length=1024`，超长 `truncation='error'`，过滤超长 |
| 模型 | 优化 | `lr=1e-6`，`ppo_mini_batch_size=128`，`ppo_micro_batch_size_per_gpu=32` |
|  | 正则 | `use_kl_loss=True`，`kl_loss_coef=0.001`，`kl_loss_type=low_var_kl`，`entropy_coeff=0` |
|  | 分布式 | `tensor_model_parallel_size=2`，FSDP 不做参数/优化器 offload，rollout 使用 vLLM，显存利用率 0.6 |
|  | 精度 | actor/ref/critic 都用 `bf16`（含 rollout dtype） |
| 训练 | 调度 | `n_gpus_per_node=1`，`nnodes=1`，`total_epochs=15`，`save_freq=20`，`test_freq=5` |
| 监控 | 日志 | `trainer.logger=["console","wandb"]`，项目名 `verl_grpo_example_email_response`，实验名 `winwinwin` |

## 自定义奖励函数（`my_reward_function.py` → `compute_score`）

```mermaid
sequenceDiagram
    participant O as 模型输出
    participant P as 严格解析
    participant G as Ground Truth
    participant L as SiliconFlow LLM（可选）
    participant C as compare_records

    O->>P: 去除 think 段后解析 JSON 数组（只接受纯 JSON 或 json fenced 代码块）
    G->>P: 解析规则标准答案
    P->>C: 字段对齐，计算 exact / approx

    alt USE_LLM 为 true 且 LLM 可用
        C->>L: 请求 LLM 判断近似匹配
    end

    C->>C: 启发式近似（字符串相似度 / 数值接近等）
    C->>O: 返回 exact_score + approx_score 作为 reward
```

- 评分逻辑：字段完全一致计入 `exact_score`；一方缺失或 “not needed” 与非空算 `rule_diff`；其余用启发式或 SiliconFlow LLM判断近似，一致则计入 `approx_score`。最终奖励 `total_score=exact_score+approx_score`。
- 严格格式：仅允许严格 JSON，若解析失败直接抛异常；优先截断到 `</think>` 之后再解析，避免思维链污染。

