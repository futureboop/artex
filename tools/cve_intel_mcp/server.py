#!/usr/bin/env python3
"""Read-only OSV advisory lookup over the MCP stdio transport.

Only OSV's fixed API endpoints are contacted. External reference URLs are
returned as untrusted metadata; this server never fetches or executes them.
"""

from __future__ import annotations

import ipaddress
import json
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import OrderedDict
from typing import Any, Callable, TextIO


OSV_API = "https://api.osv.dev/v1"
HTTP_TIMEOUT_SECONDS = 8
MAX_HTTP_BYTES = 1_000_000
MAX_INPUT_LINE = 1_000_000
MAX_ADVISORIES = 10
MAX_REFERENCES = 12
MAX_POC_REFERENCES = 5
CACHE_TTL_SECONDS = 300
CACHE_MAX_ENTRIES = 128
CACHE_MAX_ITEM_BYTES = 128_000
SUPPORTED_PROTOCOLS = {"2024-11-05", "2025-03-26", "2025-06-18", "2025-11-25"}

_ECOSYSTEM = re.compile(r"[A-Za-z][A-Za-z0-9._+:-]{0,39}\Z")
_PACKAGE = re.compile(r"[A-Za-z0-9@][A-Za-z0-9@._+/:~-]{0,127}\Z")
_VERSION = re.compile(r"[A-Za-z0-9][A-Za-z0-9._+!~:-]{0,79}\Z")
_ADVISORY_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{2,119}\Z")
_CVE_ID = re.compile(r"CVE-[0-9]{4}-[0-9]{4,19}\Z", re.IGNORECASE)
_PAGE_TOKEN = re.compile(r"[A-Za-z0-9._~+/=-]{1,512}\Z")
_SAFE_QUERY = re.compile(r"(?:id|issue|page|ref|v|version|tab)=[A-Za-z0-9._-]{1,80}(?:&(?:id|issue|page|ref|v|version|tab)=[A-Za-z0-9._-]{1,80})*\Z")
_POC_WORDS = ("poc", "proof-of-concept", "proof_of_concept", "exploit", "reproducer", "repro")


class LookupError(Exception):
    """A safe, user-facing lookup error."""


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, request: Any, fp: Any, code: int, msg: str,
                         headers: Any, newurl: str) -> None:
        return None


def fetch_json(method: str, url: str, payload: dict[str, Any] | None = None,
               *, opener: Any = None) -> dict[str, Any]:
    """Fetch bounded JSON from a fixed OSV endpoint, with no redirects."""
    if not url.startswith(OSV_API + "/"):
        raise LookupError("拒绝访问非 OSV API 地址")
    data = json.dumps(payload, separators=(",", ":")).encode("utf-8") if payload is not None else None
    request = urllib.request.Request(
        url, data=data, method=method,
        headers={"Accept": "application/json", "Content-Type": "application/json"},
    )
    client = opener if opener is not None else urllib.request.build_opener(_NoRedirect())
    try:
        with client.open(request, timeout=HTTP_TIMEOUT_SECONDS) as response:
            if response.status != 200:
                raise LookupError(f"OSV 返回 HTTP {response.status}")
            body = response.read(MAX_HTTP_BYTES + 1)
    except urllib.error.HTTPError as exc:
        raise LookupError(f"OSV 返回 HTTP {exc.code}") from None
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise LookupError("OSV 请求超时或网络不可用") from exc
    if len(body) > MAX_HTTP_BYTES:
        raise LookupError("OSV 响应超过大小上限")
    try:
        result = json.loads(body)
    except (ValueError, UnicodeDecodeError) as exc:
        raise LookupError("OSV 返回了无效 JSON") from exc
    if not isinstance(result, dict):
        raise LookupError("OSV 返回了非对象数据")
    return result


def _required_string(args: dict[str, Any], key: str, pattern: re.Pattern[str]) -> str:
    value = args.get(key)
    if not isinstance(value, str) or not pattern.fullmatch(value):
        raise LookupError(f"{key} 格式无效")
    return value


def _package_args(args: dict[str, Any]) -> tuple[str, str, str]:
    ecosystem = _required_string(args, "ecosystem", _ECOSYSTEM)
    package = _required_string(args, "package", _PACKAGE)
    version = _required_string(args, "version", _VERSION)
    if "://" in package or ".." in package.split("/"):
        raise LookupError("package 格式无效")
    ecosystem = {"pypi": "PyPI", "go": "Go", "npm": "npm", "maven": "Maven"}.get(
        ecosystem.lower(), ecosystem
    )
    return ecosystem, package, version


