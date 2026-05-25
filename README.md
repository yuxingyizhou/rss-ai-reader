# RSS AI Reader

抓取 RSS → LLM 中文摘要 → 飞书/邮件推送。

## 环境要求

- Python ≥ 3.6.8（依赖固定在该版本兼容的旧版上，见 `requirements.txt`）

## 快速开始

```bash
pip install -r requirements.txt
```

编辑 `config.yaml`，直接填入 API 密钥与推送 webhook（密钥写在文件里，不再通过环境变量传入）。

运行：

```bash
python main.py --once               # 单次执行
python main.py                       # 定时模式（按 schedule.interval_minutes 循环）
python main.py --stats               # 打印数据库统计后退出
python main.py --config my.yaml      # 指定其他配置文件（默认 config.yaml）
python main.py --db other.db         # 指定其他数据库文件（默认 rss_reader.db）
```

## 调度与配额策略

每一轮调度（无论是 `--once` 还是定时触发）按如下流程：

### 1. 选源

- **固定订阅**（`fixed_feeds`）：每轮全部抓取。
- **随机订阅**：每轮从 `random_feed_pool`（默认 `all_feeds.txt`）中随机抽 `random_feed_count` 个源；已在 `fixed_feeds` 中的源会被自动排除。

### 2. 过滤

抓到的文章先按 `max_age_hours` 过滤掉过旧的，再按数据库去重剔除已处理过的。

### 3. 配额分配（`main.py:64` allocate_quota）

填充逻辑（保证多源公平）：

1. **固定订阅**：先给每个有新文的 feed **保底 1 篇**，再按 feed 轮询填充，直到达到 `fixed_quota` 或没有更多固定新文。
2. **随机订阅**：基础额度是 `random_quota`；若 `random_overflow: true`，固定订阅没用完的额度会溢出过来，上限为 `random_quota + (fixed_quota - 实际固定数)`，但总数仍受 `max_articles_per_run` 约束。
3. **超出部分**：当轮没被选中的新文不会丢，而是存入数据库的 **pending 存稿表**，下一轮（或新文不足时）再用。

### 4. 补稿（`auto_fill_pending`）

- 若 `auto_fill_pending: true` 且本轮实际处理数 < `max_articles_per_run`，从 pending 存稿中按差额补齐，填到 `max_articles_per_run` 为止。
- 若本轮**完全没有新文**，则直接从 pending 中取最多 `max_articles_per_run` 篇推送。

### 调参建议

- 想让大部分推送都来自高质量的固定源：调高 `fixed_quota`、开 `random_overflow: true`。
- 想多探索新源、随机内容更多：调高 `random_quota` 和 `random_feed_count`。
- 担心 LLM 费用或推送过频：调低 `max_articles_per_run`，超出的内容会进 pending，不会丢失。

## `all_feeds.txt` 格式

随机订阅源池文件，由 `main.py:30` 的正则解析，**只识别如下两行一组的格式**：

```yaml
- name: OpenAI Blog
  url: https://openai.com/blog/rss.xml
- name: Anthropic News
  url: https://www.anthropic.com/news/feed
```

其他装饰内容（如 `category:`、注释、空行、分组标题）会被忽略。增删源直接按此格式追加/删除即可。

## 配置参数

所有可设置的参数都在 `config.yaml`：

### `fixed_feeds`

| 字段 | 说明 |
|---|---|
| `name` | 订阅源显示名 |
| `url`  | RSS feed 地址 |
| `category` | 分类标签（当前不参与调度逻辑，仅作标记） |

### `llm`

| 参数 | 说明 | 当前值 |
|---|---|---|
| `provider` | LLM 供应商（`deepseek` / `minimax`） | `minimax` |
| `max_retries` | 单篇摘要重试次数（网络错误 + 反思修正共用） | 2 |
| `timeout` | 单次 API 调用超时（秒） | 30 |
| `max_tokens` | 单篇摘要输出 token 上限 | 1500 |
| `max_workers` | 并发摘要线程数 | 3 |
| `summary_prompt` | 摘要 prompt 模板（**必须**保留 `{title}` 与 `{content}` 占位符） | 见文件 |
| `<provider>.model` | 模型名 | — |
| `<provider>.api_key` | API 密钥（直接填写） | — |
| `<provider>.base_url` | API 基址（OpenAI 兼容接口） | — |

### `notify.feishu`

| 参数 | 说明 | 当前值 |
|---|---|---|
| `enabled` | 飞书推送开关 | true |
| `webhook_url` | 自定义机器人 webhook 地址 | — |
| `min_interval_sec` | 两次推送之间最小间隔（秒；自定义机器人约 5 msg/sec） | 1.2 |
| `max_rate_limit_retries` | 收到 code 11232 限频时的重试次数 | 3 |

### `notify.email`

| 参数 | 说明 | 当前值 |
|---|---|---|
| `enabled` | 邮件推送开关 | false |
| `smtp_host` | SMTP 服务器 | smtp.gmail.com |
| `smtp_port` | SMTP 端口（587 = TLS） | 587 |
| `username` | 登录邮箱 | — |
| `password` | 登录密码（Gmail/QQ 等需用「应用专用密码」） | — |
| `to` | 收件地址 | — |

### `schedule`

| 参数 | 说明 | 当前值 |
|---|---|---|
| `interval_minutes` | 定时模式触发间隔（分钟）；`--once` 模式忽略 | 5 |
| `max_articles_per_run` | 单轮推送总上限 | 12 |
| `fixed_quota` | 固定订阅本轮目标条数 | 8 |
| `random_quota` | 随机订阅本轮目标条数 | 4 |
| `max_age_hours` | 文章时效（小时），早于此时间的旧文丢弃 | 24 |
| `random_feed_count` | 每轮从池中随机抽取的订阅源数 | 20 |
| `random_feed_pool` | 随机源池文件路径 | `all_feeds.txt` |
| `random_overflow` | 固定订阅没填满时，剩余额度是否让给随机 | true |
| `auto_fill_pending` | 新文不足时是否用 pending 存稿补齐 | true |

## 目录

```
├── main.py              # 入口
├── config.yaml          # 配置（含密钥，请勿提交到公共仓库）
├── all_feeds.txt        # 随机订阅源池
├── requirements.txt     # 依赖
├── logs/                # 日志（运行时自动创建）
├── rss_reader/          # 核心模块
│   ├── fetcher.py       # RSS 抓取
│   ├── summarizer.py    # LLM 摘要
│   ├── notifier.py      # 飞书 / 邮件推送
│   ├── storage.py       # SQLite 存储 + pending 存稿
│   └── log_utils.py     # 日志工具
└── rss_reader.db        # 文章数据库（路径可用 --db 覆盖）
```
