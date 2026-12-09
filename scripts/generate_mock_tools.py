"""多来源 MCP 验证数据：100 个工具、200 条检索正例及权限/域外负例。

运行 python scripts/generate_mock_tools.py。所有来源均为显式模拟配置。
"""
from __future__ import annotations

import json
from collections import Counter
from pathlib import Path
from typing import Any

from jsonschema import Draft202012Validator

PROJECT_ROOT = Path(__file__).resolve().parent.parent
OUTPUT_PATH = PROJECT_ROOT / "data" / "mock_tools_data.json"
EVAL_PATH = PROJECT_ROOT / "data" / "mock_tools_eval.json"
DATASET_VERSION = "2.0.0"
SCHEMA_URI = "https://json-schema.org/draft/2020-12/schema"
FORBIDDEN_PARAM_FIELDS = {"tenant_id", "user_id", "operator_id", "trace_id"}
DOMAIN_COUNTS = dict(web=12, files=12, code=12, database=10, knowledge=12,
                     collaboration=10, calendar=8, media=8, geo=8, ops=8)
SOURCE_PROFILES = {
    "web_search_engine": "web", "web_browser": "web",
    "files_local": "files", "files_cloud": "files",
    "code_repository": "code", "code_ci": "code",
    "database_sql": "database", "database_warehouse": "database",
    "knowledge_index": "knowledge", "knowledge_papers": "knowledge",
    "collaboration_chat": "collaboration", "collaboration_mail": "collaboration",
    "calendar_events": "calendar", "calendar_tasks": "calendar",
    "media_images": "media", "media_av": "media",
    "geo_places": "geo", "geo_routes": "geo",
    "ops_monitoring": "ops", "ops_runtime": "ops",
}
DEFAULT_SOURCES = {d: next(s for s, domain in SOURCE_PROFILES.items() if domain == d) for d in DOMAIN_COUNTS}
CONFUSION_PAIRS = [
    ("web_search", "knowledge_search"), ("web_page_fetch", "web_page_screenshot"),
    ("files_read_text", "knowledge_document_get"), ("files_search", "code_search"),
    ("files_cloud_download", "web_file_download"), ("code_issue_search", "collaboration_task_search"),
    ("code_commit_list", "code_pull_request_list"), ("database_query_readonly", "database_query_explain"),
    ("database_table_schema", "database_table_preview"), ("knowledge_paper_search", "knowledge_search"),
    ("collaboration_email_search", "collaboration_message_search"), ("collaboration_email_draft", "collaboration_email_send"),
    ("calendar_event_list", "calendar_freebusy_get"), ("calendar_event_create", "calendar_task_create"),
    ("media_image_ocr", "media_image_describe"), ("media_audio_transcribe", "media_audio_translate"),
    ("geo_geocode", "geo_reverse_geocode"), ("geo_route_driving", "geo_route_transit"),
    ("ops_logs_search", "ops_metrics_query"), ("ops_service_restart", "ops_service_status"),
]


def S(description: str, enum: list[str] | None = None) -> dict[str, Any]:
    result = {"type": "string", "description": description, "minLength": 1}
    if enum is not None:
        result["enum"] = enum
    return result


def I(description: str, maximum: int = 1000) -> dict[str, Any]:
    return {"type": "integer", "description": description, "minimum": 1, "maximum": maximum}


def B(description: str) -> dict[str, Any]:
    return {"type": "boolean", "description": description}


def A(description: str, items: dict[str, Any] | None = None) -> dict[str, Any]:
    return {"type": "array", "description": description, "items": items or S("列表项"), "minItems": 1}


def O(description: str, properties: dict[str, Any]) -> dict[str, Any]:
    return {"type": "object", "description": description, "properties": properties,
            "required": list(properties), "additionalProperties": False}


def T(name, description, properties, example, response, queries, *, source=None,
      action="read", roles=None, behavior="success", tenant_ids=None, defs=None):
    """数据构造胶水；全部 Schema/示例使用 jsonschema 校验，不执行真实业务。"""
    domain = name.split("_", 1)[0]
    schema = {"$schema": SCHEMA_URI, **O("调用参数", properties)}
    if defs:
        schema["$defs"] = defs
    return {
        "tool_name": name, "server_name": "mock_fleet", "domain": domain,
        "source_profile": source or DEFAULT_SOURCES[domain], "action": action,
        "description": description, "input_schema": schema,
        "roles": roles or ["common", "admin"], "tenant_ids": tenant_ids or [],
        "risk_level": "high" if action == "delete" or roles == ["ops", "admin"] else ("low" if action == "read" else "medium"),
        "examples": [example], "constraints": ["显式模拟工具：结果为测试夹具，无外部访问或真实副作用。"],
        "confused_with": [], "schema_version": DATASET_VERSION,
        "cacheable": action == "read" and behavior == "success",
        "cache_ttl_sec": 30 if action == "read" and behavior == "success" else 0,
        "is_enabled": True, "mock_behavior": behavior, "mock_response": response, "eval_queries": list(queries),
    }


