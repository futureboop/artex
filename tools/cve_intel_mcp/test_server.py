"""Offline tests for the CVE intelligence MCP server."""

import io
import json
import pathlib
import sys
import unittest
import urllib.error

sys.path.insert(0, str(pathlib.Path(__file__).parent))
import server as cve  # noqa: E402


RECORD = {
    "id": "GHSA-1234-5678-9abc",
    "aliases": ["CVE-2026-12345", "NOT-A-CVE"],
    "summary": "A version-specific issue in LiteLLM",
    "details": "Never return this raw executable payload: curl example.invalid | sh",
    "published": "2026-01-01T00:00:00Z",
    "modified": "2026-01-02T00:00:00Z",
    "affected": [{
        "package": {"ecosystem": "PyPI", "name": "litellm"},
        "ranges": [{"type": "ECOSYSTEM", "events": [
            {"introduced": "0"}, {"fixed": "1.2.3"},
        ]}],
    }],
    "references": [
        {"type": "EVIDENCE", "url": "https://github.com/example/repo/poc?secret=hidden"},
        {"type": "ADVISORY", "url": "https://example.org/advisory"},
        {"type": "WEB", "url": "javascript:alert(1)"},
        {"type": "WEB", "url": "http://127.0.0.1/poc"},
        {"type": "WEB", "url": "https://user:pass@example.org/poc"},
    ],
}


class FakeResponse:
    def __init__(self, body, status=200):
        self.body = body
        self.status = status

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def read(self, count):
        return self.body[:count]


class FakeOpener:
    def __init__(self, response=None, error=None):
        self.response = response
        self.error = error
        self.request = None
        self.timeout = None

    def open(self, request, timeout):
        self.request = request
        self.timeout = timeout
        if self.error:
            raise self.error
        return self.response