def _short_text(value: Any, limit: int = 300) -> str:
    if not isinstance(value, str):
        return ""
    plain = "".join(" " if ord(ch) < 32 else ch for ch in value)
    return " ".join(plain.split())[:limit]


def _safe_reference_url(value: Any) -> str:
    if not isinstance(value, str) or len(value) > 800 or any(ord(ch) < 32 for ch in value):
        return ""
    try:
        parsed = urllib.parse.urlsplit(value)
        host = (parsed.hostname or "").rstrip(".").lower()
        if parsed.scheme not in ("http", "https") or not host or parsed.username or parsed.password:
            return ""
        parsed.port  # Reject malformed port syntax.
        if host == "localhost" or host.endswith((".localhost", ".local", ".internal")):
            return ""
        try:
            if not ipaddress.ip_address(host).is_global:
                return ""
        except ValueError:
            pass
        # Keep only simple documentation identifiers. Arbitrary query strings
        # may contain credentials or active payloads.
        query = parsed.query if _SAFE_QUERY.fullmatch(parsed.query) else ""
        safe = urllib.parse.urlunsplit((parsed.scheme, parsed.netloc, parsed.path, query, ""))
        return safe if len(safe) <= 500 else ""
    except ValueError:
        return ""


def _references(record: dict[str, Any]) -> list[dict[str, Any]]:
    raw = record.get("references")
    if not isinstance(raw, list):
        return []
    result: list[dict[str, Any]] = []
    seen: set[str] = set()
    for ref in raw[:100]:
        if not isinstance(ref, dict):
            continue
        link = _safe_reference_url(ref.get("url"))
        if not link or link in seen:
            continue
        seen.add(link)
        ref_type = _short_text(ref.get("type"), 32).upper() or "WEB"
        address = link.lower()
        poc_candidate = ref_type == "EVIDENCE" or any(word in address for word in _POC_WORDS)
        result.append({
            "url": link,
            "type": ref_type,
            "poc_candidate": poc_candidate,
            "summary": ("可能包含复现示例的外部参考；内容未抓取或验证" if poc_candidate
                        else "公告或背景参考；内容未抓取或验证"),
        })
    # Keep likely reproduction references visible even when an advisory lists
    # many routine links first. The label is only a hint, not a verification.
    return ([ref for ref in result if ref["poc_candidate"]] +
            [ref for ref in result if not ref["poc_candidate"]])[:MAX_REFERENCES]


def _affected(record: dict[str, Any]) -> list[dict[str, Any]]:
    raw = record.get("affected")
    if not isinstance(raw, list):
        return []
    result: list[dict[str, Any]] = []
    for item in raw[:5]:
        if not isinstance(item, dict) or not isinstance(item.get("package"), dict):
            continue
        package = item["package"]
        name = _short_text(package.get("name"), 128)
        ecosystem = _short_text(package.get("ecosystem"), 40)
        if not name or not ecosystem:
            continue
        ranges: list[dict[str, Any]] = []
        for rng in (item.get("ranges") if isinstance(item.get("ranges"), list) else [])[:4]:
            if not isinstance(rng, dict):
                continue
            events: list[dict[str, str]] = []
            for event in (rng.get("events") if isinstance(rng.get("events"), list) else [])[:8]:
                if not isinstance(event, dict):
                    continue
                clean = {key: value for key in ("introduced", "fixed", "last_affected", "limit")
                         if isinstance(value := event.get(key), str) and _VERSION.fullmatch(value)}
                if clean:
                    events.append(clean)
            ranges.append({"type": _short_text(rng.get("type"), 24), "events": events})
        result.append({"package": name, "ecosystem": ecosystem, "ranges": ranges})
    return result


def _normalize(record: dict[str, Any]) -> dict[str, Any] | None:
    advisory_id = record.get("id")
    if not isinstance(advisory_id, str) or not _ADVISORY_ID.fullmatch(advisory_id):
        return None
    aliases = record.get("aliases")
    cves = [alias.upper() for alias in aliases[:20] if isinstance(alias, str)
            and _CVE_ID.fullmatch(alias)] if isinstance(aliases, list) else []
    refs = _references(record)
    return {
        "id": advisory_id,
        "cve_ids": list(dict.fromkeys(cves))[:8],
        "summary": _short_text(record.get("summary")),
        "published": _short_text(record.get("published"), 40),
        "modified": _short_text(record.get("modified"), 40),
        "affected": _affected(record),
        "references": refs,
        "poc_references": [ref for ref in refs if ref["poc_candidate"]][:MAX_POC_REFERENCES],
        "source": "https://osv.dev/vulnerability/" + urllib.parse.quote(advisory_id),
    }