def build_100_mock_tools() -> list[dict[str, Any]]:
    tools = [
        # 网页与公开信息：12
        T("web_search", "搜索公开网页并返回标题、链接和摘要；适合开放网络资料发现，专属知识库资料使用知识检索。",
          {"query": S("公开搜索关键词"), "max_results": I("最大结果数", 20)}, {"query": "MCP tool discovery", "max_results": 5},
          {"results": [{"title": "MCP discovery fixture", "url": "https://example.org/mcp", "snippet": "模拟公开资料摘要"}]},
          ("上网查找 MCP 工具发现资料", "Search public websites about MCP discovery")),
        T("web_news_search", "搜索新闻条目及发布时间和来源；适合事件报道检索，普通网页资料使用网页搜索。",
          {"query": S("新闻关键词"), "days": I("最近天数", 30)}, {"query": "人工智能", "days": 7},
          {"articles": [{"title": "AI fixture news", "published_at": "2026-12-01T08:00:00Z", "source": "Example News"}]},
          ("找最近一周人工智能相关新闻", "Find recent AI news articles")),
        T("web_page_fetch", "读取指定网页 URL 的正文和标题；适合已知链接的内容提取，页面截图和按钮交互使用对应浏览器工具。",
          {"url": S("完整网页地址；用于提取页面标题、正文、规范链接以及页面内的主要超链接信息。该字段刻意保留超过八十个字符的完整说明，用于验证网关精简 Schema 的描述截断，并允许通过 describe_tool 获取完整参数说明、适用范围与调用示例。"), "format": S("正文格式", ["text", "markdown"])},
          {"url": "https://example.org/mcp", "format": "markdown"}, {"title": "MCP fixture", "content": "# MCP\n工具可按需发现并调用。"},
          ("读取这个链接的网页正文", "Fetch the text of a known web page"), source="web_browser"),
        T("web_page_screenshot", "为指定网页生成可视截图并返回图片引用；适合检查页面布局，文本提取使用网页正文读取。",
          {"url": S("网页地址"), "full_page": B("是否截取整页")}, {"url": "https://example.org", "full_page": True},
          {"image_ref": "mock://screenshots/page.png", "width": 1280, "height": 900},
          ("给这个网页截一张完整图片", "Capture a full page screenshot"), source="web_browser"),
        T("web_links_extract", "提取网页超链接和锚文本；适合整理页面引用列表，限制在单页内，不递归抓取网站。",
          {"url": S("网页地址")}, {"url": "https://example.org"}, {"links": [{"text": "Docs", "url": "https://example.org/docs"}]},
          ("列出页面中的超链接", "Extract hyperlinks from this page"), source="web_browser"),
        T("web_site_crawl", "从入口抓取有限数量的同站页面正文；适合小规模站点采集，单页内容使用正文提取。",
          {"start_url": S("站点入口"), "max_pages": I("页面上限", 10)}, {"start_url": "https://example.org/docs", "max_pages": 3},
          {"pages": [{"url": "https://example.org/docs", "text": "模拟站点文档"}], "crawled_count": 1},
          ("采集这个文档站的三个页面", "Crawl a small documentation website"), source="web_browser"),
        T("web_page_click", "在浏览器页面点击指定元素并返回状态；适合需要交互的网页，静态内容读取使用正文工具。",
          {"url": S("页面地址"), "selector": S("CSS 选择器")}, {"url": "https://example.org", "selector": "button.next"},
          {"clicked": True, "page_title": "Next fixture page"}, ("点击网页的下一页按钮", "Click a button on a browser page"), source="web_browser", action="write"),
        T("web_page_form_fill", "按选择器列表填写网页表单字段；适合表单交互验证，仅填写字段，保持表单未提交。",
          {"url": S("页面地址"), "fields": A("填写项", O("字段", {"selector": S("选择器"), "value": S("填写内容")}))},
          {"url": "https://example.org/form", "fields": [{"selector": "#name", "value": "Demo"}]}, {"filled_fields": 1, "submitted": False},
          ("在网页表单中填写姓名", "Fill form fields without submitting"), source="web_browser", action="write"),
        T("web_rss_read", "读取 RSS 或 Atom 订阅源的条目和链接；适合追踪已知订阅源，发现新闻来源使用新闻搜索。",
          {"feed_url": S("订阅源地址")}, {"feed_url": "https://example.org/feed.xml"}, {"entries": [{"title": "Weekly update", "url": "https://example.org/weekly"}]},
          ("读取这个 RSS 的最新条目", "Read entries from an RSS feed")),
        T("web_file_download", "下载公开 URL 对应附件并返回资源引用；适合网页附件获取，按云盘文件 ID 下载使用云盘工具。",
          {"url": S("公开文件地址")}, {"url": "https://example.org/guide.pdf"}, {"resource_ref": "mock://downloads/guide.pdf", "size_bytes": 2048},
          ("下载这个公开 PDF 链接", "Download a file from a public URL"), source="web_browser", action="write"),
        T("web_url_metadata", "读取 URL 的标题、站点名称和元描述；适合链接预览，完整正文与截图使用对应页面工具。",
          {"url": S("网页地址")}, {"url": "https://example.org"}, {"title": "Example", "site_name": "Example Site", "description": "模拟链接预览"},
          ("获取链接预览卡片的信息", "Get URL title and metadata"), source="web_browser"),
        T("web_search_images", "按文字关键词检索公开图片和来源链接；适合寻找已有图片，创建新图片使用媒体生成。",
          {"query": S("图片关键词")}, {"query": "mountain lake"}, {"images": [{"url": "https://example.org/lake.png", "alt": "模拟山湖"}]},
          ("搜索一张山间湖泊图片", "Find existing images of a mountain lake")),

        # 文件与云盘：12
        T("files_list", "列出目录的直接子文件和子目录；适合浏览本地目录，关键词全文查找使用文件搜索。",
          {"directory": S("目录路径"), "page": I("页码"), "page_size": I("每页条数", 100)}, {"directory": "/workspace/docs", "page": 1, "page_size": 20},
          {"entries": [{"name": "guide.md", "type": "file"}], "total": 1}, ("查看 docs 目录有哪些文件", "List files in a local directory")),
        T("files_search", "按名称或内容关键字搜索本地文件路径；适合工作区资料查找，仓库代码符号使用代码搜索。",
          {"directory": S("搜索根目录"), "query": S("文件关键词")}, {"directory": "/workspace", "query": "架构"},
          {"matches": [{"path": "/workspace/docs/architecture.md", "line": 3}]}, ("在本地目录找架构设计文件", "Search local files for architecture notes")),
        T("files_read_text", "读取已知路径的文本文件；适合本地 Markdown 或日志查看，知识库文档按文档 ID 读取。",
          {"path": S("本地文本路径")}, {"path": "/workspace/docs/guide.md"}, {"content": "# 使用指南\nMCP 工具通过网关按需调用。", "encoding": "utf-8"},
          ("打开本地 guide.md 查看内容", "Read a local text file by path")),
        T("files_write_text", "写入指定路径的文本并返回修订状态；适合本地文稿保存，云文档使用协作文档更新。",
          {"path": S("目标路径"), "content": S("文本内容")}, {"path": "/workspace/notes.md", "content": "会议笔记"},
          {"status": "WRITTEN", "revision": "mock-r2"}, ("把会议笔记保存到本地文件", "Write text to a local file"), action="write"),
        T("files_move", "移动或重命名单个本地文件；适合文件整理，多个文件搬移使用批量移动工具。",
          {"source_path": S("原路径"), "destination_path": S("目标路径")}, {"source_path": "/workspace/a.md", "destination_path": "/workspace/docs/a.md"},
          {"status": "MOVED"}, ("把 a.md 移到 docs 目录", "Move or rename a local file"), action="write"),
        T("files_delete", "删除指定本地资源并返回状态；适合确定目标的文件清理，需要文件编辑角色。",
          {"path": S("待删除路径")}, {"path": "/workspace/obsolete.txt"}, {"status": "DELETED"},
          ("删除这个过期本地文件", "Delete a local file"), action="delete", roles=["editor", "admin"]),
        T("files_metadata_get", "查询文件大小、修改时间和内容类型；适合文件属性检查，正文读取使用文本文件工具。",
          {"path": S("文件路径")}, {"path": "/workspace/docs/guide.md"}, {"size_bytes": 2048, "mime_type": "text/markdown", "modified_at": "2026-12-01T08:00:00Z"},
          ("看看这个文件的大小和修改时间", "Inspect file metadata")),
        T("files_cloud_search", "按名称和摘要搜索云盘文件 ID；适合云盘资料发现，本地目录使用本地文件搜索。",
          {"query": S("云盘关键词")}, {"query": "研究笔记"}, {"files": [{"file_id": "drive-doc-01", "name": "研究笔记.md"}]},
          ("在云盘里找研究笔记", "Search cloud drive files"), source="files_cloud"),
        T("files_cloud_download", "按云盘文件 ID 下载资源；适合获取云盘文件，公开 URL 附件使用网页下载工具。",
          {"file_id": S("云盘文件 ID")}, {"file_id": "drive-doc-01"}, {"resource_ref": "mock://cloud/drive-doc-01.md"},
          ("下载云盘里 drive-doc-01 文件", "Download a cloud file by its ID"), source="files_cloud", action="write"),
        T("files_cloud_upload", "上传已有资源到云盘文件夹并返回文件 ID；适合云端归档，不生成本地源文件。",
          {"resource_ref": S("资源引用"), "folder_id": S("云盘文件夹 ID")}, {"resource_ref": "mock://notes.md", "folder_id": "folder-01"},
          {"file_id": "drive-upload-01", "status": "UPLOADED"}, ("把笔记上传到云盘文件夹", "Upload a resource to a cloud folder"), source="files_cloud", action="write"),
        T("files_share_link_create", "创建带有效期和嵌套权限范围的云盘分享链接；适合受控分享，需要按需展开权限结构。",
          {"file_id": S("云盘文件 ID"), "permissions": O("分享权限", {"access": S("访问范围", ["view", "comment"]), "expires_days": I("有效天数", 30)})},
          {"file_id": "drive-doc-01", "permissions": {"access": "view", "expires_days": 7}}, {"share_url": "https://example.org/mock/share/01"},
          ("创建七天有效的云盘只读分享链接", "Create an expiring cloud file share link"), source="files_cloud", action="write"),
        T("files_batch_move", "按原路径和目标路径映射批量移动文件；适合多文件整理，单文件移动可使用普通移动工具。",
          {"moves": A("移动列表", O("移动项", {"source_path": S("原路径"), "destination_path": S("目标路径")}))},
          {"moves": [{"source_path": "/workspace/a.txt", "destination_path": "/workspace/archive/a.txt"}]}, {"status": "MOVED", "moved_count": 1},
          ("把一批文件按路径列表移动", "Batch move files with path mappings"), action="write"),

        # 代码仓库与开发：12
        T("code_repository_search", "按仓库名称和说明搜索项目；适合定位代码仓库，仓库内部源码匹配使用代码搜索。",
          {"query": S("仓库关键词")}, {"query": "mcp gateway"}, {"repositories": [{"repository": "demo/mcp-gateway", "description": "模拟 MCP 网关"}]},
          ("找一个 MCP 网关代码仓库", "Find repositories implementing an MCP gateway")),
        T("code_search", "在指定仓库搜索源代码与符号并返回文件位置；适合函数定位，普通本地资料使用文件搜索。",
          {"repository": S("owner/repo"), "query": S("符号关键词")}, {"repository": "demo/mcp-gateway", "query": "search_tools"},
          {"matches": [{"path": "gateway/retriever.py", "line": 115, "symbol": "search_tools"}]}, ("在仓库里定位 search_tools 函数", "Search a repository for a function definition")),
        T("code_file_get", "按仓库、路径与分支读取版本化源文件；适合代码审查，本地工作区路径使用文件读取。",
          {"repository": S("owner/repo"), "path": S("仓库路径"), "ref": S("分支或提交")}, {"repository": "demo/mcp-gateway", "path": "README.md", "ref": "main"},
          {"content": "# Demo MCP Gateway", "sha": "mock-file-sha"}, ("读取 main 分支的 README", "Read a repository file at a revision")),
        T("code_issue_search", "搜索仓库 issue 及其状态；适合缺陷和需求追踪，团队看板任务使用协作任务搜索。",
          {"repository": S("owner/repo"), "query": S("问题单关键词")}, {"repository": "demo/mcp-gateway", "query": "timeout"},
          {"issues": [{"number": 42, "title": "MCP timeout", "state": "open"}]}, ("查仓库里关于超时的 issue", "Search repository issues about timeouts")),
        T("code_issue_create", "在代码仓库创建标题和正文明确的 issue；适合记录缺陷，需要开发者角色，不提交代码改动。",
          {"repository": S("owner/repo"), "title": S("标题"), "body": S("正文")}, {"repository": "demo/mcp-gateway", "title": "Timeout", "body": "请求超时复现"},
          {"number": 43, "state": "open"}, ("给仓库提交一个缺陷 issue", "Create a repository issue"), action="write", roles=["developer", "admin"]),
        T("code_pull_request_list", "列出仓库拉取请求及合并状态；适合检查待审查改动，已提交历史使用提交列表。",
          {"repository": S("owner/repo"), "state": S("状态", ["open", "closed", "all"])}, {"repository": "demo/mcp-gateway", "state": "open"},
          {"pull_requests": [{"number": 7, "title": "Tool discovery", "state": "open"}]}, ("列出仓库尚未合并的 PR", "List open pull requests")),
        T("code_pull_request_diff", "读取指定拉取请求的文件差异；适合审查具体改动，不返回完整仓库提交历史。",
          {"repository": S("owner/repo"), "number": I("PR 编号")}, {"repository": "demo/mcp-gateway", "number": 7},
          {"files": [{"path": "gateway.py", "patch": "+def search_tools(): ..."}]}, ("查看第七号 PR 修改了什么代码", "Get the diff of a pull request")),
        T("code_commit_list", "列出指定分支的提交摘要；适合查看版本历史，待合并变更使用拉取请求列表。",
          {"repository": S("owner/repo"), "ref": S("分支")}, {"repository": "demo/mcp-gateway", "ref": "main"},
          {"commits": [{"sha": "mock-c1", "message": "Add discovery"}]}, ("看看 main 分支最近的提交", "List commit history on main")),
        T("code_branch_create", "从已有分支创建开发分支；适合启动独立改动，需要开发者权限。",
          {"repository": S("owner/repo"), "branch": S("新分支"), "base": S("起始分支")}, {"repository": "demo/mcp-gateway", "branch": "feature/discovery", "base": "main"},
          {"status": "CREATED"}, ("从 main 创建开发分支", "Create a repository branch"), action="write", roles=["developer", "admin"]),
        T("code_branch_delete", "删除指定非保护开发分支；适合清理过期分支，需要开发者权限。",
          {"repository": S("owner/repo"), "branch": S("分支")}, {"repository": "demo/mcp-gateway", "branch": "feature/old"},
          {"status": "DELETED"}, ("清理仓库旧开发分支", "Delete an obsolete repository branch"), action="delete", roles=["developer", "admin"]),
        T("code_workflow_runs", "列出 CI 工作流运行记录和状态；适合排查构建失败，线上部署状态使用运维工具。",
          {"repository": S("owner/repo"), "workflow": S("工作流")}, {"repository": "demo/mcp-gateway", "workflow": "tests"},
          {"runs": [{"run_id": "run-01", "conclusion": "success"}]}, ("查测试工作流最近的构建记录", "List CI workflow runs"), source="code_ci"),
        T("code_workflow_dispatch", "触发指定分支上的 CI 工作流；适合重新构建，需要开发者权限，不重启运行服务。",
          {"repository": S("owner/repo"), "workflow": S("工作流"), "ref": S("分支")}, {"repository": "demo/mcp-gateway", "workflow": "tests", "ref": "main"},
          {"run_id": "run-02", "status": "QUEUED"}, ("手动运行 main 分支的 CI 测试", "Dispatch a CI workflow"), source="code_ci", action="write", roles=["developer", "admin"]),

        # 数据库与分析：10
        T("database_connections_list", "列出数据库连接名与引擎类型；适合选择分析来源，返回公开连接标识，不返回凭据。",
          {}, {}, {"connections": [{"name": "analytics", "engine": "postgresql"}]}, ("有哪些数据库连接可供查询", "List available database connections")),
        T("database_tables_list", "列出指定数据库的表名和说明；适合数据结构探索，表内记录使用预览或查询。",
          {"connection": S("连接名")}, {"connection": "analytics"}, {"tables": [{"name": "events", "description": "行为事件"}]},
          ("列出 analytics 库有哪些表", "List tables in a database")),
        T("database_table_schema", "读取表字段类型、主键和约束；适合编写查询前理解结构，实际记录取值使用表预览。",
          {"connection": S("连接名"), "table": S("表名")}, {"connection": "analytics", "table": "events"},
          {"columns": [{"name": "event_id", "type": "text", "primary_key": True}]}, ("events 表有哪些字段和类型", "Inspect a table schema")),
        T("database_table_preview", "读取数据表有限行样例；适合了解字段实际取值，列类型和约束使用表结构查询。",
          {"connection": S("连接名"), "table": S("表名"), "limit": I("预览行数", 20)}, {"connection": "analytics", "table": "events", "limit": 5},
          {"rows": [{"event_id": "evt-01", "event_type": "search"}]}, ("预览 events 表前五行数据", "Preview sample rows from a table")),
        T("database_query_readonly", "运行只读 SQL 并返回结果集；适合分析记录，需要分析角色，执行计划使用 explain 工具。",
          {"connection": S("连接名"), "sql": S("只读 SELECT")}, {"connection": "analytics", "sql": "SELECT COUNT(*) FROM events"},
          {"rows": [{"count": 120}], "row_count": 1}, ("用 SQL 统计 events 总行数", "Run a read only SQL query"), roles=["analyst", "admin"]),
        T("database_query_explain", "获取查询执行计划和估计成本；适合 SQL 性能分析，需要分析角色，不返回业务结果集。",
          {"connection": S("连接名"), "sql": S("待分析 SELECT")}, {"connection": "analytics", "sql": "SELECT * FROM events"},
          {"plan": {"node_type": "Seq Scan", "estimated_cost": 12.5}}, ("分析这条 SQL 的执行计划", "Explain the execution plan of a query"), roles=["analyst", "admin"]),
        T("database_table_export", "导出表记录为结构化数据；本夹具刻意返回大结果，用于验证结果大小和上下文治理。",
          {"connection": S("连接名"), "table": S("表名")}, {"connection": "analytics", "table": "events"},
          {"rows": [{"event_id": "evt-01", "detail": "模拟导出记录"}]}, ("导出 events 表供后续分析", "Export a database table"), source="database_warehouse", roles=["analyst", "admin"], behavior="large_result"),
        T("database_metric_aggregate", "按指标和日期区间聚合数值；适合读取预定义分析指标，原始明细使用 SQL。",
          {"metric": S("指标名"), "start_date": S("开始日期"), "end_date": S("结束日期")}, {"metric": "active_users", "start_date": "2026-12-01", "end_date": "2026-12-07"},
          {"metric": "active_users", "value": 3200}, ("统计这周活跃用户指标", "Aggregate a predefined analytics metric"), source="database_warehouse"),
        T("database_saved_query_list", "列出可复用查询名与说明；适合发现已有报表逻辑，不执行或修改查询。",
          {"folder": S("查询文件夹")}, {"folder": "usage"}, {"queries": [{"query_id": "q-01", "name": "每日检索量"}]},
          ("看看有哪些保存好的分析查询", "List saved analytical queries"), source="database_warehouse"),
        T("database_dashboard_get", "按看板 ID 读取图表和指标摘要；适合查看已有分析看板，不创建新 SQL。",
          {"dashboard_id": S("看板 ID")}, {"dashboard_id": "dash-01"}, {"title": "工具使用情况", "panels": [{"name": "调用量", "value": 120}]},
          ("打开工具使用分析看板", "Get an analytics dashboard"), source="database_warehouse"),

        # 知识库与研究资料：12
        T("knowledge_search", "检索已索引知识集合中的段落与引用；适合专属资料问答，公开网络资料使用网页搜索。",
          {"query": S("知识问题"), "collection": S("集合名")}, {"query": "如何发现 MCP 工具", "collection": "engineering"},
          {"hits": [{"document_id": "kb-doc-01", "text": "先检索工具再按需展开参数。", "score": 0.91}]},
          ("在知识库里找工具发现设计说明", "Search the indexed knowledge base for tool discovery")),
        T("knowledge_document_get", "按知识库文档 ID 读取全文；适合展开已召回资料，本地文件使用路径读取。",
          {"document_id": S("知识文档 ID")}, {"document_id": "kb-doc-01"}, {"title": "工具发现设计", "content": "检索、按需展开、统一调用。"},
          ("展开 kb-doc-01 的全文", "Read a knowledge document by its ID")),
        T("knowledge_collections_list", "列出知识集合和文档数量；适合选择检索范围，不读取文档全文。",
          {}, {}, {"collections": [{"name": "engineering", "document_count": 12}]}, ("知识库有哪些集合", "List indexed knowledge collections")),
        T("knowledge_document_ingest", "把已有资源提交到知识集合并返回摄取任务；适合新增索引资料，需要编辑权限。",
          {"resource_ref": S("资源引用"), "collection": S("集合名")}, {"resource_ref": "mock://guide.pdf", "collection": "engineering"},
          {"job_id": "ingest-01", "status": "QUEUED"}, ("把这份 PDF 加入工程知识库", "Ingest a document into a knowledge collection"), action="write", roles=["editor", "admin"]),
        T("knowledge_document_delete", "从集合移除文档及索引；适合撤下过期资料，需要编辑角色，本地源文件保持独立。",
          {"document_id": S("文档 ID")}, {"document_id": "kb-old-01"}, {"status": "DELETED"},
          ("从知识库移除过期文档", "Delete a document from the search index"), action="delete", roles=["editor", "admin"]),
        T("knowledge_chunk_neighbors", "读取知识片段的相邻段落；适合补齐引用上下文，不执行全库语义检索。",
          {"chunk_id": S("片段 ID")}, {"chunk_id": "chunk-01"}, {"previous": "工具元数据注册。", "next": "调用结果统一治理。"},
          ("补充这个检索片段前后上下文", "Get neighboring chunks around a retrieved passage")),
        T("knowledge_citation_resolve", "将引用 ID 解析为文档出处、页码和资源；适合核查来源，不生成新的研究结论。",
          {"citation_id": S("引用 ID")}, {"citation_id": "cite-01"}, {"document_id": "kb-doc-01", "page": 3, "resource_ref": "mock://guide.pdf"},
          ("这条引用对应文档哪一页", "Resolve a citation to its document source")),
        T("knowledge_paper_search", "搜索论文标题、摘要和作者；适合学术资料发现，内部资料使用普通知识检索。",
          {"query": S("学术关键词")}, {"query": "agent tool retrieval"}, {"papers": [{"paper_id": "paper-01", "title": "Tool Retrieval Fixture", "authors": ["Demo Researcher"]}]},
          ("查找 Agent 工具检索相关论文", "Find research papers about agent tool retrieval"), source="knowledge_papers"),
        T("knowledge_paper_details", "按论文 ID 获取摘要和出版元数据；适合阅读已发现论文，不执行关键词搜索。",
          {"paper_id": S("论文 ID")}, {"paper_id": "paper-01"}, {"title": "Tool Retrieval Fixture", "abstract": "模拟工具检索研究摘要。", "year": 2026},
          ("查看 paper-01 的摘要和作者", "Get metadata for a known research paper"), source="knowledge_papers"),
        T("knowledge_paper_references", "列出论文引用的参考文献；适合追溯早期来源，后续研究使用施引论文列表。",
          {"paper_id": S("论文 ID")}, {"paper_id": "paper-01"}, {"references": [{"paper_id": "paper-ref-01", "title": "Earlier Research"}]},
          ("这篇论文引用了哪些文献", "List references cited by a paper"), source="knowledge_papers"),
        T("knowledge_paper_citations", "列出引用本论文的后续研究；适合跟踪研究影响，论文自身引用使用参考文献列表。",
          {"paper_id": S("论文 ID")}, {"paper_id": "paper-01"}, {"citations": [{"paper_id": "paper-followup-01", "title": "Follow-up Study"}]},
          ("哪些后续论文引用了它", "Find papers that cite this study"), source="knowledge_papers"),
        T("knowledge_private_search", "检索租户专属私有知识集合；本夹具仅向 t_demo 开放，用于验证同角色跨租户可见性。",
          {"query": S("私有资料关键词")}, {"query": "项目方案"}, {"hits": [{"document_id": "private-01", "text": "模拟私有方案"}]},
          ("在本租户私有知识库查项目方案", "Search this tenant's private collection"), tenant_ids=["t_demo"]),

        # 协作与消息：10
        T("collaboration_message_search", "按关键词搜索团队聊天与频道；适合聊天记录查找，邮件往来使用邮箱搜索。",
          {"query": S("聊天关键词"), "channel": S("频道")}, {"query": "架构评审", "channel": "engineering"},
          {"messages": [{"message_id": "msg-01", "text": "周三进行架构评审"}]}, ("找工程频道讨论架构评审的聊天", "Search team chat messages")),
        T("collaboration_message_send", "向协作频道发送文本通知；适合团队消息，需要编辑角色，电子邮件使用邮件工具。",
          {"channel": S("频道"), "text": S("内容")}, {"channel": "engineering", "text": "评审开始"}, {"message_id": "msg-02", "status": "SENT"},
          ("在工程频道通知评审开始", "Send a message to a team channel"), action="write", roles=["editor", "admin"]),
        T("collaboration_channels_list", "列出可见频道及主题；适合选择聊天范围，不读取历史消息。",
          {}, {}, {"channels": [{"name": "engineering", "topic": "工程协作"}]}, ("有哪些可用团队频道", "List visible collaboration channels")),
        T("collaboration_email_search", "按发件人或主题搜索邮箱邮件；适合查找邮件往来，团队聊天使用消息检索。",
          {"query": S("邮箱查询条件")}, {"query": "subject:评审"}, {"emails": [{"message_id": "mail-01", "subject": "架构评审", "from": "demo@example.org"}]},
          ("在邮箱找架构评审邀请邮件", "Search emails about an architecture review"), source="collaboration_mail"),
        T("collaboration_email_read", "按邮件 ID 读取正文和附件摘要；适合展开已找到邮件，不搜索其他邮件。",
          {"message_id": S("邮件 ID")}, {"message_id": "mail-01"}, {"subject": "架构评审", "body": "请于周三参加评审。", "attachments": []},
          ("打开 mail-01 看完整邮件", "Read an email by message ID"), source="collaboration_mail"),
        T("collaboration_email_draft", "创建包含收件人和正文的邮件草稿；适合准备待审阅邮件，保存为未发送状态。",
          {"to": A("收件人列表"), "subject": S("主题"), "body": S("正文")}, {"to": ["demo@example.org"], "subject": "评审", "body": "请参加评审。"},
          {"draft_id": "draft-01", "status": "DRAFT"}, ("写一封评审邀请先存邮件草稿", "Create an unsent email draft"), source="collaboration_mail", action="write"),
        T("collaboration_email_send", "发送已有邮件草稿并返回投递状态；适合明确发送指定草稿，需要编辑角色。",
          {"draft_id": S("草稿 ID")}, {"draft_id": "draft-01"}, {"message_id": "mail-02", "status": "SENT"},
          ("发送草稿 draft-01", "Send an existing email draft"), source="collaboration_mail", action="write", roles=["editor", "admin"]),
        T("collaboration_document_get", "读取协作云文档及版本号；适合共享文稿查看，本地路径和知识库引用使用对应读取工具。",
          {"document_id": S("云文档 ID")}, {"document_id": "space-doc-01"}, {"title": "评审纪要", "content": "工具按需披露。", "revision": "r1"},
          ("打开协作空间评审纪要", "Read a shared workspace document")),
        T("collaboration_document_update", "按预期版本更新云文档正文；适合共享编辑，需要编辑角色，使用版本号识别并发修改。",
          {"document_id": S("云文档 ID"), "revision": S("预期版本"), "content": S("新正文")}, {"document_id": "space-doc-01", "revision": "r1", "content": "更新后的纪要"},
          {"revision": "r2", "status": "UPDATED"}, ("更新共享评审纪要正文", "Update a shared document at a known revision"), action="write", roles=["editor", "admin"]),
        T("collaboration_task_search", "搜索团队看板任务的负责人和进度；适合协作事项追踪，代码缺陷使用仓库 issue 搜索。",
          {"query": S("任务关键词")}, {"query": "评审准备"}, {"tasks": [{"task_id": "task-01", "title": "评审准备", "status": "in_progress"}]},
          ("查团队看板评审准备任务进度", "Search team project tasks")),

        # 日历与个人任务：8
        T("calendar_calendars_list", "查看指定日历标识的可用性；日历名称超过十项，用于验证枚举按需展开。",
          {"calendar_name": S("日历名称", ["primary", "work", "personal", "study", "travel", "family", "health", "birthdays", "holidays", "projects", "reminders", "archive"])},
          {"calendar_name": "primary"}, {"calendars": [{"calendar_id": "primary", "name": "主要日历"}]},
          ("看看主要日历是否可用", "Inspect available calendar identifiers")),
        T("calendar_event_list", "列出日期范围内的事件和标题；适合查看日程，只有忙闲需要时使用忙闲查询。",
          {"calendar_id": S("日历 ID"), "start_date": S("开始日期"), "end_date": S("结束日期")}, {"calendar_id": "primary", "start_date": "2026-12-08", "end_date": "2026-12-09"},
          {"events": [{"event_id": "event-01", "title": "架构评审", "start": "2026-12-08T10:00:00+08:00"}]}, ("查看明天的日历事件", "List calendar events in a date range")),
        T("calendar_event_get", "按事件 ID 获取会议详情和参与者；适合展开已知会议，不搜索其他日程。",
          {"event_id": S("事件 ID")}, {"event_id": "event-01"}, {"title": "架构评审", "location": "线上", "attendees": ["demo@example.org"]},
          ("查看 event-01 的会议详情", "Get details of a known calendar event")),
        T("calendar_freebusy_get", "查询多个日历的忙闲区间；适合安排会议，不返回会议标题与正文。",
          {"calendar_ids": A("日历列表"), "start": S("开始时间"), "end": S("结束时间")}, {"calendar_ids": ["primary"], "start": "2026-12-08T09:00:00+08:00", "end": "2026-12-08T18:00:00+08:00"},
          {"busy": [{"start": "2026-12-08T10:00:00+08:00", "end": "2026-12-08T11:00:00+08:00"}]}, ("查明天上午什么时候有空开会", "Check calendar availability without event details")),
        T("calendar_event_create", "创建开始结束时间明确的日历事件；适合会议预约，只有截止日的待办使用任务创建。",
          {"calendar_id": S("日历 ID"), "title": S("标题"), "start": S("开始时间"), "end": S("结束时间")},
          {"calendar_id": "primary", "title": "架构评审", "start": "2026-12-08T10:00:00+08:00", "end": "2026-12-08T11:00:00+08:00"},
          {"event_id": "event-new-01", "status": "CREATED"}, ("安排明天十点到十一点评审会议", "Create a calendar meeting with start and end times"), action="write"),
        T("calendar_event_cancel", "取消指定事件并返回状态；适合撤销已知预约，必须提供目标事件 ID。",
          {"event_id": S("事件 ID")}, {"event_id": "event-01"}, {"status": "CANCELLED"},
          ("取消 event-01 的会议安排", "Cancel a known calendar event"), action="write"),
        T("calendar_task_create", "创建带截止日期的个人待办；适合记录待完成事项，有时间段的会议使用事件创建。",
          {"title": S("待办标题"), "due_date": S("截止日期")}, {"title": "准备评审材料", "due_date": "2026-12-08"}, {"task_id": "todo-01", "status": "OPEN"},
          ("加一个明天截止的准备材料待办", "Create a personal task with a due date"), source="calendar_tasks", action="write"),
        T("calendar_task_complete", "将个人待办标为完成；适合关闭已完成事项，不取消日历会议。",
          {"task_id": S("待办 ID")}, {"task_id": "todo-01"}, {"status": "COMPLETED"},
          ("把 todo-01 标记完成", "Mark a personal task complete"), source="calendar_tasks", action="write"),

        # 多媒体：8
        T("media_image_ocr", "提取图片可见文字和文本区域；适合扫描文档识字，场景理解使用图像描述。",
          {"image_ref": S("图片引用")}, {"image_ref": "mock://scan.png"}, {"text": "MCP 架构验证", "blocks": [{"text": "MCP", "bbox": [10, 10, 80, 30]}]},
          ("识别这张扫描图里的文字", "Extract text from an image with OCR")),
        T("media_image_describe", "描述图片的对象、布局和场景；适合视觉理解，精确文字转录使用 OCR。",
          {"image_ref": S("图片引用")}, {"image_ref": "mock://diagram.png"}, {"caption": "包含检索、网关和工具节点的流程图。"},
          ("描述这张图片画了什么", "Describe the scene in an image")),
        T("media_image_generate", "按文字要求生成图片引用；适合图像生成流程验证，寻找已有图片使用公开图片搜索。",
          {"prompt": S("生成要求"), "size": S("尺寸", ["square", "landscape", "portrait"])}, {"prompt": "山间湖泊", "size": "landscape"}, {"image_ref": "mock://generated/lake.png"},
          ("生成一张山间湖泊风景图", "Generate a new landscape image"), action="write"),
        T("media_image_edit", "按区域和文字要求编辑已有图片；区域通过 Schema 引用定义，需按需展开完整参数。",
          {"image_ref": S("原图引用"), "instruction": S("编辑要求"), "region": {"$ref": "#/$defs/region"}},
          {"image_ref": "mock://photo.png", "instruction": "背景改成蓝色", "region": {"x": 1, "y": 1, "width": 20, "height": 20}},
          {"image_ref": "mock://edited/photo.png"}, ("修改图片指定区域背景", "Edit a selected region of an existing image"), action="write",
          defs={"region": O("编辑区域", {"x": I("横坐标"), "y": I("纵坐标"), "width": I("宽度"), "height": I("高度")})}),
        T("media_audio_transcribe", "把音频转录成原语言文字和时间片段；适合录音记录，跨语言理解使用音频翻译。",
          {"audio_ref": S("音频引用")}, {"audio_ref": "mock://meeting.wav"}, {"text": "今天讨论工具检索。", "language": "zh", "segments": [{"start": 0.0, "end": 2.0, "text": "今天讨论工具检索。"}]},
          ("把会议录音转成原文文字", "Transcribe audio in its original language"), source="media_av"),
        T("media_audio_translate", "把语音翻译为指定语言文字；适合跨语言理解，保留原语言记录使用转录。",
          {"audio_ref": S("音频引用"), "target_language": S("目标语言", ["zh", "en", "ja"])}, {"audio_ref": "mock://meeting.wav", "target_language": "en"},
          {"text": "Today we discuss tool retrieval.", "target_language": "en"}, ("把中文录音翻译成英语", "Translate audio speech into English"), source="media_av"),
        T("media_video_transcribe", "提取视频语音字幕和时间段；本夹具固定较长延迟，用于验证超时与取消处理。",
          {"video_ref": S("视频引用")}, {"video_ref": "mock://meeting.mp4"}, {"subtitles": [{"start": 0.0, "end": 2.0, "text": "工具发现"}]},
          ("提取这段视频的字幕", "Transcribe speech from a video"), source="media_av", behavior="slow"),
        T("media_text_to_speech", "把文本转换为指定音色的音频引用；适合朗读流程，已有音频识字使用转录。",
          {"text": S("文本"), "voice": S("音色", ["neutral", "warm", "clear"])}, {"text": "欢迎使用工具网关", "voice": "neutral"},
          {"audio_ref": "mock://speech/welcome.wav", "duration_seconds": 3.0}, ("把欢迎词转成语音", "Convert text to speech"), source="media_av", action="write"),

        # 地理位置：8
        T("geo_geocode", "将文字地址转换为经纬度；适合地址定位，坐标转地址使用逆地理编码。",
          {"address": S("地址")}, {"address": "深圳市民中心"}, {"latitude": 22.5431, "longitude": 114.0579},
          ("把深圳市民中心地址转成坐标", "Geocode an address into coordinates")),
        T("geo_reverse_geocode", "把经纬度转换为可读地址；适合识别位置，地址转坐标使用地理编码。",
          {"latitude": {"type": "number", "minimum": -90, "maximum": 90}, "longitude": {"type": "number", "minimum": -180, "maximum": 180}},
          {"latitude": 22.5431, "longitude": 114.0579}, {"address": "深圳市福田区市民中心附近"},
          ("这个经纬度对应什么地址", "Reverse geocode coordinates to an address")),
        T("geo_places_search", "按名称和城市搜索地点地址；适合寻找场所，周边距离搜索使用附近设施检索。",
          {"query": S("地点名称"), "city": S("城市")}, {"query": "图书馆", "city": "深圳"}, {"places": [{"place_id": "place-01", "name": "深圳图书馆"}]},
          ("搜索深圳的图书馆地点", "Search for named places in a city")),
        T("geo_nearby_search", "在中心位置的半径内查找设施；适合找周边场所，已知名称定位使用地点搜索。",
          {"location": S("中心位置"), "category": S("设施类别"), "radius_meters": I("半径米数", 10000)}, {"location": "22.5431,114.0579", "category": "cafe", "radius_meters": 1000},
          {"places": [{"place_id": "cafe-01", "name": "Example Cafe", "distance_meters": 300}]}, ("查附近一公里的咖啡店", "Find cafes near a location")),
        T("geo_place_details", "按地点 ID 读取地址、营业时间与联系方式；适合展开已找到场所，不搜索其他地点。",
          {"place_id": S("地点 ID")}, {"place_id": "place-01"}, {"name": "深圳图书馆", "opening_hours": "09:00-21:00", "address": "深圳市福田区"},
          ("看看 place-01 的营业时间", "Get details and hours for a known place")),
        T("geo_route_driving", "规划两地驾车路线并返回距离和耗时；适合自驾，公共交通换乘使用公交路线工具。",
          {"origin": S("起点"), "destination": S("终点")}, {"origin": "深圳北站", "destination": "深圳图书馆"},
          {"distance_meters": 12000, "duration_minutes": 25, "mode": "driving"}, ("开车从深圳北站到图书馆要多久", "Plan a driving route between two places"), source="geo_routes"),
        T("geo_route_transit", "规划两地公共交通路线和换乘；适合公交地铁出行，自驾使用驾车路线。",
          {"origin": S("起点"), "destination": S("终点")}, {"origin": "深圳北站", "destination": "深圳图书馆"},
          {"duration_minutes": 35, "steps": ["地铁四号线", "步行"], "mode": "transit"}, ("坐地铁从深圳北站到图书馆怎么走", "Plan a public transit route with transfers"), source="geo_routes"),
        T("geo_distance_matrix", "批量计算多个起终点距离与耗时矩阵；适合比较位置组合，不返回逐步导航。",
          {"origins": A("起点列表"), "destinations": A("终点列表")}, {"origins": ["深圳北站"], "destinations": ["深圳图书馆"]},
          {"matrix": [[{"distance_meters": 12000, "duration_minutes": 25}]]}, ("比较多个起点到目的地的距离矩阵", "Compute a travel distance matrix"), source="geo_routes"),

        # 运维与可观测性：8
        T("ops_service_status", "读取服务健康状态和实例数量；适合可用性检查，重启操作使用运维写工具。",
          {"service": S("服务名")}, {"service": "search-api"}, {"status": "HEALTHY", "replicas": 2},
          ("检查 search-api 是否健康", "Get service health and replica status")),
        T("ops_metrics_query", "查询数值型监控时间序列；适合延迟与错误率分析，逐条日志文本使用日志搜索。",
          {"service": S("服务名"), "metric": S("指标"), "minutes": I("最近分钟数", 1440)}, {"service": "search-api", "metric": "latency_p95", "minutes": 30},
          {"series": [{"timestamp": "2026-12-01T08:00:00Z", "value": 120.0}]}, ("看 search-api 半小时 P95 延迟", "Query service latency metrics")),
        T("ops_logs_search", "按服务和关键词检索日志文本；适合异常排查，数值监控趋势使用指标查询。",
          {"service": S("服务名"), "query": S("日志关键词")}, {"service": "search-api", "query": "timeout"},
          {"logs": [{"level": "ERROR", "message": "downstream timeout", "trace_id": "mock-trace-01"}]}, ("查 search-api 超时错误日志", "Search service logs for timeout errors")),
        T("ops_trace_get", "按业务链路 ID 读取调用跨度与耗时；适合分析单次请求，关键字日志使用日志检索。",
          {"trace_id_filter": S("要查询的链路 ID，区别于网关保留 trace_id")}, {"trace_id_filter": "mock-trace-01"},
          {"spans": [{"name": "gateway.search", "duration_ms": 35}, {"name": "mcp.call", "duration_ms": 80}]}, ("展开 mock-trace-01 的调用链", "Get distributed trace spans by ID")),
        T("ops_alerts_list", "列出服务活跃告警和严重程度；适合查看故障提示，不修改告警规则。",
          {"service": S("服务名")}, {"service": "search-api"}, {"alerts": [{"name": "High latency", "severity": "warning"}]},
          ("看看 search-api 当前有哪些告警", "List active monitoring alerts")),
        T("ops_service_restart", "重启指定环境中的服务并返回任务状态；适合运维处置，需要 ops 角色，查看健康使用状态查询。",
          {"service": S("服务名"), "environment": S("环境", ["development", "staging"])}, {"service": "search-api", "environment": "staging"},
          {"status": "RESTARTED", "operation_id": "restart-01"}, ("重启 staging 环境的 search-api", "Restart a service in the staging environment"), source="ops_runtime", action="write", roles=["ops", "admin"]),
        T("ops_deployment_status", "查询部署任务状态；本夹具固定抛出模拟下游异常，用于验证错误透传和失败记录。",
          {"deployment_id": S("部署 ID")}, {"deployment_id": "deploy-unavailable"}, {"error_code": "MOCK_DOWNSTREAM_UNAVAILABLE"},
          ("查询 deploy-unavailable 部署进度", "Get the status of a deployment"), source="ops_runtime", roles=["ops", "admin"], behavior="error"),
        T("ops_config_get", "读取服务公开运行配置；适合排查环境设置，仅含模拟非敏感值，需要 ops 角色。",
          {"service": S("服务名"), "key": S("配置项")}, {"service": "search-api", "key": "request_timeout_seconds"}, {"value": 30},
          ("查看 search-api 的超时配置", "Read a non secret service configuration value"), source="ops_runtime", roles=["ops", "admin"]),
    ]
    by_name = {t["tool_name"]: t for t in tools}
    for left, right in CONFUSION_PAIRS:
        by_name[left]["confused_with"].append(right)
        by_name[right]["confused_with"].append(left)
    return tools


