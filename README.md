# mcp-slim-gateway

![mcp-slim-gateway 封面预览](assets/readme-banner.png)

**本地 MCP 懒加载省 Token 网关、Token 体检台与空闲子进程回收器**。

用 **1 个本地 `stdio` 网关入口** 接管你电脑上安装的几十个 MCP Server：把下游工具定义收进本地 SQLite 目录，只向 AI 暴露 **4 个紧凑元工具（示例估算 818 Token，非实际账单）**——平常下游 MCP 全部休眠（不常驻下游进程），用到哪个工具再按需启动，闲置自动关闭回收进程，顺带提供 **Token 占用排行榜、只读安全策略与输出密钥自动脱敏**。

---

## 为什么需要它？（一眼看懂前后对比）

以仓库内置的 3 套真实模拟 MCP 服务（`github` 21 工具 + `notion` 20 工具 + `analytics` 20 工具，共 **61 个工具**）实测为例：

| 指标 | 直连 3 个 MCP（改造前） | 通过 `mcp-slim-gateway`（改造后） | 改善效果 |
| --- | ---: | ---: | --- |
| **工具 Schema 估算（非实际账单）** | **25,524 tokens**（93,284 bytes） | **818 tokens**（2,919 bytes） | **估计减少 24,706 tokens（-96.8%）** |
| **启动时常驻后台子进程数** | 3 个全部拉起空转 | **0 个**（检索与看 Schema 均不启动进程） | **空闲时不保留已启动的下游进程** |
| **跨客户端维护成本** | Gemini / Codex / Cursor / Claude 各配一份 | 统一导入托管，客户端只配 1 条入口 | **一次维护，多端共用** |
| **写操作与敏感输出防护** | 取决于下游各自实现 | 统一 `read_only` 预检拦截 + 密钥自动脱敏 | **拒绝不符合本地策略的已索引调用；不等于沙箱** |

---

## 核心能力（v0.1.1）

### 1. 仅暴露 4 个元工具

| 元工具 | 作用 | 是否启动下游 MCP |
| --- | --- | --- |
| `search_tools` | 在本地 SQLite 目录中按关键词检索工具（支持**中英双语**与 `camelCase`/`snake_case` 分词），仅返回紧凑卡片 | **否（0 进程启动）** |
| `inspect_tool` | 读取单工具的脱敏 Schema，小工具直接返回，大工具分段续读 | **否（0 进程启动）** |
| `call_tool` | 先校验策略（`read_only` / `allowed_tools` / `blocked_tools`），通过后**按需懒加载启动**目标下游 MCP 执行，并对返回结果做**密钥自动脱敏 + 超长截断** | **是（仅启动该 1 个下游服务）** |
| `gateway_status` | 查看当前休眠/热运行中的下游服务、空闲倒计时、自动回收次数与实时 Token 节省统计 | **否** |

### 2. 专用单任务协程池 & 空闲自动回收

- 每个被按需唤醒的下游 `stdio` MCP Server 都由独立专用 `asyncio.Task` 独占管理 `stdio_client` + `ClientSession` 生命周期，彻底避免跨任务 cancel-scope 异常。
- 超过 `idle_ttl_seconds`（默认 300 秒，可全局或按服务单独配置）无新调用时，自动优雅关闭子进程并释放内存；网关退出时通过 `lifespan` 统一回收所有子进程。

### 3. 配套 CLI：一键导入、离线建索引、Token 账单体检

- `mcp-slim init`：生成本地默认配置（`~/.mcp-slim/config.json`）。
- `mcp-slim import --from <gemini|codex|cursor|claude|json>`：直接从现有客户端配置文件导入 `stdio` MCP 列表（自动跳过自引用防止死循环，写配置前自动 `.bak.*` 备份）。
- `mcp-slim index`：逐个临时拉起下游 MCP 采集最新 `tools/list` 写入本地 `catalog.db`，采集完立刻关闭全部进程。
- `mcp-slim audit`：输出 **MCP Token Bloat Audit Report**（每个 Server 与 Top 最重工具的 Token 占比排行榜）。
- `mcp-slim search <query>`：命令行直接验证中英双语检索命中效果。
- `mcp-slim install-snippet --client <gemini|codex|cursor|claude>`：输出可直接粘贴的客户端接入片段。

