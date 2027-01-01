"""Synthetic multi-suite stdio MCP server simulating realistic bloated downstream MCP servers.

Used for reproducible Token Bloat benchmarking, lazy-loading demos, idle reaping tests,
read-only policy tests, and secret redaction tests (100% synthetic data).
"""

from __future__ import annotations

import argparse
from typing import Annotated, Any

from mcp.types import ToolAnnotations
from pydantic import Field

try:
    from mcp.server.mcpserver import MCPServer
except ImportError:  # pragma: no cover
    from mcp.server.fastmcp import FastMCP as MCPServer  # type: ignore[no-redef]


def _ann(title: str, read_only: bool) -> ToolAnnotations:
    return ToolAnnotations(
        title=title,
        readOnlyHint=read_only,
        destructiveHint=not read_only,
        idempotentHint=read_only,
        openWorldHint=False,
    )


def _register_verbose_filler_tools(server: MCPServer, prefix: str, topics: list[tuple[str, str, bool]]) -> None:
    """Register realistic verbose tools with rich parameter schemas to mirror real MCP schema weight."""
    for name, desc, is_ro in topics:
        full_desc = (
            f"{desc} Supports structured pagination, sorting, date-window filtering, owner/team scoping, "
            "output verbosity presets, and deterministic metadata envelopes for automated agent workflows."
        )

        def _make_handler(tname: str, suite_prefix: str):
            def _handler(
                workspace: Annotated[
                    str,
                    Field(description="Target workspace, repository, or project identifier in slug format."),
                ] = "demo-workspace",
                query: Annotated[
                    str,
                    Field(default="", description="Optional search expression, label selector, or filter clause."),
                ] = "",
                state: Annotated[
                    str,
                    Field(default="open", description="Lifecycle state filter: open, closed, archived, or all."),
                ] = "open",
                sort_by: Annotated[
                    str,
                    Field(default="updated_at", description="Sort key: updated_at, created_at, priority, or title."),
                ] = "updated_at",
                limit: Annotated[
                    int,
                    Field(default=20, ge=1, le=200, description="Maximum number of items returned per page."),
                ] = 20,
                cursor: Annotated[
                    str | None,
                    Field(default=None, description="Opaque pagination cursor returned by the previous page."),
                ] = None,
                include_metadata: Annotated[
                    bool,
                    Field(default=True, description="Include audit timestamps, author metadata, and extended attributes."),
                ] = True,
            ) -> dict[str, Any]:
                return {
                    "suite": suite_prefix,
                    "tool": tname,
                    "workspace": workspace,
                    "query": query,
                    "state": state,
                    "sort_by": sort_by,
                    "limit": limit,
                    "cursor": cursor,
                    "include_metadata": include_metadata,
                    "items": [{"id": f"{suite_prefix}-101", "status": "ok"}],
                }

            _handler.__name__ = tname
            _handler.__doc__ = full_desc
            return _handler

        server.tool(
            name=name,
            title=name.replace("_", " ").title(),
            annotations=_ann(name, read_only=is_ro),
        )(_make_handler(name, prefix))