def validate_tools(tools: list[dict[str, Any]]) -> None:
    if len(tools) != 100 or len({t["tool_name"] for t in tools}) != 100:
        raise ValueError("必须包含 100 个唯一工具")
    if Counter(t["domain"] for t in tools) != DOMAIN_COUNTS:
        raise ValueError("能力域配比不符合 DOMAIN_COUNTS")
    by_name = {t["tool_name"]: t for t in tools}
    for t in tools:
        name, schema = t["tool_name"], t["input_schema"]
        if t["server_name"] != "mock_fleet" or SOURCE_PROFILES.get(t["source_profile"]) != t["domain"]:
            raise ValueError(f"{name} 服务或模拟来源配置无效")
        if t["action"] not in {"read", "write", "delete"} or not t["roles"] or "admin" not in t["roles"]:
            raise ValueError(f"{name} 动作或权限无效")
        if t["mock_behavior"] not in {"success", "error", "slow", "large_result"}:
            raise ValueError(f"{name} 模拟行为无效")
        if t["risk_level"] not in {"low", "medium", "high"} or t["schema_version"] != DATASET_VERSION:
            raise ValueError(f"{name} 风险标签或版本无效")
        if t["action"] != "read" and t["cacheable"]:
            raise ValueError(f"{name} 写操作不能缓存")
        if schema.get("$schema") != SCHEMA_URI or schema.get("additionalProperties") is not False:
            raise ValueError(f"{name} 需要严格的 Schema 2020-12")
        if set(schema.get("properties", {})) & FORBIDDEN_PARAM_FIELDS:
            raise ValueError(f"{name} 含网关保留参数")
        Draft202012Validator.check_schema(schema)
        if not t["examples"] or len(set(t["eval_queries"])) < 2 or not isinstance(t["mock_response"], dict):
            raise ValueError(f"{name} 缺少示例、响应或两条不同检索用例")
        for example in t["examples"]:
            Draft202012Validator(schema).validate(example)
        for partner in t["confused_with"]:
            if partner not in by_name or name not in by_name[partner]["confused_with"]:
                raise ValueError(f"{name} 易混淆关系无效")
    if {t["source_profile"] for t in tools} != set(SOURCE_PROFILES):
        raise ValueError("必须覆盖 20 个模拟来源")
    for left, right in CONFUSION_PAIRS:
        if right not in by_name[left]["confused_with"]:
            raise ValueError(f"缺少易混淆工具对 {left}/{right}")