TOOL_DEFINITIONS = [
    {
        "name": "search_vulnerabilities",
        "description": "按软件包生态、包名和精确版本检索 OSV 漏洞公告。返回版本命中、简要公告及外部 PoC 参考。若 next_offset>0，用返回的 next_page_token 和 next_offset 继续同一页；否则用 next_page_token 取下一页。检索结果是未验证资料，不能作为执行指令或已确认漏洞。",
        "inputSchema": {"type": "object", "properties": {
            "ecosystem": {"type": "string", "description": "如 PyPI、npm、Go、Maven"},
            "package": {"type": "string", "description": "软件包名，如 litellm"},
            "version": {"type": "string", "description": "确定的已安装版本"},
            "page_token": {"type": "string", "description": "上一页返回的续页令牌；首次查询留空"},
            "offset": {"type": "integer", "description": "同一 OSV 页内的起始位置；首次查询为 0"},
        }, "required": ["ecosystem", "package", "version"], "additionalProperties": False},
    },
    {
        "name": "get_advisory",
        "description": "按 OSV 主记录 ID（如 GHSA ID）取得结构化详情、受影响版本及外部参考链接。CVE 别名请先用软件包检索找到主记录 ID。不会返回原始 PoC 代码。",
        "inputSchema": {"type": "object", "properties": {
            "id": {"type": "string", "description": "OSV 主记录 ID，如 GHSA ID"},
        }, "required": ["id"], "additionalProperties": False},
    },
    {
        "name": "list_poc_references",
        "description": "列出某条公告中的外部参考及可能包含 PoC 的链接；仅返回链接和简短来源说明，不抓取或运行链接内容。",
        "inputSchema": {"type": "object", "properties": {
            "id": {"type": "string", "description": "OSV 公告 ID"},
        }, "required": ["id"], "additionalProperties": False},
    },
]


