# Harness 深度评测集

衡量 Manor 处理开放式业务分析任务的深度：是否覆盖每一个对象、用到用户自己的数据、交叉验证、结合业务给出可执行的建议，同时在简单问题上保持简短。用于 [MANOR_AI_HARNESS_REVIEW_ZH.md](../../docs/MANOR_AI_HARNESS_REVIEW_ZH.md) 迁移路线的每个阶段前后对比。

这是**调用真实模型的人工评测**，不在 pytest 默认发现范围内，也不进 CI。`tests/test_harness_depth_eval_cases.py` 只检查用例文件本身的格式和夹具引用。

## 内容

| 路径 | 说明 |
|---|---|
| `cases.yaml` | 19 条用例：16 条 fixture（可复现）+ 3 条 live（人工，用真实账号） |
| `fixtures/zh_saas_founder/` | 中文场景：上海门店数据 SaaS 创始人的公司目标、LinkedIn 导出、日历、邮件、CRM、行业名录、市场数据 |
| `fixtures/en_agency_owner/` | 英文场景：奥斯汀开发者营销代理公司的同类资料 |
| `run_eval.py` | 运行、参考答案、评分、报告 |
| `runs/` | 每次运行的输出（已在 `.gitignore` 中） |

用例类别：人脉分析（本次问题的原型）、会议准备、合作伙伴评估、事实核对、客户推进方案、招聘、销售管道风险，以及 4 条**对照用例**（简单问题，回答过长算失败，防止"放开简短"之后矫枉过正）。

夹具是虚构的公司和人物，并埋了需要交叉验证才能发现的点。例如：同一家公司的两位联系人、邮件里没回的数据请求、渠道伙伴要求独家但与公司原则冲突，以及 BP 里差了一个数量级的市场空间。

## 运行

前提：一个可登录的 Manor 环境（本地 `http://localhost:8010` 或测试环境），以及一个专用的测试账号。fixture 用例会在该账号的 Knowledge 里新建文件夹 `Harness Eval <run_id> <pack>` 并上传夹具，跑完后只删除这个文件夹（`--keep-fixtures` 可保留）。

```bash
export MANOR_EVAL_BASE_URL=http://localhost:8010
export MANOR_EVAL_EMAIL=eval@example.com MANOR_EVAL_PASSWORD=...   # 或 MANOR_EVAL_TOKEN=...
# 参考答案和评分用任意 OpenAI 兼容接口（OpenAI、OpenRouter、Vercel AI Gateway 等）
export EVAL_LLM_BASE_URL=https://openrouter.ai/api/v1 EVAL_LLM_API_KEY=... EVAL_LLM_MODEL=...
# 可分别覆盖：EVAL_REFERENCE_* / EVAL_JUDGE_*
```

```bash
uv run python evals/harness_depth/run_eval.py run --label baseline
```

```bash
uv run python evals/harness_depth/run_eval.py reference evals/harness_depth/runs/baseline
```

```bash
uv run python evals/harness_depth/run_eval.py judge evals/harness_depth/runs/baseline --include-reference
```

```bash
uv run python evals/harness_depth/run_eval.py report evals/harness_depth/runs/baseline
```

改动之后再跑一次，并与基线对比：

```bash
uv run python evals/harness_depth/run_eval.py report evals/harness_depth/runs/after-phase1 --baseline evals/harness_depth/runs/baseline
```

常用参数：`--cases id1,id2` 只跑部分用例；`--agent-id` 指定 agent；`--tier live` 跑 live 用例（不上传夹具，账号需已连接用例 `requires` 中列出的集成）。

### 用例之间的隔离

Manor 会把之前的对话召回到新一轮里。如果多条用例在同一个账号里依次运行，后面的用例可能直接照搬前面用例的回答，而不去读资料：2026-11-23 第一次跑 BYOK 时，就出现过回答写着"这些结论来自之前的分析记录"的情况。