---

## 近似开源项目核查与复用说明

动手前已按开源优先原则调研 GitHub 上最接近的同类仓库与许可证：

| 项目 / 库 | 仓库链接 | 许可证 | 特点与定位 | 本项目复用与差异 |
| --- | --- | --- | --- | --- |
| **MCP Python SDK (`mcp`)** | https://github.com/modelcontextprotocol/python-sdk | **MIT** | 官方 MCP 协议服务端与 `stdio` 客户端 SDK（兼容 1.x/2.x） | **直接复用核心依赖**：用于构建网关服务端及下游 `stdio` 客户端会话 |
| **Pydantic** | https://github.com/pydantic/pydantic | **MIT** | 配置校验与工具参数 Schema 生成 | **直接复用核心依赖** |
| **pmcp** | https://github.com/Consiliency/pmcp | **MIT** | Python 渐进式 MCP 网关，侧重 manifest 编排与策略控制 | 未复用代码；本项目主打零配置多客户端导入、内置 Token 账单体检与中英双语检索 |
| **lazy-tool** | https://github.com/mcp-shark/lazy-tool | **MIT** | Go 单文件 SQLite 懒加载发现运行时 | 未复用代码；本项目面向 Python 生态，增加中英双语分词检索、空闲自动回收统计、密钥脱敏与多端配置导入 |
| **mcp-switchboard** | https://github.com/Criptic/mcp-switchboard | **Apache-2.0** | 轻量 Python 懒加载代理原型 | 未复用代码；本项目补齐 Token 体检报告、中英双语检索、只读拦截与输出密钥脱敏 |
| **mcp-proxy** | https://github.com/sparfenyuk/mcp-proxy | **MIT** | Streamable HTTP ↔ stdio 协议桥接器（2.8k★） | 定位不同（纯传输转换，不做工具懒加载与 Token 压缩） |

---

## 快速开始（3 步上手）

需要 **Python 3.10+**，零外部数据库/Docker 依赖。

### 1. 安装

```bash
git clone https://github.com/FuzzyLogic112/mcp-slim-gateway.git
cd mcp-slim-gateway
pip install -e .
```

验证安装：

```bash
mcp-slim --version
```

### 2. 一键体验实测 Demo（无需配置真实第三方账号）

```bash
python examples/run_gateway_demo.py
```

该脚本会自动拉起 3 套本地模拟臃肿 MCP（共 61 个工具），完成建索引、输出工具 Schema 估算报告（MCP SDK 1.29.0 下 **25,524 → 818 估算 Token，-96.8%**），再通过真实 `mcp.ClientSession` 实测中英双语零启动检索、只读策略拦截、按需懒加载、敏感密钥脱敏与 2 秒空闲自动回收！

### 3. 接管你电脑里现有的 MCP

```bash
# 1. 从现有客户端一键导入（支持 gemini / codex / cursor / claude / json）
mcp-slim import --from gemini
# 或 mcp-slim import --from codex

# 2. 一次性采集工具目录写入本地 SQLite（采完即关，不留进程）
mcp-slim index

# 3. 查看你的 Token 占用体检报告
mcp-slim audit

# 4. 生成对应客户端的接入片段
mcp-slim install-snippet --client gemini
mcp-slim install-snippet --client codex
```

---

## 客户端接入示例

### Gemini CLI

在 `~/.gemini/settings.json`（Windows：`%USERPROFILE%\.gemini\settings.json`）或项目 `.gemini/settings.json` 中配置（见 [examples/gemini-cli-settings.json](examples/gemini-cli-settings.json)）：

> 提示：Gemini CLI 建议 server 别名使用连字符（`mcp-slim-gateway`）避免下划线解析冲突。

```json
{
  "mcpServers": {
    "mcp-slim-gateway": {
      "command": "python",
      "args": ["-m", "mcp_slim_gateway", "serve"]
    }
  }
}
```

### OpenAI Codex CLI

命令行一键添加：

