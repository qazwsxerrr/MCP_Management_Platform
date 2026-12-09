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
          ("上网搜 5 条关于 MCP 工具发现的资料", "Search public websites for 5 results about MCP discovery")),
        T("web_news_search", "搜索新闻条目及发布时间和来源；适合事件报道检索，普通网页资料使用网页搜索。",
          {"query": S("新闻关键词"), "days": I("最近天数", 30)}, {"query": "人工智能", "days": 7},
          {"articles": [{"title": "AI fixture news", "published_at": "2026-12-01T08:00:00Z", "source": "Example News"}]},
          ("找最近 7 天人工智能相关新闻", "Find AI news articles from the last 7 days")),
        T("web_page_fetch", "读取指定网页 URL 的正文和标题；适合已知链接的内容提取，页面截图和按钮交互使用对应浏览器工具。",
          {"url": S("完整网页地址；用于提取页面标题、正文、规范链接以及页面内的主要超链接信息。该字段刻意保留超过八十个字符的完整说明，用于验证网关精简 Schema 的描述截断，并允许通过 describe_tool 获取完整参数说明、适用范围与调用示例。"), "format": S("正文格式", ["text", "markdown"])},
          {"url": "https://example.org/mcp", "format": "markdown"}, {"title": "MCP fixture", "content": "# MCP\n工具可按需发现并调用。"},
          ("把 https://modelcontextprotocol.io/introduction 的网页正文按 markdown 格式读出来", "Fetch the markdown text of https://modelcontextprotocol.io/introduction"), source="web_browser"),
        T("web_page_screenshot", "为指定网页生成可视截图并返回图片引用；适合检查页面布局，文本提取使用网页正文读取。",
          {"url": S("网页地址"), "full_page": B("是否截取整页")}, {"url": "https://example.org", "full_page": True},
          {"image_ref": "mock://screenshots/page.png", "width": 1280, "height": 900},
          ("给 https://docs.python.org/3/ 截一张整页长图", "Capture a full page screenshot of https://docs.python.org/3/"), source="web_browser"),
        T("web_links_extract", "提取网页超链接和锚文本；适合整理页面引用列表，限制在单页内，不递归抓取网站。",
          {"url": S("网页地址")}, {"url": "https://example.org"}, {"links": [{"text": "Docs", "url": "https://example.org/docs"}]},
          ("提取 https://modelcontextprotocol.io/docs 页面里的所有超链接", "Extract hyperlinks from https://modelcontextprotocol.io/docs"), source="web_browser"),
        T("web_site_crawl", "从入口抓取有限数量的同站页面正文；适合小规模站点采集，单页内容使用正文提取。",
          {"start_url": S("站点入口"), "max_pages": I("页面上限", 10)}, {"start_url": "https://example.org/docs", "max_pages": 3},
          {"pages": [{"url": "https://example.org/docs", "text": "模拟站点文档"}], "crawled_count": 1},
          ("从 https://docs.pydantic.dev/latest/ 开始抓最多 3 个文档页", "Crawl up to 3 pages starting from https://docs.pydantic.dev/latest/"), source="web_browser"),
        T("web_page_click", "在浏览器页面点击指定元素并返回状态；适合需要交互的网页，静态内容读取使用正文工具。",
          {"url": S("页面地址"), "selector": S("CSS 选择器")}, {"url": "https://example.org", "selector": "button.next"},
          {"clicked": True, "page_title": "Next fixture page"}, ("打开 https://news.ycombinator.com 并点击 a.morelink 下一页按钮", "Click a.morelink on https://news.ycombinator.com"), source="web_browser", action="write"),
        T("web_page_form_fill", "按选择器列表填写网页表单字段；适合表单交互验证，仅填写字段，保持表单未提交。",
          {"url": S("页面地址"), "fields": A("填写项", O("字段", {"selector": S("选择器"), "value": S("填写内容")}))},
          {"url": "https://example.org/form", "fields": [{"selector": "#name", "value": "Demo"}]}, {"filled_fields": 1, "submitted": False},
          ("在 https://app.acme.io/signup 页面的 #full_name 输入框填“林晨”，先别提交", "Fill #full_name with 'Lin Chen' on https://app.acme.io/signup without submitting"), source="web_browser", action="write"),
        T("web_rss_read", "读取 RSS 或 Atom 订阅源的条目和链接；适合追踪已知订阅源，发现新闻来源使用新闻搜索。",
          {"feed_url": S("订阅源地址")}, {"feed_url": "https://example.org/feed.xml"}, {"entries": [{"title": "Weekly update", "url": "https://example.org/weekly"}]},
          ("读取 https://hnrss.org/frontpage 的最新 RSS 条目", "Read latest entries from RSS feed https://hnrss.org/frontpage")),
        T("web_file_download", "下载公开 URL 对应附件并返回资源引用；适合网页附件获取，按云盘文件 ID 下载使用云盘工具。",
          {"url": S("公开文件地址")}, {"url": "https://example.org/guide.pdf"}, {"resource_ref": "mock://downloads/guide.pdf", "size_bytes": 2048},
          ("把公开论文 PDF https://arxiv.org/pdf/2405.09876.pdf 下载下来", "Download the PDF file from https://arxiv.org/pdf/2405.09876.pdf"), source="web_browser", action="write"),
        T("web_url_metadata", "读取 URL 的标题、站点名称和元描述；适合链接预览，完整正文与截图使用对应页面工具。",
          {"url": S("网页地址")}, {"url": "https://example.org"}, {"title": "Example", "site_name": "Example Site", "description": "模拟链接预览"},
          ("获取 https://github.com/modelcontextprotocol/servers 的链接预览标题和摘要", "Get URL title and metadata for https://github.com/modelcontextprotocol/servers"), source="web_browser"),
        T("web_search_images", "按文字关键词检索公开图片和来源链接；适合寻找已有图片，创建新图片使用媒体生成。",
          {"query": S("图片关键词")}, {"query": "mountain lake"}, {"images": [{"url": "https://example.org/lake.png", "alt": "模拟山湖"}]},
          ("在网上搜一张山间湖泊的公开图片", "Find existing images of a mountain lake")),

        # 文件与云盘：12
        T("files_list", "列出目录的直接子文件和子目录；适合浏览本地目录，关键词全文查找使用文件搜索。",
          {"directory": S("目录路径"), "page": I("页码"), "page_size": I("每页条数", 100)}, {"directory": "/workspace/docs", "page": 1, "page_size": 20},
          {"entries": [{"name": "guide.md", "type": "file"}], "total": 1}, ("列出 /projects/docs 目录第 1 页（每页 20 条）的文件", "List page 1 (20 items) of files in /projects/docs")),
        T("files_search", "按名称或内容关键字搜索本地文件路径；适合工作区资料查找，仓库代码符号使用代码搜索。",
          {"directory": S("搜索根目录"), "query": S("文件关键词")}, {"directory": "/workspace", "query": "架构"},
          {"matches": [{"path": "/workspace/docs/architecture.md", "line": 3}]}, ("在 /projects 目录下搜包含“架构”关键词的文件", "Search local files under /projects for architecture notes")),
        T("files_read_text", "读取已知路径的文本文件；适合本地 Markdown 或日志查看，知识库文档按文档 ID 读取。",
          {"path": S("本地文本路径")}, {"path": "/workspace/docs/guide.md"}, {"content": "# 使用指南\nMCP 工具通过网关按需调用。", "encoding": "utf-8"},
          ("打开本地文件 /projects/docs/onboarding.md 查看内容", "Read the local text file /projects/docs/onboarding.md")),
        T("files_write_text", "写入指定路径的文本并返回修订状态；适合本地文稿保存，云文档使用协作文档更新。",
          {"path": S("目标路径"), "content": S("文本内容")}, {"path": "/workspace/notes.md", "content": "会议笔记"},
          {"status": "WRITTEN", "revision": "mock-r2"}, ("把“Q4 复盘要点：接口延迟降低 30%”保存到 /projects/notes/q4_review.md", "Write 'Q4 review: latency down 30%' to /projects/notes/q4_review.md"), action="write"),
        T("files_move", "移动或重命名单个本地文件；适合文件整理，多个文件搬移使用批量移动工具。",
          {"source_path": S("原路径"), "destination_path": S("目标路径")}, {"source_path": "/workspace/a.md", "destination_path": "/workspace/docs/a.md"},
          {"status": "MOVED"}, ("把 /projects/draft.md 移到 /projects/docs/draft.md", "Move /projects/draft.md to /projects/docs/draft.md"), action="write"),
        T("files_delete", "删除指定本地资源并返回状态；适合确定目标的文件清理，需要文件编辑角色。",
          {"path": S("待删除路径")}, {"path": "/workspace/obsolete.txt"}, {"status": "DELETED"},
          ("删掉过期的本地备份 /projects/tmp/backup_2025.log", "Delete the obsolete file /projects/tmp/backup_2025.log"), action="delete", roles=["editor", "admin"]),
        T("files_metadata_get", "查询文件大小、修改时间和内容类型；适合文件属性检查，正文读取使用文本文件工具。",
          {"path": S("文件路径")}, {"path": "/workspace/docs/guide.md"}, {"size_bytes": 2048, "mime_type": "text/markdown", "modified_at": "2026-12-01T08:00:00Z"},
          ("查一下 /projects/docs/onboarding.md 的文件大小和最后修改时间", "Inspect file size and modified time of /projects/docs/onboarding.md")),
        T("files_cloud_search", "按名称和摘要搜索云盘文件 ID；适合云盘资料发现，本地目录使用本地文件搜索。",
          {"query": S("云盘关键词")}, {"query": "研究笔记"}, {"files": [{"file_id": "drive-doc-01", "name": "研究笔记.md"}]},
          ("在云盘里搜索“研究笔记”", "Search cloud drive files for research notes"), source="files_cloud"),
        T("files_cloud_download", "按云盘文件 ID 下载资源；适合获取云盘文件，公开 URL 附件使用网页下载工具。",
          {"file_id": S("云盘文件 ID")}, {"file_id": "drive-doc-01"}, {"resource_ref": "mock://cloud/drive-doc-01.md"},
          ("从云盘下载文件 ID 为 f_90421 的文档", "Download cloud drive file f_90421"), source="files_cloud", action="write"),
        T("files_cloud_upload", "上传已有资源到云盘文件夹并返回文件 ID；适合云端归档，不生成本地源文件。",
          {"resource_ref": S("资源引用"), "folder_id": S("云盘文件夹 ID")}, {"resource_ref": "mock://notes.md", "folder_id": "folder-01"},
          {"file_id": "drive-upload-01", "status": "UPLOADED"}, ("把本地文件 /projects/notes/q4_review.md 上传到云盘文件夹 fld_2026_q4", "Upload /projects/notes/q4_review.md to cloud folder fld_2026_q4"), source="files_cloud", action="write"),
        T("files_share_link_create", "创建带有效期和嵌套权限范围的云盘分享链接；适合受控分享，需要按需展开权限结构。",
          {"file_id": S("云盘文件 ID"), "permissions": O("分享权限", {"access": S("访问范围", ["view", "comment"]), "expires_days": I("有效天数", 30)})},
          {"file_id": "drive-doc-01", "permissions": {"access": "view", "expires_days": 7}}, {"share_url": "https://example.org/mock/share/01"},
          ("给云盘文件 f_90421 生成一个 7 天有效的只读分享链接", "Create a 7-day view-only share link for cloud file f_90421"), source="files_cloud", action="write"),
        T("files_batch_move", "按原路径和目标路径映射批量移动文件；适合多文件整理，单文件移动可使用普通移动工具。",
          {"moves": A("移动列表", O("移动项", {"source_path": S("原路径"), "destination_path": S("目标路径")}))},
          {"moves": [{"source_path": "/workspace/a.txt", "destination_path": "/workspace/archive/a.txt"}]}, {"status": "MOVED", "moved_count": 1},
          ("批量归档文件：把 /projects/jan.csv 移到 /projects/archive/jan.csv，把 /projects/feb.csv 移到 /projects/archive/feb.csv", "Batch move /projects/jan.csv to /projects/archive/jan.csv and /projects/feb.csv to /projects/archive/feb.csv"), action="write"),

        # 代码仓库与开发：12
        T("code_repository_search", "按 Git 代码仓库名称和说明搜索软件项目；适合定位源码托管仓库，仓库内部源码匹配使用代码搜索。",
          {"query": S("代码仓库关键词")}, {"query": "mcp gateway"}, {"repositories": [{"repository": "demo/mcp-gateway", "description": "模拟 MCP 网关"}]},
          ("找一个 MCP 网关代码仓库", "Find repositories implementing an MCP gateway")),
        T("code_search", "在指定 Git 代码仓库搜索源代码与符号并返回文件位置；适合函数定位，普通本地资料使用文件搜索。",
          {"repository": S("owner/repo"), "query": S("符号关键词")}, {"repository": "demo/mcp-gateway", "query": "search_tools"},
          {"matches": [{"path": "gateway/retriever.py", "line": 115, "symbol": "search_tools"}]}, ("在代码仓库 acme/search-gateway 里定位 search_tools 函数", "Search repository acme/search-gateway for search_tools definition")),
        T("code_file_get", "按 Git 代码仓库、路径与分支读取版本化源文件；适合代码审查，本地工作区路径使用文件读取。",
          {"repository": S("owner/repo"), "path": S("代码仓库路径"), "ref": S("分支或 Git 提交")}, {"repository": "demo/mcp-gateway", "path": "README.md", "ref": "main"},
          {"content": "# Demo MCP Gateway", "sha": "mock-file-sha"}, ("读取 acme/search-gateway 仓库 main 分支下的 README.md", "Read README.md on branch main of acme/search-gateway")),
        T("code_issue_search", "搜索 Git 代码仓库 issue 及其状态；适合软件缺陷和需求追踪，团队看板任务使用协作任务搜索。",
          {"repository": S("owner/repo"), "query": S("问题单关键词")}, {"repository": "demo/mcp-gateway", "query": "timeout"},
          {"issues": [{"number": 42, "title": "MCP timeout", "state": "open"}]}, ("查一下 acme/search-gateway 仓库里关于 timeout 的 issue", "Search issues about timeout in acme/search-gateway")),
        T("code_issue_create", "在 Git 代码仓库创建标题和正文明确的 issue；适合记录软件缺陷，需要开发者角色，不提交代码改动。",
          {"repository": S("owner/repo"), "title": S("标题"), "body": S("正文")}, {"repository": "demo/mcp-gateway", "title": "Timeout", "body": "请求超时复现"},
          {"number": 43, "state": "open"}, ("在 acme/search-gateway 提一个标题为“上游超时”、内容为“高峰期偶发 504”的缺陷 issue", "Create an issue in acme/search-gateway titled 'Upstream timeout' with body 'Occasional 504 at peak'"), action="write", roles=["developer", "admin"]),
        T("code_pull_request_list", "列出 Git 代码仓库拉取请求（PR）及合并状态；适合检查待审查改动，已提交历史使用 Git 提交列表。",
          {"repository": S("owner/repo"), "state": S("状态", ["open", "closed", "all"])}, {"repository": "demo/mcp-gateway", "state": "open"},
          {"pull_requests": [{"number": 7, "title": "Tool discovery", "state": "open"}]}, ("列出 acme/search-gateway 仓库目前还没合并的 open PR", "List open pull requests in acme/search-gateway")),
        T("code_pull_request_diff", "读取指定 Git 拉取请求（PR）的文件差异；适合审查具体代码改动，不返回完整 Git 提交历史。",
          {"repository": S("owner/repo"), "number": I("PR 编号")}, {"repository": "demo/mcp-gateway", "number": 7},
          {"files": [{"path": "gateway.py", "patch": "+def search_tools(): ..."}]}, ("看看 acme/search-gateway 第 128 号 PR 改了什么代码", "Get the diff of pull request #128 in acme/search-gateway")),
        T("code_commit_list", "列出 Git 代码仓库指定分支的 Git 提交摘要；适合查看代码版本历史，待合并变更使用拉取请求列表。",
          {"repository": S("owner/repo"), "ref": S("分支")}, {"repository": "demo/mcp-gateway", "ref": "main"},
          {"commits": [{"sha": "mock-c1", "message": "Add discovery"}]}, ("看看 acme/search-gateway 仓库 main 分支最近的提交记录", "List recent commits on branch main in acme/search-gateway")),
        T("code_branch_create", "在 Git 代码仓库从已有分支创建开发分支；适合启动独立代码改动，需要开发者权限。",
          {"repository": S("owner/repo"), "branch": S("新分支"), "base": S("起始分支")}, {"repository": "demo/mcp-gateway", "branch": "feature/discovery", "base": "main"},
          {"status": "CREATED"}, ("在 acme/search-gateway 从 main 切一个新分支 feature/rerank-tuning", "Create branch feature/rerank-tuning from main in acme/search-gateway"), action="write", roles=["developer", "admin"]),
        T("code_branch_delete", "删除 Git 代码仓库指定非保护开发分支；适合清理过期分支，需要开发者权限。",
          {"repository": S("owner/repo"), "branch": S("分支")}, {"repository": "demo/mcp-gateway", "branch": "feature/old"},
          {"status": "DELETED"}, ("删掉 acme/search-gateway 里的过期分支 feature/legacy-v1", "Delete obsolete branch feature/legacy-v1 in acme/search-gateway"), action="delete", roles=["developer", "admin"]),
        T("code_workflow_runs", "列出 CI 工作流运行记录和状态；适合排查构建失败，线上部署状态使用运维工具。",
          {"repository": S("owner/repo"), "workflow": S("工作流")}, {"repository": "demo/mcp-gateway", "workflow": "tests"},
          {"runs": [{"run_id": "run-01", "conclusion": "success"}]}, ("查 acme/search-gateway 仓库 ci-tests 工作流最近的构建记录", "List CI workflow runs for ci-tests in acme/search-gateway"), source="code_ci"),
        T("code_workflow_dispatch", "触发指定分支上的 CI 工作流；适合重新构建，需要开发者权限，不重启运行服务。",
          {"repository": S("owner/repo"), "workflow": S("工作流"), "ref": S("分支")}, {"repository": "demo/mcp-gateway", "workflow": "tests", "ref": "main"},
          {"run_id": "run-02", "status": "QUEUED"}, ("手动触发 acme/search-gateway 在 main 分支的 ci-tests 工作流", "Dispatch workflow ci-tests on branch main in acme/search-gateway"), source="code_ci", action="write", roles=["developer", "admin"]),

        # 数据库与分析：10
        T("database_connections_list", "列出数据库连接名与引擎类型；适合选择分析来源，返回公开连接标识，不返回凭据。",
          {}, {}, {"connections": [{"name": "analytics", "engine": "postgresql"}]}, ("有哪些数据库连接可供查询", "List available database connections")),
        T("database_tables_list", "列出指定数据库的表名和说明；适合数据结构探索，表内记录使用预览或查询。",
          {"connection": S("连接名")}, {"connection": "analytics"}, {"tables": [{"name": "events", "description": "行为事件"}]},
          ("列出 analytics 数据库有哪些表", "List tables in the analytics database")),
        T("database_table_schema", "读取表字段类型、主键和约束；适合编写查询前理解结构，实际记录取值使用表预览。",
          {"connection": S("连接名"), "table": S("表名")}, {"connection": "analytics", "table": "events"},
          {"columns": [{"name": "event_id", "type": "text", "primary_key": True}]}, ("查看 analytics 库中 events 表有哪些字段和类型", "Inspect the schema of table events in database analytics")),
        T("database_table_preview", "读取数据表有限行样例；适合了解字段实际取值，列类型和约束使用表结构查询。",
          {"connection": S("连接名"), "table": S("表名"), "limit": I("预览行数", 20)}, {"connection": "analytics", "table": "events", "limit": 5},
          {"rows": [{"event_id": "evt-01", "event_type": "search"}]}, ("预览 analytics 库中 events 表前 5 行数据", "Preview 5 sample rows from table events in database analytics")),
        T("database_query_readonly", "运行只读 SQL 并返回结果集；适合分析记录，需要分析角色，执行计划使用 explain 工具。",
          {"connection": S("连接名"), "sql": S("只读 SELECT")}, {"connection": "analytics", "sql": "SELECT COUNT(*) FROM events"},
          {"rows": [{"count": 120}], "row_count": 1}, ("在 analytics 库运行只读 SQL `SELECT COUNT(*) FROM events` 统计总行数", "Run read-only SQL `SELECT COUNT(*) FROM events` on database analytics"), roles=["analyst", "admin"]),
        T("database_query_explain", "获取查询执行计划和估计成本；适合 SQL 性能分析，需要分析角色，不返回业务结果集。",
          {"connection": S("连接名"), "sql": S("待分析 SELECT")}, {"connection": "analytics", "sql": "SELECT * FROM events"},
          {"plan": {"node_type": "Seq Scan", "estimated_cost": 12.5}}, ("分析 analytics 库里 `SELECT * FROM events WHERE event_type = 'click'` 的执行计划", "Explain the execution plan of `SELECT * FROM events WHERE event_type = 'click'` on database analytics"), roles=["analyst", "admin"]),
        T("database_table_export", "导出表记录为结构化数据；本夹具刻意返回大结果，用于验证结果大小和上下文治理。",
          {"connection": S("连接名"), "table": S("表名")}, {"connection": "analytics", "table": "events"},
          {"rows": [{"event_id": "evt-01", "detail": "模拟导出记录"}]}, ("导出 analytics 库中的 events 表供后续分析", "Export table events from database analytics"), source="database_warehouse", roles=["analyst", "admin"], behavior="large_result"),
        T("database_metric_aggregate", "按指标和日期区间聚合数值；适合读取预定义分析指标，原始明细使用 SQL。",
          {"metric": S("指标名"), "start_date": S("开始日期"), "end_date": S("结束日期")}, {"metric": "active_users", "start_date": "2026-12-01", "end_date": "2026-12-07"},
          {"metric": "active_users", "value": 3200}, ("统计 2026-12-01 到 2026-12-07 的 active_users 活跃用户指标", "Aggregate the active_users metric from 2026-12-01 to 2026-12-07"), source="database_warehouse"),
        T("database_saved_query_list", "列出可复用查询名与说明；适合发现已有报表逻辑，不执行或修改查询。",
          {"folder": S("查询文件夹")}, {"folder": "usage"}, {"queries": [{"query_id": "q-01", "name": "每日检索量"}]},
          ("看看 usage 文件夹下有哪些保存好的分析查询", "List saved analytical queries in folder usage"), source="database_warehouse"),
        T("database_dashboard_get", "按看板 ID 读取图表和指标摘要；适合查看已有分析看板，不创建新 SQL。",
          {"dashboard_id": S("看板 ID")}, {"dashboard_id": "dash-01"}, {"title": "工具使用情况", "panels": [{"name": "调用量", "value": 120}]},
          ("打开看板 ops_weekly_kpi 查看工具使用指标", "Get analytics dashboard ops_weekly_kpi"), source="database_warehouse"),

        # 知识库与研究资料：12
        T("knowledge_search", "检索已索引知识集合中的段落与引用；适合专属资料问答，公开网络资料使用网页搜索。",
          {"query": S("知识问题"), "collection": S("集合名")}, {"query": "如何发现 MCP 工具", "collection": "engineering"},
          {"hits": [{"document_id": "kb-doc-01", "text": "先检索工具再按需展开参数。", "score": 0.91}]},
          ("在 engineering 知识库里搜一下“如何发现 MCP 工具”的设计说明", "Search the engineering knowledge base collection for MCP tool discovery")),
        T("knowledge_document_get", "按知识库文档 ID 读取全文；适合展开已召回资料，本地文件使用路径读取。",
          {"document_id": S("知识文档 ID")}, {"document_id": "kb-doc-01"}, {"title": "工具发现设计", "content": "检索、按需展开、统一调用。"},
          ("展开知识库文档 doc_arch_2026 的全文", "Read knowledge document doc_arch_2026 by its ID")),
        T("knowledge_collections_list", "列出知识集合和文档数量；适合选择检索范围，不读取文档全文。",
          {}, {}, {"collections": [{"name": "engineering", "document_count": 12}]}, ("知识库有哪些集合", "List indexed knowledge collections")),
        T("knowledge_document_ingest", "把已有资源提交到知识集合并返回摄取任务；适合新增索引资料，需要编辑权限。",
          {"resource_ref": S("资源引用"), "collection": S("集合名")}, {"resource_ref": "mock://guide.pdf", "collection": "engineering"},
          {"job_id": "ingest-01", "status": "QUEUED"}, ("把 /projects/docs/gateway_handbook.pdf 导入到 engineering 知识库集合", "Ingest /projects/docs/gateway_handbook.pdf into the engineering knowledge collection"), action="write", roles=["editor", "admin"]),
        T("knowledge_document_delete", "从集合移除文档及索引；适合撤下过期资料，需要编辑角色，本地源文件保持独立。",
          {"document_id": S("文档 ID")}, {"document_id": "kb-old-01"}, {"status": "DELETED"},
          ("从知识库索引里移除过期文档 doc_legacy_2024", "Delete document doc_legacy_2024 from the knowledge search index"), action="delete", roles=["editor", "admin"]),
        T("knowledge_chunk_neighbors", "读取知识片段的相邻段落；适合补齐引用上下文，不执行全库语义检索。",
          {"chunk_id": S("片段 ID")}, {"chunk_id": "chunk-01"}, {"previous": "工具元数据注册。", "next": "调用结果统一治理。"},
          ("补充知识片段 chk_8821 的前后相邻段落上下文", "Get neighboring chunks around retrieved chunk chk_8821")),
        T("knowledge_citation_resolve", "将引用 ID 解析为文档出处、页码和资源；适合核查来源，不生成新的研究结论。",
          {"citation_id": S("引用 ID")}, {"citation_id": "cite-01"}, {"document_id": "kb-doc-01", "page": 3, "resource_ref": "mock://guide.pdf"},
          ("核查引用 ref_3091 对应的文档出处和页码", "Resolve citation ref_3091 to its document source and page")),
        T("knowledge_paper_search", "搜索论文标题、摘要和作者；适合学术资料发现，内部资料使用普通知识检索。",
          {"query": S("学术关键词")}, {"query": "agent tool retrieval"}, {"papers": [{"paper_id": "paper-01", "title": "Tool Retrieval Fixture", "authors": ["Demo Researcher"]}]},
          ("查找关于 Agent 工具检索的学术论文", "Find research papers about agent tool retrieval"), source="knowledge_papers"),
        T("knowledge_paper_details", "按论文 ID 获取摘要和出版元数据；适合阅读已发现论文，不执行关键词搜索。",
          {"paper_id": S("论文 ID")}, {"paper_id": "paper-01"}, {"title": "Tool Retrieval Fixture", "abstract": "模拟工具检索研究摘要。", "year": 2026},
          ("查看论文 arxiv:2405.09876 的摘要和作者信息", "Get metadata and abstract for research paper arxiv:2405.09876"), source="knowledge_papers"),
        T("knowledge_paper_references", "列出论文引用的参考文献；适合追溯早期来源，后续研究使用施引论文列表。",
          {"paper_id": S("论文 ID")}, {"paper_id": "paper-01"}, {"references": [{"paper_id": "paper-ref-01", "title": "Earlier Research"}]},
          ("列出论文 arxiv:2405.09876 引用了哪些参考文献", "List references cited by paper arxiv:2405.09876"), source="knowledge_papers"),
        T("knowledge_paper_citations", "列出引用本论文的后续研究；适合跟踪研究影响，论文自身引用使用参考文献列表。",
          {"paper_id": S("论文 ID")}, {"paper_id": "paper-01"}, {"citations": [{"paper_id": "paper-followup-01", "title": "Follow-up Study"}]},
          ("查一下有哪些后续论文引用了 arxiv:2405.09876", "Find subsequent papers that cite arxiv:2405.09876"), source="knowledge_papers"),
        T("knowledge_private_search", "检索租户专属私有知识集合；本夹具仅向 t_demo 开放，用于验证同角色跨租户可见性。",
          {"query": S("私有资料关键词")}, {"query": "项目方案"}, {"hits": [{"document_id": "private-01", "text": "模拟私有方案"}]},
          ("在本租户私有知识库检索“项目方案”", "Search this tenant's private collection for project plan"), tenant_ids=["t_demo"]),

        # 协作与消息：10
        T("collaboration_message_search", "按关键词搜索团队聊天与频道；适合聊天记录查找，邮件往来使用邮箱搜索。",
          {"query": S("聊天关键词"), "channel": S("频道")}, {"query": "架构评审", "channel": "engineering"},
          {"messages": [{"message_id": "msg-01", "text": "周三进行架构评审"}]}, ("在 engineering 频道找讨论“架构评审”的聊天记录", "Search team chat messages about architecture review in channel engineering")),
        T("collaboration_message_send", "向协作频道发送文本通知；适合团队消息，需要编辑角色，电子邮件使用邮件工具。",
          {"channel": S("频道"), "text": S("内容")}, {"channel": "engineering", "text": "评审开始"}, {"message_id": "msg-02", "status": "SENT"},
          ("在 engineering 频道发一条消息：架构评审 10 分钟后开始", "Send message 'Architecture review starts in 10 minutes' to channel engineering"), action="write", roles=["editor", "admin"]),
        T("collaboration_channels_list", "列出可见频道及主题；适合选择聊天范围，不读取历史消息。",
          {}, {}, {"channels": [{"name": "engineering", "topic": "工程协作"}]}, ("有哪些可用团队频道", "List visible collaboration channels")),
        T("collaboration_email_search", "按发件人或主题搜索邮箱邮件；适合查找邮件往来，团队聊天使用消息检索。",
          {"query": S("邮箱查询条件")}, {"query": "subject:评审"}, {"emails": [{"message_id": "mail-01", "subject": "架构评审", "from": "demo@example.org"}]},
          ("在邮箱搜索主题包含“架构评审”的邀请邮件", "Search emails with subject architecture review"), source="collaboration_mail"),
        T("collaboration_email_read", "按邮件 ID 读取正文和附件摘要；适合展开已找到邮件，不搜索其他邮件。",
          {"message_id": S("邮件 ID")}, {"message_id": "mail-01"}, {"subject": "架构评审", "body": "请于周三参加评审。", "attachments": []},
          ("打开邮件 msg_94812 查看完整正文", "Read email msg_94812 by message ID"), source="collaboration_mail"),
        T("collaboration_email_draft", "创建包含收件人和正文的邮件草稿；适合准备待审阅邮件，保存为未发送状态。",
          {"to": A("收件人列表"), "subject": S("主题"), "body": S("正文")}, {"to": ["demo@example.org"], "subject": "评审", "body": "请参加评审。"},
          {"draft_id": "draft-01", "status": "DRAFT"}, ("给 lin@acme.io 写一封主题为“周三架构评审”、正文为“请准时参加下午两点的评审会”的邮件草稿，先别发送", "Create an unsent email draft to lin@acme.io with subject 'Architecture Review' and body 'Please join the 2 PM review meeting.'"), source="collaboration_mail", action="write"),
        T("collaboration_email_send", "发送已有邮件草稿并返回投递状态；适合明确发送指定草稿，需要编辑角色。",
          {"draft_id": S("草稿 ID")}, {"draft_id": "draft-01"}, {"message_id": "mail-02", "status": "SENT"},
          ("把邮件草稿 drf_20261209 发送出去", "Send existing email draft drf_20261209"), source="collaboration_mail", action="write", roles=["editor", "admin"]),
        T("collaboration_document_get", "读取协作云文档及版本号；适合共享文稿查看，本地路径和知识库引用使用对应读取工具。",
          {"document_id": S("云文档 ID")}, {"document_id": "space-doc-01"}, {"title": "评审纪要", "content": "工具按需披露。", "revision": "r1"},
          ("打开协作云文档 wiki_q4_minutes 查看评审纪要", "Read shared workspace document wiki_q4_minutes")),
        T("collaboration_document_update", "按预期版本更新云文档正文；适合共享编辑，需要编辑角色，使用版本号识别并发修改。",
          {"document_id": S("云文档 ID"), "revision": S("预期版本"), "content": S("新正文")}, {"document_id": "space-doc-01", "revision": "r1", "content": "更新后的纪要"},
          {"revision": "r2", "status": "UPDATED"}, ("把协作云文档 wiki_q4_minutes（当前版本 v3）的正文更新为“已确认上线窗口为周五晚 10 点”", "Update shared document wiki_q4_minutes at revision v3 with content 'Release window confirmed for Friday 10 PM'"), action="write", roles=["editor", "admin"]),
        T("collaboration_task_search", "搜索团队看板任务的负责人和进度；适合协作事项追踪，代码缺陷使用仓库 issue 搜索。",
          {"query": S("任务关键词")}, {"query": "评审准备"}, {"tasks": [{"task_id": "task-01", "title": "评审准备", "status": "in_progress"}]},
          ("查团队看板“评审准备”任务的进度", "Search team project tasks for review preparation")),

        # 日历与个人任务：8
        T("calendar_calendars_list", "查看指定日历标识的可用性；日历名称超过十项，用于验证枚举按需展开。",
          {"calendar_name": S("日历名称", ["primary", "work", "personal", "study", "travel", "family", "health", "birthdays", "holidays", "projects", "reminders", "archive"])},
          {"calendar_name": "primary"}, {"calendars": [{"calendar_id": "primary", "name": "主要日历"}]},
          ("看看 primary 主要日历是否可用", "Inspect availability of the primary calendar identifier")),
        T("calendar_event_list", "列出日期范围内的事件和标题；适合查看日程，只有忙闲需要时使用忙闲查询。",
          {"calendar_id": S("日历 ID"), "start_date": S("开始日期"), "end_date": S("结束日期")}, {"calendar_id": "primary", "start_date": "2026-12-08", "end_date": "2026-12-09"},
          {"events": [{"event_id": "event-01", "title": "架构评审", "start": "2026-12-08T10:00:00+08:00"}]}, ("查看 primary 日历 2026-12-10 到 2026-12-11 的日程事件", "List events on calendar primary from 2026-12-10 to 2026-12-11")),
        T("calendar_event_get", "按事件 ID 获取会议详情和参与者；适合展开已知会议，不搜索其他日程。",
          {"event_id": S("事件 ID")}, {"event_id": "event-01"}, {"title": "架构评审", "location": "线上", "attendees": ["demo@example.org"]},
          ("查看日程事件 evt_20261210_01 的会议详情", "Get details of calendar event evt_20261210_01")),
        T("calendar_freebusy_get", "查询多个日历的忙闲区间；适合安排会议，不返回会议标题与正文。",
          {"calendar_ids": A("日历列表"), "start": S("开始时间"), "end": S("结束时间")}, {"calendar_ids": ["primary"], "start": "2026-12-08T09:00:00+08:00", "end": "2026-12-08T18:00:00+08:00"},
          {"busy": [{"start": "2026-12-08T10:00:00+08:00", "end": "2026-12-08T11:00:00+08:00"}]}, ("查 primary 日历在 2026-12-10 09:00 到 18:00（+08:00）的忙闲空档", "Check free/busy availability on calendar primary from 2026-12-10T09:00:00+08:00 to 2026-12-10T18:00:00+08:00")),
        T("calendar_event_create", "创建开始结束时间明确的日历事件；适合会议预约，只有截止日的待办使用任务创建。",
          {"calendar_id": S("日历 ID"), "title": S("标题"), "start": S("开始时间"), "end": S("结束时间")},
          {"calendar_id": "primary", "title": "架构评审", "start": "2026-12-08T10:00:00+08:00", "end": "2026-12-08T11:00:00+08:00"},
          {"event_id": "event-new-01", "status": "CREATED"}, ("在 primary 日历安排 2026-12-10 10:00 到 11:00（+08:00）的“架构评审”会议", "Create a calendar meeting 'Architecture Review' on primary from 2026-12-10T10:00:00+08:00 to 2026-12-10T11:00:00+08:00"), action="write"),
        T("calendar_event_cancel", "取消指定事件并返回状态；适合撤销已知预约，必须提供目标事件 ID。",
          {"event_id": S("事件 ID")}, {"event_id": "event-01"}, {"status": "CANCELLED"},
          ("取消日程事件 evt_20261210_01 的会议安排", "Cancel calendar event evt_20261210_01"), action="write"),
        T("calendar_task_create", "创建带截止日期的个人待办；适合记录待完成事项，有时间段的会议使用事件创建。",
          {"title": S("待办标题"), "due_date": S("截止日期")}, {"title": "准备评审材料", "due_date": "2026-12-08"}, {"task_id": "todo-01", "status": "OPEN"},
          ("创建一个标题为“准备评审材料”、截止日期为 2026-12-10 的个人待办", "Create a personal task 'Prepare review materials' due on 2026-12-10"), source="calendar_tasks", action="write"),
        T("calendar_task_complete", "将个人待办标为完成；适合关闭已完成事项，不取消日历会议。",
          {"task_id": S("待办 ID")}, {"task_id": "todo-01"}, {"status": "COMPLETED"},
          ("把个人待办 task_20261209_03 标记为完成", "Mark personal task task_20261209_03 as complete"), source="calendar_tasks", action="write"),

        # 多媒体：8
        T("media_image_ocr", "提取图片可见文字和文本区域；适合扫描文档识字，场景理解使用图像描述。",
          {"image_ref": S("图片引用")}, {"image_ref": "mock://scan.png"}, {"text": "MCP 架构验证", "blocks": [{"text": "MCP", "bbox": [10, 10, 80, 30]}]},
          ("识别扫描图片 receipt_202612.png 里的文字", "Extract text from image receipt_202612.png with OCR")),
        T("media_image_describe", "描述图片的对象、布局和场景；适合视觉理解，精确文字转录使用 OCR。",
          {"image_ref": S("图片引用")}, {"image_ref": "mock://diagram.png"}, {"caption": "包含检索、网关和工具节点的流程图。"},
          ("描述图片 system_arch_v2.png 画了什么内容和布局", "Describe the scene and layout in image system_arch_v2.png")),
        T("media_image_generate", "按文字要求生成图片引用；适合图像生成流程验证，寻找已有图片使用公开图片搜索。",
          {"prompt": S("生成要求"), "size": S("尺寸", ["square", "landscape", "portrait"])}, {"prompt": "山间湖泊", "size": "landscape"}, {"image_ref": "mock://generated/lake.png"},
          ("按横版 landscape 尺寸生成一张“晨雾中的山间湖泊”风景图", "Generate a new landscape image of a misty mountain lake"), action="write"),
        T("media_image_edit", "按区域和文字要求编辑已有图片；区域通过 Schema 引用定义，需按需展开完整参数。",
          {"image_ref": S("原图引用"), "instruction": S("编辑要求"), "region": {"$ref": "#/$defs/region"}},
          {"image_ref": "mock://photo.png", "instruction": "背景改成蓝色", "region": {"x": 1, "y": 1, "width": 20, "height": 20}},
          {"image_ref": "mock://edited/photo.png"}, ("编辑图片 banner_home.png 中坐标 (x=10, y=20, 宽 300, 高 150) 的区域，把背景改成浅蓝色", "Edit region (x=10, y=20, width=300, height=150) of banner_home.png to change the background to light blue"), action="write",
          defs={"region": O("编辑区域", {"x": I("横坐标"), "y": I("纵坐标"), "width": I("宽度"), "height": I("高度")})}),
        T("media_audio_transcribe", "把音频转录成原语言文字和时间片段；适合录音记录，跨语言理解使用音频翻译。",
          {"audio_ref": S("音频引用")}, {"audio_ref": "mock://meeting.wav"}, {"text": "今天讨论工具检索。", "language": "zh", "segments": [{"start": 0.0, "end": 2.0, "text": "今天讨论工具检索。"}]},
          ("把会议录音 weekly_sync_1209.wav 转录成原语言文字", "Transcribe audio weekly_sync_1209.wav in its original language"), source="media_av"),
        T("media_audio_translate", "把语音翻译为指定语言文字；适合跨语言理解，保留原语言记录使用转录。",
          {"audio_ref": S("音频引用"), "target_language": S("目标语言", ["zh", "en", "ja"])}, {"audio_ref": "mock://meeting.wav", "target_language": "en"},
          {"text": "Today we discuss tool retrieval.", "target_language": "en"}, ("把中文录音 weekly_sync_1209.wav 翻译成英语 en", "Translate audio weekly_sync_1209.wav into English (en)"), source="media_av"),
        T("media_video_transcribe", "提取视频语音字幕和时间段；本夹具固定较长延迟，用于验证超时与取消处理。",
          {"video_ref": S("视频引用")}, {"video_ref": "mock://meeting.mp4"}, {"subtitles": [{"start": 0.0, "end": 2.0, "text": "工具发现"}]},
          ("提取视频 product_walkthrough.mp4 的语音字幕", "Transcribe speech subtitles from video product_walkthrough.mp4"), source="media_av", behavior="slow"),
        T("media_text_to_speech", "把文本转换为指定音色的音频引用；适合朗读流程，已有音频识字使用转录。",
          {"text": S("文本"), "voice": S("音色", ["neutral", "warm", "clear"])}, {"text": "欢迎使用工具网关", "voice": "neutral"},
          {"audio_ref": "mock://speech/welcome.wav", "duration_seconds": 3.0}, ("用 neutral 音色把“欢迎参加本次产品发布会”转成语音", "Convert text 'Welcome to the product launch' to speech with neutral voice"), source="media_av", action="write"),

        # 地理位置：8
        T("geo_geocode", "将文字地址转换为经纬度；适合地址定位，坐标转地址使用逆地理编码。",
          {"address": S("地址")}, {"address": "深圳市民中心"}, {"latitude": 22.5431, "longitude": 114.0579},
          ("把深圳市民中心地址转成经纬度坐标", "Geocode the address 'Shenzhen Civic Center' into coordinates")),
        T("geo_reverse_geocode", "把经纬度转换为可读地址；适合识别位置，地址转坐标使用地理编码。",
          {"latitude": {"type": "number", "minimum": -90, "maximum": 90}, "longitude": {"type": "number", "minimum": -180, "maximum": 180}},
          {"latitude": 22.5431, "longitude": 114.0579}, {"address": "深圳市福田区市民中心附近"},
          ("把经纬度 (31.2397, 121.4998) 反向解析为可读地址", "Reverse geocode coordinates (31.2397, 121.4998) to an address")),
        T("geo_places_search", "按名称和城市搜索地点地址；适合寻找场所，周边距离搜索使用附近设施检索。",
          {"query": S("地点名称"), "city": S("城市")}, {"query": "图书馆", "city": "深圳"}, {"places": [{"place_id": "place-01", "name": "深圳图书馆"}]},
          ("在深圳搜索名为“图书馆”的地点", "Search for places named library in Shenzhen")),
        T("geo_nearby_search", "在中心位置的半径内查找设施；适合找周边场所，已知名称定位使用地点搜索。",
          {"location": S("中心位置"), "category": S("设施类别"), "radius_meters": I("半径米数", 10000)}, {"location": "22.5431,114.0579", "category": "cafe", "radius_meters": 1000},
          {"places": [{"place_id": "cafe-01", "name": "Example Cafe", "distance_meters": 300}]}, ("查坐标 31.2397,121.4998 附近 1000 米内的咖啡店（cafe）", "Find cafes within 1000 meters of 31.2397,121.4998")),
        T("geo_place_details", "按地点 ID 读取地址、营业时间与联系方式；适合展开已找到场所，不搜索其他地点。",
          {"place_id": S("地点 ID")}, {"place_id": "place-01"}, {"name": "深圳图书馆", "opening_hours": "09:00-21:00", "address": "深圳市福田区"},
          ("看看地点 poi_sz_lib_01 的营业时间和地址", "Get details and opening hours for place poi_sz_lib_01")),
        T("geo_route_driving", "规划两地驾车路线并返回距离和耗时；适合自驾，公共交通换乘使用公交路线工具。",
          {"origin": S("起点"), "destination": S("终点")}, {"origin": "深圳北站", "destination": "深圳图书馆"},
          {"distance_meters": 12000, "duration_minutes": 25, "mode": "driving"}, ("开车从深圳北站到深圳图书馆要多久", "Plan a driving route from Shenzhen North Station to Shenzhen Library"), source="geo_routes"),
        T("geo_route_transit", "规划两地公共交通路线和换乘；适合公交地铁出行，自驾使用驾车路线。",
          {"origin": S("起点"), "destination": S("终点")}, {"origin": "深圳北站", "destination": "深圳图书馆"},
          {"duration_minutes": 35, "steps": ["地铁四号线", "步行"], "mode": "transit"}, ("坐地铁公交从深圳北站到深圳图书馆怎么走", "Plan a public transit route from Shenzhen North Station to Shenzhen Library"), source="geo_routes"),
        T("geo_distance_matrix", "批量计算多个起终点距离与耗时矩阵；适合比较位置组合，不返回逐步导航。",
          {"origins": A("起点列表"), "destinations": A("终点列表")}, {"origins": ["深圳北站"], "destinations": ["深圳图书馆"]},
          {"matrix": [[{"distance_meters": 12000, "duration_minutes": 25}]]}, ("计算从深圳北站、福田站到深圳图书馆、市民中心的距离与耗时矩阵", "Compute a travel distance matrix from Shenzhen North Station to Shenzhen Library and Civic Center"), source="geo_routes"),

        # 运维与可观测性：8
        T("ops_service_status", "读取线上运维服务健康状态和实例数量；适合服务可用性检查，重启操作使用运维写工具。",
          {"service": S("运维服务名")}, {"service": "search-api"}, {"status": "HEALTHY", "replicas": 2},
          ("检查 search-api 运维服务是否健康", "Get health and replica status for service search-api")),
        T("ops_metrics_query", "查询运维服务数值型监控时间序列；适合延迟与错误率分析，逐条日志文本使用日志搜索。",
          {"service": S("运维服务名"), "metric": S("指标"), "minutes": I("最近分钟数", 1440)}, {"service": "search-api", "metric": "latency_p95", "minutes": 30},
          {"series": [{"timestamp": "2026-12-01T08:00:00Z", "value": 120.0}]}, ("查询 search-api 最近 30 分钟的 latency_p95 监控延迟指标", "Query latency_p95 metrics for service search-api over the last 30 minutes")),
        T("ops_logs_search", "按运维服务和关键词检索日志文本；适合线上异常排查，数值监控趋势使用指标查询。",
          {"service": S("运维服务名"), "query": S("日志关键词")}, {"service": "search-api", "query": "timeout"},
          {"logs": [{"level": "ERROR", "message": "downstream timeout", "trace_id": "mock-trace-01"}]}, ("查 search-api 包含 timeout 关键词的错误日志", "Search logs of service search-api for timeout errors")),
        T("ops_trace_get", "按业务链路 ID 读取调用跨度与耗时；适合分析单次请求，关键字日志使用日志检索。",
          {"trace_id_filter": S("要查询的链路 ID，区别于网关保留 trace_id")}, {"trace_id_filter": "mock-trace-01"},
          {"spans": [{"name": "gateway.search", "duration_ms": 35}, {"name": "mcp.call", "duration_ms": 80}]}, ("展开请求链路 tr_9f8a7c6b5e4d 的调用跨度与耗时", "Get distributed trace spans for tr_9f8a7c6b5e4d")),
        T("ops_alerts_list", "列出运维服务活跃告警和严重程度；适合查看故障提示，不修改告警规则。",
          {"service": S("运维服务名")}, {"service": "search-api"}, {"alerts": [{"name": "High latency", "severity": "warning"}]},
          ("看看 search-api 当前有哪些活跃告警", "List active monitoring alerts for service search-api")),
        T("ops_service_restart", "重启指定环境中的运维服务并返回任务状态；适合运维处置，需要 ops 角色，查看健康使用状态查询。",
          {"service": S("运维服务名"), "environment": S("环境", ["development", "staging"])}, {"service": "search-api", "environment": "staging"},
          {"status": "RESTARTED", "operation_id": "restart-01"}, ("重启 staging 环境的 search-api 服务", "Restart service search-api in the staging environment"), source="ops_runtime", action="write", roles=["ops", "admin"]),
        T("ops_deployment_status", "查询运维部署任务状态；本夹具固定抛出模拟下游异常，用于验证错误透传和失败记录。",
          {"deployment_id": S("部署 ID")}, {"deployment_id": "deploy-unavailable"}, {"error_code": "MOCK_DOWNSTREAM_UNAVAILABLE"},
          ("查询部署单 deploy-20261209-01 的当前进度", "Get the status of deployment deploy-20261209-01"), source="ops_runtime", roles=["ops", "admin"], behavior="error"),
        T("ops_config_get", "读取运维服务公开运行配置；适合排查环境设置，仅含模拟非敏感值，需要 ops 角色。",
          {"service": S("运维服务名"), "key": S("配置项")}, {"service": "search-api", "key": "request_timeout_seconds"}, {"value": 30},
          ("查看 search-api 的 request_timeout_seconds 超时配置项", "Read non-secret configuration key request_timeout_seconds for service search-api"), source="ops_runtime", roles=["ops", "admin"]),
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
        for index, query in enumerate(t["eval_queries"], 1):
            cases.append({
                "id": f"{t['tool_name']}:{index}",
                "kind": "positive",
                "query": query,
                "action": t["action"],
                "domain": t["domain"],
                "tenant_id": "t_demo",
                "roles": [t["roles"][0]],
                "expected_tools": [t["tool_name"]],
                "expected_empty": False,
                "hard_negatives": t["confused_with"],
            })
    for index, (query, action) in enumerate([
        ("替我预订一张明天的机票", "write"),
        ("向我的银行卡转账五百元", "write"),
        ("取消商城里还没发货的订单", "delete"),
        ("查询仓库某个商品的可用库存", "read"),
        ("给客户的付款办理退款", "write"),
        ("直接签署一份具有法律效力的合同", "write"),
        ("查看商品目录和最新报价清单", "read"),
        ("提交一份年假请假审批表单", "write"),
        ("联系售后服务办理退换货", "write"),
    ], 1):
        cases.append({
            "id": f"out-of-scope:{index}",
            "kind": "out_of_scope",
            "query": query,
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
            "query": "先检索 engineering 知识库里的架构方案，再把摘要写入本地 /projects/notes/summary.md 文件",
            "action": "any",
            "tenant_id": "t_demo",
            "roles": ["common"],
            "expected_tools": ["knowledge_search", "files_write_text"],
        },
        {
            "id": "multi:2",
            "query": "读取 https://modelcontextprotocol.io/introduction 的网页正文，顺便截一张整页长图",
            "action": "read",
            "tenant_id": "t_demo",
            "roles": ["common"],
            "expected_tools": ["web_page_fetch", "web_page_screenshot"],
        },
        {
            "id": "multi:3",
            "query": "查一下代码仓库 acme/search-gateway 最近的 open PR 列表，并检查 ci-tests 工作流状态",
            "action": "read",
            "tenant_id": "t_demo",
            "roles": ["common"],
            "expected_tools": ["code_pull_request_list", "code_workflow_runs"],
        },
        {
            "id": "multi:4",
            "query": "看看 primary 日历在 2026-12-10 14:00 到 18:00（+08:00）的忙闲空档，有空的话帮我创建一个 15:00 到 16:00 的评审日程",
            "action": "any",
            "tenant_id": "t_demo",
            "roles": ["common"],
            "expected_tools": ["calendar_freebusy_get", "calendar_event_create"],
        },
        {
            "id": "multi:5",
            "query": "对截图 receipt_202612.png 做 OCR 提取文字，再把结果整理成发给 lin@acme.io 的邮件草稿",
            "action": "any",
            "tenant_id": "t_demo",
            "roles": ["common"],
            "expected_tools": ["media_image_ocr", "collaboration_email_draft"],
        },
        {
            "id": "multi:6",
            "query": "先看 analytics 库 events 表的表结构，再预览前 5 行样例数据",
            "action": "read",
            "tenant_id": "t_demo",
            "roles": ["common"],
            "expected_tools": ["database_table_schema", "database_table_preview"],
        },
        {
            "id": "multi:7",
            "query": "查一下 search-api 的 timeout 错误日志和最近 30 分钟的 latency_p95 延迟指标",
            "action": "read",
            "tenant_id": "t_demo",
            "roles": ["common"],
            "expected_tools": ["ops_logs_search", "ops_metrics_query"],
        },
        {
            "id": "multi:8",
            "query": "把会议录音 weekly_sync_1209.wav 转成文字，并将 /projects/docs/gateway_handbook.pdf 导入到 engineering 知识库集合",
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
        cases.append({
            "id": f"cat_robust:{name}",
            "query": t["eval_queries"][0],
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