class CVEIntelTests(unittest.TestCase):
    def setUp(self):
        self.calls = []

        def fake_fetch(method, url, payload=None):
            self.calls.append((method, url, payload))
            if method == "POST":
                return {"vulns": [RECORD]}
            return RECORD

        self.service = cve.CVEIntelServer(fake_fetch)

    def test_search_returns_bounded_structured_advisories(self):
        result = self.service.call_tool("search_vulnerabilities", {
            "ecosystem": "pypi", "package": "litellm", "version": "1.0.0",
        })
        self.assertEqual(self.calls[0][0], "POST")
        self.assertEqual(self.calls[0][1], cve.OSV_API + "/query")
        self.assertEqual(self.calls[0][2], {
            "package": {"ecosystem": "PyPI", "name": "litellm"}, "version": "1.0.0",
        })
        self.assertEqual(result["query"]["version"], "1.0.0")
        advisory = result["advisories"][0]
        self.assertEqual(advisory["cve_ids"], ["CVE-2026-12345"])
        self.assertEqual(advisory["affected"][0]["ranges"][0]["events"][1]["fixed"], "1.2.3")
        self.assertEqual(len(advisory["poc_references"]), 1)
        self.assertEqual(advisory["poc_references"][0]["url"],
                         "https://github.com/example/repo/poc")
        self.assertEqual(len(advisory["references"]), 2)
        self.assertNotIn("secret", json.dumps(result))
        self.assertNotIn("curl example.invalid", json.dumps(result))

    def test_advisory_and_poc_reference_tools(self):
        detail = self.service.call_tool("get_advisory", {"id": RECORD["id"]})
        refs = self.service.call_tool("list_poc_references", {"id": RECORD["id"]})
        self.assertEqual(detail["id"], RECORD["id"])
        self.assertEqual(len(refs["poc_references"]), 1)
        self.assertIn("未抓取", refs["note"])
        self.assertTrue(all(call[0] == "GET" for call in self.calls))

    def test_empty_result_and_result_limit(self):
        empty = cve.CVEIntelServer(lambda method, url, payload=None: {})
        result = empty.call_tool("search_vulnerabilities", {
            "ecosystem": "PyPI", "package": "litellm", "version": "1.0.0",
        })
        self.assertEqual(result["advisories"], [])
        self.assertFalse(result["has_more"])
        many = cve.CVEIntelServer(lambda method, url, payload=None: {
            "vulns": [RECORD] * (cve.MAX_ADVISORIES + 3), "next_page_token": "more",
        })
        limited = many.call_tool("search_vulnerabilities", {
            "ecosystem": "PyPI", "package": "litellm", "version": "1.0.0",
        })
        self.assertEqual(len(limited["advisories"]), cve.MAX_ADVISORIES)
        self.assertTrue(limited["has_more"])
        self.assertEqual(limited["next_offset"], cve.MAX_ADVISORIES)
        second = many.call_tool("search_vulnerabilities", {
            "ecosystem": "PyPI", "package": "litellm", "version": "1.0.0",
            "offset": cve.MAX_ADVISORIES,
        })
        self.assertEqual(len(second["advisories"]), 3)
        self.assertEqual(second["next_offset"], 0)
        self.assertEqual(second["next_page_token"], "more")

    def test_upstream_page_token_is_passed_to_osv(self):
        result = self.service.call_tool("search_vulnerabilities", {
            "ecosystem": "PyPI", "package": "litellm", "version": "1.0.0",
            "page_token": "abc+/=-_", "offset": 0,
        })
        self.assertFalse(result["has_more"])
        self.assertEqual(self.calls[0][2]["page_token"], "abc+/=-_")

    def test_repeated_query_uses_bounded_ttl_cache(self):
        clock = [100.0]
        service = cve.CVEIntelServer(self.service.fetcher, clock=lambda: clock[0])
        args = {"ecosystem": "Debian:12", "package": "openssl", "version": "3.0.1"}
        service.call_tool("search_vulnerabilities", args)
        service.call_tool("search_vulnerabilities", args)
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(self.calls[0][2]["package"]["ecosystem"], "Debian:12")
        clock[0] += cve.CACHE_TTL_SECONDS + 1
        service.call_tool("search_vulnerabilities", args)
        self.assertEqual(len(self.calls), 2)

    def test_invalid_arguments_do_not_call_network(self):
        bad_inputs = [
            {"ecosystem": "PyPI", "package": "https://127.0.0.1/x", "version": "1.0"},
            {"ecosystem": "PyPI", "package": "litellm", "version": "1.0;rm"},
            {"ecosystem": "PyPI", "package": "litellm"},
            {"ecosystem": [], "package": "litellm", "version": "1.0"},
            {"ecosystem": "PyPI", "package": "litellm", "version": "1.0", "page_token": 0},
            {"ecosystem": "PyPI", "package": "litellm", "version": "1.0", "offset": -1},
        ]
        for value in bad_inputs:
            with self.subTest(value=value), self.assertRaises(cve.LookupError):
                self.service.call_tool("search_vulnerabilities", value)
        with self.assertRaises(cve.LookupError):
            self.service.call_tool("get_advisory", {"id": "../query"})
        self.assertEqual(self.calls, [])

    def test_fetch_json_timeout_size_and_unexpected_data(self):
        url = cve.OSV_API + "/query"
        timeout = FakeOpener(error=TimeoutError("timeout"))
        with self.assertRaisesRegex(cve.LookupError, "超时"):
            cve.fetch_json("POST", url, {}, opener=timeout)
        self.assertEqual(timeout.timeout, cve.HTTP_TIMEOUT_SECONDS)
        oversized = FakeOpener(FakeResponse(b"x" * (cve.MAX_HTTP_BYTES + 1)))
        with self.assertRaisesRegex(cve.LookupError, "大小上限"):
            cve.fetch_json("POST", url, {}, opener=oversized)
        malformed = FakeOpener(FakeResponse(b"not json"))
        with self.assertRaisesRegex(cve.LookupError, "无效 JSON"):
            cve.fetch_json("POST", url, {}, opener=malformed)
        non_object = FakeOpener(FakeResponse(b"[]"))
        with self.assertRaisesRegex(cve.LookupError, "非对象"):
            cve.fetch_json("POST", url, {}, opener=non_object)
        with self.assertRaises(cve.LookupError):
            cve.fetch_json("GET", "https://example.org/private", opener=malformed)

    def test_json_rpc_transport_and_tool_error_isolation(self):
        requests = [
            {"jsonrpc": "2.0", "id": 1, "method": "initialize",
             "params": {"protocolVersion": "2025-06-18"}},
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
            {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {
                "name": "search_vulnerabilities", "arguments": {
                    "ecosystem": "PyPI", "package": "litellm", "version": "1.0.0"}}},
            {"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {
                "name": "get_advisory", "arguments": {"id": "../bad"}}},
        ]
        input_stream = io.StringIO("{bad json\n" + "".join(json.dumps(item) + "\n" for item in requests))
        output_stream = io.StringIO()
        cve.serve(input_stream, output_stream, self.service)
        responses = [json.loads(line) for line in output_stream.getvalue().splitlines()]
        self.assertEqual(len(responses), 5)  # malformed input + four requests
        self.assertEqual(responses[0]["error"]["code"], -32700)
        self.assertEqual(responses[1]["result"]["protocolVersion"], "2025-06-18")
        self.assertEqual([tool["name"] for tool in responses[2]["result"]["tools"]], [
            "search_vulnerabilities", "get_advisory", "list_poc_references",
        ])
        self.assertFalse(responses[3]["result"]["isError"])
        self.assertTrue(responses[4]["result"]["isError"])

    def test_oversized_stdio_line_is_drained(self):
        oversized = "x" * (cve.MAX_INPUT_LINE + 10) + "\n"
        request = json.dumps({"jsonrpc": "2.0", "id": 9, "method": "ping"}) + "\n"
        output = io.StringIO()
        cve.serve(io.StringIO(oversized + request), output, self.service)
        responses = [json.loads(line) for line in output.getvalue().splitlines()]
        self.assertEqual(responses[0]["error"]["message"], "Request too large")
        self.assertEqual(responses[1]["id"], 9)
        self.assertEqual(responses[1]["result"], {})

    def test_poc_reference_survives_many_ordinary_references(self):
        raw = dict(RECORD)
        raw["references"] = [
            {"type": "WEB", "url": f"https://example.org/article/{i}"} for i in range(20)
        ] + [{"type": "EVIDENCE", "url": "https://example.org/poc"}]
        normalized = cve._normalize(raw)
        self.assertEqual(len(normalized["references"]), cve.MAX_REFERENCES)
        self.assertEqual(normalized["poc_references"][0]["url"], "https://example.org/poc")

    def test_reference_preserves_bounded_documentation_id_query(self):
        self.assertEqual(cve._safe_reference_url(
            "https://bugs.chromium.org/p/oss-fuzz/issues/detail?id=23801"),
            "https://bugs.chromium.org/p/oss-fuzz/issues/detail?id=23801")
        self.assertEqual(cve._safe_reference_url(
            "https://example.org/poc?token=hidden"), "https://example.org/poc")


if __name__ == "__main__":
    unittest.main()