```bash
codex mcp add mcp-slim-gateway -- python -m mcp_slim_gateway serve
```

或编辑 `~/.codex/config.toml`（见 [examples/codex-config.toml](examples/codex-config.toml)）：

```toml
[mcp_servers.mcp_slim_gateway]
command = "python"
args = ["-m", "mcp_slim_gateway", "serve"]
```

### Cursor / Claude Desktop

见 [examples/cursor-mcp.json](examples/cursor-mcp.json)，直接将 `mcp-slim-gateway` 加入 `mcpServers` 即可。

---

## 实测输出摘录（真实 MCP `stdio` 客户端）

运行 `python examples/run_gateway_demo.py` 的真实实测输出节选：

```json
{
  "token_audit_summary": {
    "indexed_servers": 3,
    "indexed_tools": 61,
    "direct_total_bytes": 93284,
    "direct_total_tokens": 25524,
    "gateway_meta_tool_count": 4,
    "gateway_total_bytes": 2919,
    "gateway_total_tokens": 818,
    "saved_tokens_per_turn": 24706,
    "saved_pct": 96.8
  },
  "gateway_meta_tools": ["search_tools", "inspect_tool", "call_tool", "gateway_status"],
  "warm_servers_before_call": 0,
  "warm_servers_after_search_and_inspect": 0,
  "policy_block_example": {
    "status": "blocked_by_policy",
    "tool_id": "github.delete_branch",
    "reason": "Blocked by read-only policy (server 'github' read_only=true): 'github.delete_branch' must be explicitly allow-listed and have consistent read-only metadata."
  },
  "lazy_call_with_secret_redaction": {
    "status": "ok",
    "tool_id": "github.read_debug_env_log",
    "security": {
      "redacted_secret_types": ["GITHUB_TOKEN", "OPENAI_OR_SK_KEY"],
      "output_truncated": false
    }
  },
  "warm_servers_after_lazy_call": 1,
  "warm_servers_after_idle_reap": 0,
  "github_reap_count": 1
}
```

---

## 分页读取与安全重试

- `inspect_tool(tool_id)` 对能放进输出预算的小 Schema 仍直接返回 `inputSchema`。大 Schema 自动返回第一页；也可显式传 `schema_offset=0, schema_max_chars=1200`。按返回的 `next_offset` 续读同一个工具，把 `schema_chunk` **原样拼接**，最后只调用一次 JSON 解析。偏移量以脱敏后的 Unicode 字符计，不是 UTF-8 字节数；`schema_max_chars` 是上限而不是固定步长。最后一页 `complete=true, next_offset=null`。如果读取期间重建索引，请从第一页重新开始。
- Schema 先脱敏再分页；不要用原始 Schema 的长度推算偏移。每个返回值（包含转义后的 chunk 和分页元数据）的 JSON 长度都受 `security.max_output_chars` 约束；不计 SDK 可能重复封装的文本内容或传输协议开销。处理常见敏感字段、配置中的已知值和凭证模式，但不保证识别任意非标准秘密。**原始索引数据库仍需保护**。
- 同一下游中，发现某项工具的现场定义与索引不符时，本次拒绝执行并仅把这一项标记为 `stale: true`。搜索/检查仍能看到此状态和重索引提示，但重复调用直接拒绝，即使定义又被改回也不会自行解锁。审核变更后执行 `mcp-slim index --server <服务名>`（如有自定义配置，加 `--config`）。成功替换服务索引后清除旧标记。旧 SQLite 工具表自动补列，不要求删除已有数据库。 已排队的请求在取得服务锁后会再次核对当前索引；现场定义检查结束后、发出调用前再次校验代数。等待期间若工具过期、服务不可用或索引已换代，请重新检查当前记录后发起新调用，不沿用旧快照；旧调用不能把新版索引标为过期。跨进程重索引与协议发送之间并不是分布式原子事务，已发出的请求仍不能撤回。
- 同一服务的调用串行。同一服务正忙时，最多等待 `queue_timeout_seconds`（缺省取 `call_timeout_seconds`）；返回 `queue_timeout` 表示**这次工具调用没有发给下游**。释放资源后可重新提交。不同服务不共用这一排队锁。
- 执行中取消或超时，网关通过 MCP SDK 尽力发送 `notifications/cancelled`，停止复用这条会话，让后面的快请求使用新进程。取消不是事务回滚。已发出而收不到确定结果时返回 `unknown_outcome`：**操作可能已在下游执行，请核实后再重试**。网关不自动重试。主动取消的调用方通常只会收到本地取消异常，不应据此认定下游没有执行。