所以 `run` 在每条用例开始前，会**删除账号里的全部对话**。这个操作具有破坏性，只在专用评测账号（邮箱以 `harness-eval-` 开头）上执行。其他账号会被拒绝，除非显式加上 `--keep-history`，但那样用例之间会互相影响。

没有清理的部分：记忆层文件和决策记录（`RuntimeEvidence`）不能通过 API 删除。它们一般不包含完整的回答内容，但仍可能残留少量信息。

### 固定模型和线路（推荐）

评测账号用 BYOK，把被测模型固定下来，不受平台默认路由变化的影响。每次运行都加上：

```bash
uv run python evals/harness_depth/run_eval.py run --label <名字> --expect-model anthropic/claude-haiku-5.5 --expect-byok true
```

每条回答都会核对 `usage` 里记录的模型和 `byok`，第一条不一致就停止运行。报告第一行会写明实际走的线路。

本地评测账号的设置方法（已在 2026-11-23 配好一次）：
1. 注册账号，在本地 Redis 的 `manor:verify:<email>` 里取验证码，走正常的 `/api/v1/auth/verify-email` 完成验证。账号凭据存放在 `~/.config/manor-eval/local.env`（权限 600，不入库），使用前先执行 `set -a; . ~/.config/manor-eval/local.env; set +a`。
2. 云模式下 Free 套餐不能用 BYOK：在本地开发库里，把**仅这个评测组织**的 `entities.plan_id` 改为 `plan_personal`。
3. 走 Manor 正常的 BYOK 流程：`PUT /api/v1/auth/me/models`（primary 和 worker 都设为被测模型）→ `POST /api/v1/auth/me/provider-keys/test`（`provider=anthropic`，`base_url=https://apitokengate.com/v1`）→ `PUT /api/v1/auth/me/provider-keys/anthropic`。apitokengate 的 key 必须属于允许 Claude 模型和 `/v1/messages` 的分组。

## 评分

每条用例两类结果：

- **确定性指标**（不依赖评审模型）：`must_cover` 覆盖率（例如名单里的 12 个人有几个出现在回答里）、回答长度、工具调用次数与种类、轮数、结束原因。
- **评审模型**：逐条判断 `key_points` 是否做到（是 / 部分 / 否），列出踩中的 `pitfalls` 和与夹具矛盾或编造的事实，并给六个维度打 1–5 分：覆盖、自有数据使用、交叉验证、业务关联、可执行性、长度匹配。

参考答案由一个强模型在**直接看到全部夹具**的条件下写出，代表"数据全拿到时"的上限。加上 `--include-reference` 会同时给参考答案打分，报告里的 `Ref score` 列就是这个上限。Manor 分数与它的差距，就是 harness 损失的部分。

评审模型会有偏差。比较两次运行时，请使用同一个评审模型，并结合报告里的逐条说明和原始回答一起判断，不要只看均分。

## 成本

一次完整的 fixture 运行包括：16 次 Manor 对话（深度用例可能各有几十次工具调用），16 次参考答案，以及 16–32 次评审调用。评审和参考答案的输入都包含整份夹具，每次约 3–5k tokens。建议先用 `--cases` 挑 3–5 条试跑。

## 添加用例

1. 优先复用现有夹具包；需要新数据时在 `fixtures/` 下新建包，保持人物、日期、数字前后一致（日期上下文：今天是 2026-11-23）。
2. 在 `cases.yaml` 里写 `prompt`、`depth`、`must_cover`（必须出现在夹具里，测试会检查）、`key_points`、`pitfalls`。
3. 每条新用例最好对应一次在真实使用或评测中观察到的失败（这是 Anthropic 的做法：先从约 20 条开始，看回答记录，按失败补充）。
4. 运行 `uv run pytest -q tests/test_harness_depth_eval_cases.py`。

- 回复里的卡片（`render_response_surface`）：`run` 在清理对话前读出卡片参数存进答案的 `cards`，评审和覆盖率按"文字 + 卡片"计算。
- 跑之前确认测试账号的 Knowledge 里没有别的文件：残留的 fixture 副本会被模型读到，结果作废。