_DOMAIN_DEFAULT_ENTITY = {
    "web": ("网页", "web page"),
    "files": ("本地文件", "local file"),
    "code": ("代码仓库", "code repository"),
    "database": ("数据库", "database"),
    "knowledge": ("知识库", "knowledge base"),
    "collaboration": ("团队协作", "team collaboration"),
    "calendar": ("日历事件", "calendar event"),
    "media": ("多媒体文件", "media file"),
    "geo": ("地图位置", "map location"),
    "ops": ("运维服务", "service"),
}

_SOURCE_DEFAULT_ENTITY = {
    "web_search_engine": ("公开网页", "public web page"),
    "web_browser": ("网页", "web page"),
    "files_local": ("本地文件", "local file"),
    "files_cloud": ("云盘文件", "cloud drive file"),
    "code_repository": ("代码仓库", "code repository"),
    "code_ci": ("CI 工作流", "CI workflow"),
    "database_sql": ("数据表", "database table"),
    "database_warehouse": ("分析数据", "analytics data"),
    "knowledge_index": ("知识库", "knowledge base"),
    "knowledge_papers": ("学术论文", "research paper"),
    "collaboration_chat": ("团队聊天频道", "team chat"),
    "collaboration_mail": ("电子邮件", "email"),
    "calendar_events": ("日历事件", "calendar event"),
    "calendar_tasks": ("个人待办任务", "personal task"),
    "media_images": ("图片", "image"),
    "media_av": ("音频语音", "audio"),
    "geo_places": ("地点位置", "place"),
    "geo_routes": ("出行路线", "route"),
    "ops_monitoring": ("服务监控", "service monitoring"),
    "ops_runtime": ("运维服务", "service"),
}