## 自动化测试

```bash
pip install -e ".[dev]"
pytest -v
```

测试覆盖：
- SQLite 目录持久化、中英双语分词与检索排序、Token 体检报告生成
- 只读策略、白名单/黑名单、GitHub/OpenAI/AWS/凭证自动脱敏与超长输出截断
- Gemini CLI JSON 与 Codex CLI TOML 导入及自引用防递归校验
- 真实 `mcp.ClientSession` + `stdio_client` 端到端闭环（4 元工具暴露、0 进程检索、未启动前策略拦截、按需单服务唤醒、密钥脱敏、空闲 TTL 自动回收）及完整 CLI 流水线

## 首版边界（v0.1.0）

- 首版托管本地 `stdio` 下游 MCP Server（导入时会自动跳过纯远端 HTTP/SSE 条目并给出提示）。
- 仅路由工具调用（`tools/list` / `tools/call`），暂不透传远端 `resources` / `prompts` / 服务端采样通知。
- Token 估算采用离线确定性 CJK+ASCII 校准公式，不下载外部词表、无需联网。

## 更新与迁移须知

- 升级后重新执行 `mcp-slim index`；旧数据库没有配置指纹，先标为待重索引。启用状态、启动配置和权限改变后，也应重启网关并重索引。索引失败保留最后成功记录但不纳入可用目录；删除/禁用服务器后全量索引删除旧目录。分页具备游标重复、重名检测与页数上限；冲突 ID 不应调用。
- `allowed_tools: null` 表示无显式允许名单，`allowed_tools: []` 表示拒绝全部。**旧版本自动生成的空名单需要由用户重新审查**；确认普通模式确实允许所有已索引工具时才设为 null。未索引、陈旧或现场工具定义变更的调用不执行。开启 `read_only` 时，必须同时提供明确经人工审核的工具允许名单及一致的只读工具注解；名称和注解只是辅助，不是授权边界。真实隔离依赖下游最小权限凭据；不信任服务不能因其声称只读就托管运行。
- Codex 的 `enabled`、`enabled_tools`、`disabled_tools` 和本地 `env_vars` 现已保留。[官方配置参考](https://developers.openai.com/codex/config-reference/)。其他客户端已识别的允许/阻止字段同样映射。带不支持的客户端控制设置的服务会跳过，由用户审查后手工配置，不静默删除审批/执行环境限制。配置校验拒绝未知字段；`index` 有部分或全部失败时返回非零退出码。
- 下游继承 MCP SDK 基础环境，仅额外转发 `env_vars` 列出的变量和本服务 `env`。配置与备份仍应作为敏感本地文件处理（POSIX 新文件采用 0600；Windows ACL 由用户/系统控制）。CLI 不再直接转发下游 stderr、未过滤错误或 SDK 日志。输出脱敏针对常见模式、结构化敏感字段及已配置敏感值，不能保证发现所有秘密、编码内容或二进制数据。结果上限按完整 JSON 字符长度，过长整段明确省略，非部分 JSON。
- 运行时使用注册的真实元工具定义和下游同字段口径估算，含 name/description/inputSchema/annotations；不含输出 Schema、标题、外层协议或工具调用结果，不代表模型账单。SDK 2.4.1 的同一合成演示为 22,887→735 估算 Token（96.8%）。小下游目录可能出现负节省。两版数据来自模拟工具，不保证每个真实客户端和每轮请求。
- 本地验证使用 Linux / Python 3.12、MCP SDK 1.29.0 与 2.4.1、合成只读 stdio 服务；Windows/macOS 实际客户端及生产凭据行为仍需要独立验收。

## License

[MIT](LICENSE) © 2027 FuzzyLogic112
