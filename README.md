# mcp-slim-gateway

![mcp-slim-gateway 封面预览](assets/readme-banner.png)

**本地零配置 MCP 懒加载省 Token 网关、Token 体检台与空闲子进程回收器**。

用 **1 个本地 `stdio` 网关入口** 接管你电脑上安装的几十个 MCP Server：把原本每轮对话开场白白吃掉 **2 万～5 万 Token** 的臃肿工具说明书收进本地 SQLite 目录，只向 AI 暴露 **4 个极简元工具（~427 Token）**——平常下游 MCP 全部休眠（0 内存），用到哪个工具再按需启动，闲置自动关闭回收进程，顺带提供 **Token 占用排行榜、只读安全策略与输出密钥自动脱敏**。

---

## 为什么需要它？（一眼看懂前后对比）

以仓库内置的 3 套真实模拟 MCP 服务（`github` 21 工具 + `notion` 20 工具 + `analytics` 20 工具，共 **61 个工具**）实测为例：

| 指标 | 直连 3 个 MCP（改造前） | 通过 `mcp-slim-gateway`（改造后） | 改善效果 |
| --- | ---: | ---: | --- |
| **每轮对话启动工具 Schema 占用** | **25,524 tokens**（93,284 bytes） | **427 tokens**（1,433 bytes） | **立省 25,097 tokens（-98.3%）** |
| **启动时常驻后台子进程数** | 3 个全部拉起空转 | **0 个**（检索与看 Schema 均不启动进程） | **0 闲置内存，告别僵尸进程** |
| **跨客户端维护成本** | Gemini / Codex / Cursor / Claude 各配一份 | 统一导入托管，客户端只配 1 条入口 | **一次维护，多端共用** |
| **写操作与敏感输出防护** | 取决于下游各自实现 | 统一 `read_only` 预检拦截 + 密钥自动脱敏 | **未启动进程前直接拦截危险调用** |

---

## 核心能力（v0.1.0）

### 1. 仅暴露 4 个极简元工具（~427 Token）

| 元工具 | 作用 | 是否启动下游 MCP |
| --- | --- | --- |
| `search_tools` | 在本地 SQLite 目录中按关键词检索工具（支持**中英双语**与 `camelCase`/`snake_case` 分词），仅返回紧凑卡片 | **否（0 进程启动）** |
| `inspect_tool` | 拉取单个目标工具（`<server>.<tool>`）的完整 JSON `inputSchema` 与本地策略状态 | **否（0 进程启动）** |
| `call_tool` | 先校验策略（`read_only` / `allowed_tools` / `blocked_tools`），通过后**按需懒加载启动**目标下游 MCP 执行，并对返回结果做**密钥自动脱敏 + 超长截断** | **是（仅启动该 1 个下游服务）** |
| `gateway_status` | 查看当前休眠/热运行中的下游服务、空闲倒计时、自动回收次数与实时 Token 节省统计 | **否** |

### 2. 专用单任务协程池 & 空闲自动回收（零僵尸进程）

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

该脚本会自动拉起 3 套本地模拟臃肿 MCP（共 61 个工具），完成建索引、输出 Token 节省报告（**25,524 → 427 Token，-98.3%**），再通过真实 `mcp.ClientSession` 实测中英双语零启动检索、只读策略拦截、按需懒加载、敏感密钥脱敏与 2 秒空闲自动回收！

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
    "gateway_total_bytes": 1433,
    "gateway_total_tokens": 427,
    "saved_tokens_per_turn": 25097,
    "saved_pct": 98.3
  },
  "gateway_meta_tools": ["search_tools", "inspect_tool", "call_tool", "gateway_status"],
  "warm_servers_before_call": 0,
  "warm_servers_after_search_and_inspect": 0,
  "policy_block_example": {
    "status": "blocked_by_policy",
    "tool_id": "github.delete_branch",
    "reason": "Blocked by read-only policy (server 'github' read_only=true): 'github.delete_branch' is not marked read-only."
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

## License

[MIT](LICENSE) © 2027 FuzzyLogic112