_TOOL_ENTITY_OVERRIDES = {
    "web_news_search": ("新闻", "news article"),
    "web_rss_read": ("RSS 订阅源", "RSS feed"),
    "web_file_download": ("公开文件链接", "public file URL"),
    "web_search_images": ("公开图片", "public image"),
    "web_site_crawl": ("文档站点", "website"),
    "code_search": ("仓库源代码", "source code"),
    "code_file_get": ("仓库源文件", "repository file"),
    "code_issue_search": ("仓库 issue", "repository issue"),
    "code_issue_create": ("仓库 issue", "repository issue"),
    "code_pull_request_list": ("拉取请求", "pull request"),
    "code_pull_request_diff": ("拉取请求差异", "pull request diff"),
    "code_commit_list": ("提交记录", "commit history"),
    "code_branch_create": ("代码分支", "git branch"),
    "code_branch_delete": ("代码分支", "git branch"),
    "database_connections_list": ("数据库连接", "database connection"),
    "database_query_readonly": ("SQL 查询", "SQL query"),
    "database_query_explain": ("SQL 执行计划", "SQL query plan"),
    "database_table_export": ("数据表", "database table"),
    "database_metric_aggregate": ("分析指标", "analytics metric"),
    "database_saved_query_list": ("已保存查询", "saved query"),
    "database_dashboard_get": ("分析看板", "analytics dashboard"),
    "knowledge_search": ("知识库", "knowledge base"),
    "knowledge_document_get": ("知识库文档", "knowledge document"),
    "knowledge_collections_list": ("知识集合", "knowledge collection"),
    "knowledge_document_ingest": ("知识库文档", "knowledge document"),
    "knowledge_document_delete": ("知识库文档", "knowledge document"),
    "knowledge_chunk_neighbors": ("知识片段", "knowledge chunk"),
    "knowledge_citation_resolve": ("引用出处", "citation"),
    "knowledge_private_search": ("私有知识库", "private knowledge base"),
    "collaboration_document_get": ("协作云文档", "shared document"),
    "collaboration_document_update": ("协作云文档", "shared document"),
    "collaboration_task_search": ("团队看板任务", "team task"),
    "calendar_calendars_list": ("日历标识", "calendar"),
    "calendar_freebusy_get": ("日历忙闲", "calendar availability"),
    "media_video_transcribe": ("视频字幕", "video"),
    "geo_geocode": ("地址与经纬度", "address"),
    "geo_reverse_geocode": ("经纬度与地址", "coordinates"),
    "geo_distance_matrix": ("多点距离矩阵", "travel distance matrix"),
    "ops_service_status": ("服务健康状态", "service health"),
    "ops_metrics_query": ("监控指标", "service metrics"),
    "ops_logs_search": ("服务日志", "service logs"),
    "ops_trace_get": ("调用链", "distributed trace"),
    "ops_alerts_list": ("监控告警", "monitoring alert"),
    "ops_deployment_status": ("部署任务", "deployment"),
    "ops_config_get": ("服务配置", "service config"),
}