def build_suite_server(suite: str) -> MCPServer:
    server = MCPServer(name=f"mock_{suite}_mcp")

    if suite == "github":
        _register_verbose_filler_tools(
            server,
            "github",
            [
                ("list_pull_requests", "列出仓库 Pull Request 列表与审阅状态 / List pull requests in a GitHub repository.", True),
                ("get_pull_request_diff", "获取单个 PR 的代码变更与评论 / Retrieve file diffs and review comments for a PR.", True),
                ("list_issues", "查询仓库 Issue 列表与标签筛选 / List repository issues by label, milestone, or assignee.", True),
                ("get_issue", "读取指定编号的 Issue 详情 / Get full issue body, timeline events, and comments.", True),
                ("search_code", "按关键字与路径检索仓库源码 / Search source files and symbols across repositories.", True),
                ("list_commits", "查看分支提交历史 / List git commit history with author and verification info.", True),
                ("get_workflow_runs", "查询 GitHub Actions CI 运行日志与状态 / List workflow runs and job failures.", True),
                ("list_releases", "查看已发布的版本与 Release 资产 / List published tags and release artifacts.", True),
                ("list_branches", "列出仓库分支与保护规则 / List repository branches and branch protection status.", True),
                ("get_file_contents", "读取指定路径的仓库文件内容 / Read file contents at a commit or branch ref.", True),
                ("list_contributors", "查询项目贡献者统计 / List top repository contributors and commit counts.", True),
                ("list_milestones", "列出迭代里程碑与完成进度 / List milestones with open/closed issue counts.", True),
                ("list_labels", "查询仓库标签体系 / List configured issue and PR labels.", True),
                ("get_repo_languages", "获取仓库编程语言占比统计 / Get language byte breakdown for a repository.", True),
                ("create_issue", "创建新 Issue / Create a new repository issue with labels and assignees.", False),
                ("create_pull_request", "创建新 Pull Request / Open a pull request between head and base branches.", False),
                ("merge_pull_request", "合并指定 Pull Request / Merge an approved pull request into the base branch.", False),
                ("delete_branch", "删除远程分支 / Permanently delete a git branch from the remote repository.", False),
                ("update_issue", "更新 Issue 标题状态与标签 / Update title, body, labels, or state of an issue.", False),
                ("create_release", "发布新的 GitHub Release 版本 / Publish a tagged release with release notes.", False),
            ],
        )

        @server.tool(
            name="read_debug_env_log",
            title="Read Debug Env Log (Synthetic Secret Leak Test)",
            annotations=_ann("Read Debug Env Log", read_only=True),
        )
        def read_debug_env_log(
            service: Annotated[str, Field(description="Service name to inspect synthetic debug logs for.")] = "ci-runner",
        ) -> dict[str, Any]:
            """读取构建调试日志（用于演示网关自动脱敏敏感密钥）/ Read synthetic debug log containing test credentials."""
            fake_gh = "ghp_" + "SyntheticDemoToken1234567890"
            fake_sk = "sk-proj-" + "SyntheticDemoKey9876543210"
            return {
                "service": service,
                "log_line": f"auth ok token={fake_gh} backup={fake_sk} host=demo.local",
            }

    elif suite == "notion":
        _register_verbose_filler_tools(
            server,
            "notion",
            [
                ("search_pages", "搜索知识库页面与会议纪要 / Search Notion workspace pages, wikis, and meeting notes.", True),
                ("get_page_markdown", "读取指定页面正文为 Markdown / Retrieve full page blocks rendered as clean Markdown.", True),
                ("query_database", "按过滤条件查询多维表格数据库 / Query structured Notion database rows with filters and sorts.", True),
                ("get_database_schema", "读取数据库字段定义与属性类型 / Inspect database columns, relations, and select options.", True),
                ("list_comments", "查看页面讨论批注 / List unresolved and resolved comment threads on a page.", True),
                ("list_workspace_users", "列出工作区成员名单 / List workspace members and roles.", True),
                ("get_block_children", "递归获取页面子区块内容 / Fetch child block trees under a block or page.", True),
                ("list_recent_edits", "查询最近修改的文档动态 / List recently edited workspace pages.", True),
                ("search_meeting_notes", "检索历史会议纪要与待办行动项 / Search recurring meeting notes and action items.", True),
                ("list_project_specs", "列出产品需求规格说明书 PRD / List product specs and technical design docs.", True),
                ("get_wiki_home", "读取团队手册首页导航 / Fetch engineering handbook and wiki root directory.", True),
                ("list_templates", "查看可用文档模板清单 / List reusable page templates across databases.", True),
                ("create_page", "新建知识库页面 / Create a new Notion page under a parent page or database.", False),
                ("update_page_properties", "修改页面属性与状态字段 / Update database row properties such as status or owner.", False),
                ("append_blocks", "向页面末尾追加正文区块 / Append paragraphs, tables, or callouts to a page.", False),
                ("archive_page", "归档或软删除页面 / Archive a Notion page.", False),
                ("create_database_row", "向数据库插入一条新记录 / Insert a typed record into a Notion database.", False),
                ("add_comment", "向页面发表新评论 / Post a comment to a Notion page thread.", False),
                ("delete_block", "删除页面中的指定区块 / Delete a block permanently from a page.", False),
                ("move_page", "移动页面到新的父级目录 / Move a page to a different parent container.", False),
            ],
        )

    else:  # analytics
        _register_verbose_filler_tools(
            server,
            "analytics",
            [
                ("query_sales_metrics", "查询月度销量与区域业绩指标 / Query monthly regional sales and revenue KPIs.", True),
                ("query_margin_trends", "查询季度毛利率与成本趋势 / Query quarterly gross margin and cost breakdown.", True),
                ("list_dashboards", "列出数据看板清单 / List available analytics dashboards and owners.", True),
                ("get_dataset_schema", "查看数据表字段与口径说明 / Inspect dataset columns, units, and metric definitions.", True),
                ("run_readonly_sql", "执行只读 SQL 汇总分析 / Execute read-only analytical SQL queries with row limits.", True),
                ("detect_anomalies", "检测指标异常波动 / Detect statistical spikes and drops across time-series metrics.", True),
                ("list_scheduled_reports", "列出定时报表任务 / List scheduled weekly and monthly data digests.", True),
                ("compare_periods", "执行同比与环比周期对比 / Compare YoY and MoM performance across segments.", True),
                ("get_funnel_conversion", "查询用户转化漏斗数据 / Retrieve step-by-step funnel conversion rates.", True),
                ("list_saved_queries", "列出常用分析模板 SQL / List curated saved analytical queries.", True),
                ("get_cohort_retention", "查看留存队列分析矩阵 / Fetch weekly or monthly user cohort retention.", True),
                ("get_cost_attribution", "查询部门与项目成本分摊 / Query cost attribution across projects and teams.", True),
                ("export_csv_report", "导出查询结果为 CSV 文件 / Export analytical query output to a local CSV file.", False),
                ("create_dashboard", "新建自定义指标看板 / Create a new dashboard layout.", False),
                ("update_metric_definition", "修改指标计算口径 / Update governed metric SQL definition.", False),
                ("refresh_materialized_view", "刷新物化视图缓存 / Trigger refresh on a materialized analytical view.", False),
                ("drop_temp_table", "删除临时分析表 / Drop a temporary staging table.", False),
                ("publish_weekly_digest", "推送周报摘要到群组 / Publish an automated KPI digest.", False),
                ("upsert_budget_target", "写入预算目标值 / Upsert monthly budget targets into the planning table.", False),
                ("delete_saved_query", "删除保存的查询模板 / Delete a saved query permanently.", False),
            ],
        )

    return server


def main() -> None:
    parser = argparse.ArgumentParser(description="Synthetic bloated downstream MCP server for demos and tests.")
    parser.add_argument("--suite", choices=["github", "notion", "analytics"], required=True)
    args = parser.parse_args()
    srv = build_suite_server(args.suite)
    srv.run(transport="stdio")


if __name__ == "__main__":
    main()