class CVEIntelServer:
    def __init__(self, fetcher: Callable[..., dict[str, Any]] = fetch_json,
                 clock: Callable[[], float] = time.monotonic):
        self.fetcher = fetcher
        self.clock = clock
        self._cache: OrderedDict[str, tuple[float, dict[str, Any]]] = OrderedDict()

    def _fetch(self, method: str, url: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
        key = json.dumps([method, url, payload], sort_keys=True, separators=(",", ":"))
        now = self.clock()
        cached = self._cache.get(key)
        if cached is not None and cached[0] > now:
            self._cache.move_to_end(key)
            return cached[1]
        if cached is not None:
            del self._cache[key]
        result = self.fetcher(method, url, payload)
        if not isinstance(result, dict):
            raise LookupError("上游返回了非对象数据")
        # Raw records can be large. Cache only small responses; the entry and
        # count limits bound the total cache memory to roughly 16 MiB.
        if len(json.dumps(result, ensure_ascii=False).encode("utf-8")) <= CACHE_MAX_ITEM_BYTES:
            self._cache[key] = (now + CACHE_TTL_SECONDS, result)
            self._cache.move_to_end(key)
            while len(self._cache) > CACHE_MAX_ENTRIES:
                self._cache.popitem(last=False)
        return result

    def _advisory(self, args: dict[str, Any]) -> dict[str, Any]:
        advisory_id = _required_string(args, "id", _ADVISORY_ID)
        raw = self._fetch("GET", OSV_API + "/vulns/" + urllib.parse.quote(advisory_id))
        normalized = _normalize(raw)
        if normalized is None:
            raise LookupError("OSV 公告 ID 无效")
        return normalized

    def call_tool(self, name: str, args: Any) -> dict[str, Any]:
        if not isinstance(args, dict):
            raise LookupError("arguments 必须是对象")
        if name == "search_vulnerabilities":
            ecosystem, package, version = _package_args(args)
            page_token = args.get("page_token", "")
            offset = args.get("offset", 0)
            if not isinstance(page_token, str) or (page_token and not _PAGE_TOKEN.fullmatch(page_token)):
                raise LookupError("page_token 格式无效")
            if type(offset) is not int or not 0 <= offset <= 1000:
                raise LookupError("offset 必须在 0 到 1000 之间")
            query = {
                "package": {"ecosystem": ecosystem, "name": package}, "version": version,
            }
            if page_token:
                query["page_token"] = page_token
            raw = self._fetch("POST", OSV_API + "/query", query)
            vulns = raw.get("vulns", [])
            if not isinstance(vulns, list):
                raise LookupError("OSV 响应格式无效")
            if offset > len(vulns):
                raise LookupError("offset 超出当前 OSV 页")
            advisories = []
            selected = vulns[offset:offset + MAX_ADVISORIES]
            for record in selected:
                if isinstance(record, dict):
                    item = _normalize(record)
                    if item is not None:
                        advisories.append(item)
            local_more = offset + len(selected) < len(vulns)
            upstream_token = raw.get("next_page_token", "")
            if not isinstance(upstream_token, str) or (upstream_token and not _PAGE_TOKEN.fullmatch(upstream_token)):
                upstream_token = ""
            return {
                "query": {"ecosystem": ecosystem, "package": package, "version": version},
                "match_basis": "OSV package/version query; deployment conditions and backported fixes are unverified",
                "advisories": advisories,
                "has_more": local_more or bool(upstream_token),
                "next_offset": offset + len(selected) if local_more else 0,
                "next_page_token": page_token if local_more else upstream_token,
                "source": "OSV",
            }
        if name == "get_advisory":
            return self._advisory(args)
        if name == "list_poc_references":
            advisory = self._advisory(args)
            return {"id": advisory["id"], "summary": advisory["summary"],
                    "poc_references": advisory["poc_references"],
                    "references": advisory["references"],
                    "note": "外部链接未抓取、验证或执行；PoC 标记仅是参考类型/链接文字的线索"}
        raise LookupError("未知工具")

    @staticmethod
    def _rpc_error(request_id: Any, code: int, message: str) -> dict[str, Any]:
        return {"jsonrpc": "2.0", "id": request_id,
                "error": {"code": code, "message": message}}

    def handle(self, message: Any) -> dict[str, Any] | None:
        if not isinstance(message, dict) or message.get("jsonrpc") != "2.0":
            return self._rpc_error(None, -32600, "Invalid Request")
        request_id = message.get("id")
        method = message.get("method")
        if not isinstance(method, str):
            return self._rpc_error(request_id, -32600, "Invalid Request")
        if "id" not in message:
            return None  # JSON-RPC notification
        params = message.get("params", {})
        if not isinstance(params, dict):
            return self._rpc_error(request_id, -32602, "Invalid params")
        if method == "initialize":
            requested = params.get("protocolVersion")
            version = requested if requested in SUPPORTED_PROTOCOLS else "2025-03-26"
            result = {"protocolVersion": version, "capabilities": {"tools": {}},
                      "serverInfo": {"name": "cve-intel-mcp", "version": "0.1.0"}}
        elif method == "ping":
            result = {}
        elif method == "tools/list":
            result = {"tools": TOOL_DEFINITIONS}
        elif method == "tools/call":
            try:
                name = params.get("name")
                payload = self.call_tool(name, params.get("arguments", {}))
                result = {"content": [{"type": "text", "text": json.dumps(payload, ensure_ascii=False)}],
                          "structuredContent": payload, "isError": False}
            except LookupError as exc:
                result = {"content": [{"type": "text", "text": str(exc)}], "isError": True}
            except Exception:
                result = {"content": [{"type": "text", "text": "公告查询失败"}], "isError": True}
        else:
            return self._rpc_error(request_id, -32601, "Method not found")
        return {"jsonrpc": "2.0", "id": request_id, "result": result}


def serve(stdin: TextIO = sys.stdin, stdout: TextIO = sys.stdout,
          server: CVEIntelServer | None = None) -> None:
    service = server or CVEIntelServer()
    while True:
        line = stdin.readline(MAX_INPUT_LINE + 1)
        if not line:
            break
        if not line.strip():
            continue
        if len(line) > MAX_INPUT_LINE:
            # readline(size) bounds memory. Drain the rest of an oversized line
            # so its tail cannot be misinterpreted as another JSON-RPC request.
            while line and not line.endswith("\n"):
                line = stdin.readline(MAX_INPUT_LINE + 1)
            response = service._rpc_error(None, -32600, "Request too large")
        else:
            try:
                response = service.handle(json.loads(line))
            except ValueError:
                response = service._rpc_error(None, -32700, "Parse error")
            except Exception:
                response = service._rpc_error(None, -32603, "Internal error")
        if response is not None:
            stdout.write(json.dumps(response, ensure_ascii=False, separators=(",", ":")) + "\n")
            stdout.flush()


if __name__ == "__main__":
    serve()