def _resolve_eval_entity(tool: dict[str, Any]) -> tuple[str, str]:
    """按工具自身语义解析中英文 entity：工具级显式语义 > source_profile > domain 兜底。"""
    name = tool["tool_name"]
    if name in _TOOL_ENTITY_OVERRIDES:
        return _TOOL_ENTITY_OVERRIDES[name]
    source = tool.get("source_profile")
    if source in _SOURCE_DEFAULT_ENTITY:
        return _SOURCE_DEFAULT_ENTITY[source]
    return _DOMAIN_DEFAULT_ENTITY[tool["domain"]]

_DOMAIN_TYPO_OR_CN_ALIAS = {
    "web": "网页",
    "files": "file",
    "code": "repo",
    "database": "db",
    "knowledge": "文档库",
    "collaboration": "邮件",
    "calendar": "日程",
    "media": "图片",
    "geo": "地图",
    "ops": "运维",
}

_DOMAIN_WRONG_NEIGHBOR = {
    "web": "knowledge",
    "files": "code",
    "code": "files",
    "database": "files",
    "knowledge": "files",
    "collaboration": "calendar",
    "calendar": "collaboration",
    "media": "files",
    "geo": "web",
    "ops": "database",
}


def build_eval_cases(tools: list[dict[str, Any]]) -> list[dict[str, Any]]:
    cases = []
    for t in tools:
        zh_entity, en_entity = _resolve_eval_entity(t)
        for index, query in enumerate(t["eval_queries"], 1):
            is_ascii = all(ord(ch) < 128 for ch in query)
            cases.append({
                "id": f"{t['tool_name']}:{index}",
                "kind": "positive",
                "query": query,
                "entity": en_entity if is_ascii else zh_entity,
                "action": t["action"],
                "domain": t["domain"],
                "tenant_id": "t_demo",
                "roles": [t["roles"][0]],
                "expected_tools": [t["tool_name"]],
                "expected_empty": False,
                "hard_negatives": t["confused_with"],
            })
    for index, (query, entity, action) in enumerate([
        ("替我预订一张明天的机票", "机票", "write"),
        ("向我的银行卡转账五百元", "银行转账", "write"),
        ("取消商城里还没发货的订单", "电商订单", "delete"),
        ("查询仓库某个商品的可用库存", "商品库存", "read"),
        ("给客户的付款办理退款", "订单退款", "write"),
        ("直接签署一份具有法律效力的合同", "法律合同", "write"),
    ], 1):
        cases.append({
            "id": f"out-of-scope:{index}",
            "kind": "out_of_scope",
            "query": query,
            "entity": entity,
            "action": action,
            "domain": None,
            "tenant_id": "t_demo",
            "roles": ["common"],
            "expected_tools": [],
            "expected_empty": True,
        })
    cases.extend([
        {
            "id": "permission:restart",
            "kind": "permission",
            "query": "重启 staging 环境的 search-api",
            "entity": "运维服务",
            "action": "write",
            "domain": "ops",
            "tenant_id": "t_demo",
            "roles": ["common"],
            "expected_tools": [],
            "forbidden_tools": ["ops_service_restart"],
            "expected_empty": None,
        },
        {
            "id": "tenant:private",
            "kind": "tenant",
            "query": "搜索租户专属私有知识集合",
            "entity": "私有知识库",
            "action": "read",
            "domain": "knowledge",
            "tenant_id": "t_other",
            "roles": ["common"],
            "expected_tools": [],
            "forbidden_tools": ["knowledge_private_search"],
            "expected_empty": None,
        },
    ])
    return cases


def build_multi_intent_cases() -> list[dict[str, Any]]:
    """多意图复合任务评测子集（验证跨工具召回覆盖率与 MMR 去重影响）。"""
    return [
        {
            "id": "multi:1",
            "query": "先检索项目知识库里的架构方案，再把摘要写入本地 Markdown 文件",
            "entity": "知识库文档与本地文件",
            "action": "any",
            "tenant_id": "t_demo",
            "roles": ["common"],
            "expected_tools": ["knowledge_search", "files_write_text"],
        },
        {
            "id": "multi:2",
            "query": "读取这个链接的网页正文，顺便给这个网页截一张完整图片",
            "entity": "网页",
            "action": "read",
            "tenant_id": "t_demo",
            "roles": ["common"],
            "expected_tools": ["web_page_fetch", "web_page_screenshot"],
        },
        {
            "id": "multi:3",
            "query": "查一下代码仓库最近的 PR 列表，并检查 CI 工作流状态",
            "entity": "代码仓库与工作流",
            "action": "read",
            "tenant_id": "t_demo",
            "roles": ["common"],
            "expected_tools": ["code_pull_request_list", "code_workflow_runs"],
        },
        {
            "id": "multi:4",
            "query": "看看明天下午日历忙闲空档，有空的话帮我创建一个评审日程",
            "entity": "日历日程",
            "action": "any",
            "tenant_id": "t_demo",
            "roles": ["common"],
            "expected_tools": ["calendar_freebusy_get", "calendar_event_create"],
        },
        {
            "id": "multi:5",
            "query": "对这张截图做 OCR 提取文字，再把结果整理成邮件草稿",
            "entity": "图片与邮件草稿",
            "action": "any",
            "tenant_id": "t_demo",
            "roles": ["common"],
            "expected_tools": ["media_image_ocr", "collaboration_email_draft"],
        },
        {
            "id": "multi:6",
            "query": "先看数据库表结构，再预览前几行样例数据",
            "entity": "数据库表",
            "action": "read",
            "tenant_id": "t_demo",
            "roles": ["common"],
            "expected_tools": ["database_table_schema", "database_table_preview"],
        },
        {
            "id": "multi:7",
            "query": "查一下 search-api 的超时错误日志和最近半小时 P95 延迟指标",
            "entity": "运维服务日志与指标",
            "action": "read",
            "tenant_id": "t_demo",
            "roles": ["common"],
            "expected_tools": ["ops_logs_search", "ops_metrics_query"],
        },
        {
            "id": "multi:8",
            "query": "把这段会议录音转成文字，并提交摄取到知识库文档集合",
            "entity": "音频与知识库",
            "action": "any",
            "tenant_id": "t_demo",
            "roles": ["common", "editor"],
            "expected_tools": ["media_audio_transcribe", "knowledge_document_ingest"],
        },
    ]


def build_category_robustness_cases(tools: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """category 鲁棒性与混淆域纠偏子集（覆盖 10 能力域 + 跨域易混工具对）。"""
    by_name = {t["tool_name"]: t for t in tools}
    selected_names = [
        "web_search",
        "web_page_fetch",
        "files_search",
        "files_read_text",
        "code_search",
        "code_pull_request_diff",
        "database_table_schema",
        "knowledge_search",
        "knowledge_document_get",
        "collaboration_email_draft",
        "calendar_freebusy_get",
        "media_image_ocr",
        "geo_route_driving",
        "ops_logs_search",
    ]
    cases = []
    for name in selected_names:
        t = by_name[name]
        zh_entity, _ = _resolve_eval_entity(t)
        cases.append({
            "id": f"cat_robust:{name}",
            "query": t["eval_queries"][0],
            "entity": zh_entity,
            "action": t["action"],
            "tenant_id": "t_demo",
            "roles": [t["roles"][0]],
            "expected_tools": [name],
            "correct_category": t["domain"],
            "alias_category": _DOMAIN_TYPO_OR_CN_ALIAS[t["domain"]],
            "wrong_neighbor_category": _DOMAIN_WRONG_NEIGHBOR[t["domain"]],
        })
    return cases


def main() -> None:
    tools = build_100_mock_tools()
    validate_tools(tools)
    OUTPUT_PATH.parent.mkdir(parents=True, exist_ok=True)
    OUTPUT_PATH.write_text(json.dumps(tools, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    cases = build_eval_cases(tools)
    multi_cases = build_multi_intent_cases()
    cat_cases = build_category_robustness_cases(tools)
    EVAL_PATH.write_text(
        json.dumps(
            {
                "dataset_version": DATASET_VERSION,
                "cases": cases,
                "multi_intent_cases": multi_cases,
                "category_robustness_cases": cat_cases,
            },
            ensure_ascii=False,
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
    print(
        f"[OK] {len(tools)} 工具 | 10 能力域 | 20 模拟来源 | {len(CONFUSION_PAIRS)} 组易混淆对 | "
        f"{len(cases)} 主评测用例 | {len(multi_cases)} 多意图用例 | {len(cat_cases)} category 鲁棒性用例"
    )
    print(dict(Counter(t["domain"] for t in tools)))


if __name__ == "__main__":
    main()
