import os
import asyncio
import io
import json
import zipfile
from pathlib import Path
from unittest.mock import patch

import pytest

import tronclass_mcp


class FakeResponse:
    def __init__(self, status_code=200, json_data=None, text="", headers=None, ok=None, content_type="application/json"):
        self.status_code = status_code
        self._json_data = json_data
        self.text = text
        self.headers = headers or {}
        if content_type and "Content-Type" not in self.headers:
            self.headers["Content-Type"] = content_type
        self.ok = status_code < 400 if ok is None else ok

    def json(self):
        if self._json_data is None:
            raise ValueError("no json")
        return self._json_data


class FakeSession:
    def __init__(self, responses=None):
        self.responses = list(responses or [])
        self.calls = []
        self.cookies = {"session": "cookie-value"}

    def _next(self):
        if not self.responses:
            raise AssertionError("No more fake responses queued")
        return self.responses.pop(0)

    def post(self, url, **kwargs):
        self.calls.append(("POST", url, kwargs))
        return self._next()

    def get(self, url, **kwargs):
        self.calls.append(("GET", url, kwargs))
        return self._next()

    def request(self, method, url, **kwargs):
        self.calls.append((method.upper(), url, kwargs))
        return self._next()


class StubClient:
    def __init__(self):
        self.config = tronclass_mcp.TronClassConfig(
            base_url="https://elearn2.fju.edu.tw",
            username="demo",
            password="demo",
            verify_tls=True,
        )
        self.calls = []

    def auth_status(self):
        return {"user_id": 512982, "has_session_id": True}

    def request(self, method, path, params=None, json_body=None, form_body=None):
        self.calls.append(
            {
                "method": method,
                "path": path,
                "params": params,
                "json_body": json_body,
                "form_body": form_body,
            }
        )
        return {
            "method": method,
            "path": path,
            "params": params,
            "json_body": json_body,
            "form_body": form_body,
            "ok": True,
        }

    def upload_file(self, file_path, *, name=None, parent_type=None, parent_id=0, source=""):
        self.calls.append(
            {
                "method": "UPLOAD_FILE",
                "file_path": file_path,
                "name": name,
                "parent_type": parent_type,
                "parent_id": parent_id,
                "source": source,
            }
        )
        return {"ok": True, "upload": {"id": 123, "name": name or Path(file_path).name}}

    def upload_bytes(self, content, name, *, parent_type=None, parent_id=0, source=""):
        self.calls.append(
            {
                "method": "UPLOAD_BYTES",
                "content": content,
                "name": name,
                "parent_type": parent_type,
                "parent_id": parent_id,
                "source": source,
            }
        )
        return {"ok": True, "upload": {"id": 124, "name": name}}

    def submit_homework_uploads(self, activity_id, upload_ids, *, comment="", draft=False, user_id=None):
        self.calls.append(
            {
                "method": "SUBMIT_HOMEWORK_UPLOADS",
                "activity_id": activity_id,
                "upload_ids": upload_ids,
                "comment": comment,
                "draft": draft,
                "user_id": user_id,
            }
        )
        return {"ok": True, "submission": {"id": 456, "activity_id": activity_id, "uploads": upload_ids}}

    def list_peer_review_todos(self):
        self.calls.append({"method": "LIST_PEER_REVIEW_TODOS"})
        return {"ok": True, "count": 1, "items": [{"id": 2862999, "not_scored_num": 15}]}

    def get_peer_submission(self, activity_id, submitter_id):
        self.calls.append({"method": "GET_PEER_SUBMISSION", "activity_id": activity_id, "submitter_id": submitter_id})
        return {"ok": True, "data": {"id": 21586320, "activity_id": activity_id, "submitter_id": submitter_id}}

    def submit_peer_review_score(
        self,
        activity_id,
        submitter_id,
        score,
        comment,
        *,
        inter_score_id=None,
        upload_ids=None,
        rubric_score=None,
    ):
        self.calls.append(
            {
                "method": "SUBMIT_PEER_REVIEW_SCORE",
                "activity_id": activity_id,
                "submitter_id": submitter_id,
                "score": score,
                "comment": comment,
                "inter_score_id": inter_score_id,
                "upload_ids": upload_ids,
                "rubric_score": rubric_score,
            }
        )
        return {"ok": True, "submission": {"id": 21586320, "activity_id": activity_id}, "result": {"path": f"/api/inter-scores/{inter_score_id}"}}


def _office_zip(parts):
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for name, xml in parts.items():
            archive.writestr(name, xml)
    return buffer.getvalue()


class FileStubClient(StubClient):
    def __init__(self, activity=None, download=None):
        super().__init__()
        self.activity = activity
        self.download = download

    def request(self, method, path, params=None, json_body=None, form_body=None):
        self.calls.append({"method": method, "path": path, "params": params})
        return {"ok": True, "status": 200, "data": self.activity}

    def download_upload(self, *, upload_id=None, reference_id=None):
        self.calls.append({"method": "DOWNLOAD", "upload_id": upload_id, "reference_id": reference_id})
        return self.download


def _run_tool(server, name, args=None):
    loop = asyncio.new_event_loop()
    try:
        asyncio.set_event_loop(loop)
        result = loop.run_until_complete(server._tool_manager.call_tool(name, args or {}))
    finally:
        loop.close()
        asyncio.set_event_loop(None)
    return json.loads(result) if isinstance(result, str) else result


@pytest.fixture(autouse=True)
def _clear_env(monkeypatch):
    monkeypatch.delenv("TRONCLASS_USERNAME", raising=False)
    monkeypatch.delenv("TRONCLASS_PASSWORD", raising=False)
    monkeypatch.delenv("TRONCLASS_BASE_URL", raising=False)
    monkeypatch.delenv("TRONCLASS_VERIFY_TLS", raising=False)
    monkeypatch.delenv("TRONCLASS_TOOLSET", raising=False)
    monkeypatch.delenv("TRONCLASS_RAW_API_WRITE_ALLOW", raising=False)
    monkeypatch.delenv("TRONCLASS_DOWNLOAD_HOSTS", raising=False)
    monkeypatch.delenv("TRONCLASS_MAX_OUTPUT_CHARS", raising=False)
    monkeypatch.delenv("TRONCLASS_PUBLIC_URL", raising=False)
    monkeypatch.delenv("TRONCLASS_DOWNLOAD_CACHE_SECONDS", raising=False)
    monkeypatch.delenv("TRONCLASS_DOWNLOAD_LINK_SECONDS", raising=False)
    monkeypatch.delenv("TRONCLASS_UPLOAD_LINK_SECONDS", raising=False)
    monkeypatch.delenv("TRONCLASS_UPLOAD_MAX_MB", raising=False)
    monkeypatch.delenv("TRONCLASS_RAW_API_READ_ONLY", raising=False)


class TestCatalogHelpers:
    def test_catalog_search_filters(self):
        result = tronclass_mcp._catalog_search(group="notes", method="GET", limit=20)
        assert result["total_matches"] >= 1
        assert all(item["group"] == "notes" for item in result["items"])
        assert all("GET" in item["methods"] for item in result["items"])

    def test_catalog_search_by_text(self):
        result = tronclass_mcp._catalog_search(search="my-courses", limit=5)
        assert result["total_matches"] >= 1
        assert any("my-courses" in item["url"] for item in result["items"])

    def test_catalog_group_summary_contains_major_families(self):
        summary = tronclass_mcp._catalog_group_summary()
        groups = {item["group"] for item in summary}
        assert {"activities", "course", "calendar-events", "resource-groups", "submissions"}.issubset(groups)

    def test_compact_result_extracts_primary_payload(self):
        payload = {"status": 200, "ok": True, "data": {"notes": [{"id": 1}], "other": []}}
        compact = tronclass_mcp._compact_result(payload, "notes")
        assert compact["count"] == 1
        assert compact["items"] == [{"id": 1}]
        assert compact["collection_key"] == "notes"


class TestClientLogin:
    def test_login_flow_uses_cas_api(self):
        session = FakeSession(
            responses=[
                FakeResponse(status_code=201, headers={"Location": "http://elearn2.fju.edu.tw/cas/v1/tickets/TGT-demo", "Content-Type": "text/html"}),
                FakeResponse(status_code=200, text="ST-demo", content_type="text/plain"),
                FakeResponse(status_code=200, json_data={"user_id": 512982}, headers={"X-SESSION-ID": "V2-1-demo"}),
            ]
        )
        client = tronclass_mcp.TronClassClient(
            tronclass_mcp.TronClassConfig(username="user", password="pass"),
            session=session,
        )

        status = client.auth_status()

        assert status["user_id"] == 512982
        assert client.session_id == "V2-1-demo"
        assert session.calls[0][1].endswith("/cas/v1/tickets")
        assert session.calls[1][1] == "https://elearn2.fju.edu.tw/cas/v1/tickets/TGT-demo"
        assert session.calls[2][1].endswith("/api/cas-login")

    def test_request_retries_once_after_401(self):
        session = FakeSession(
            responses=[
                FakeResponse(status_code=201, headers={"Location": "http://elearn2.fju.edu.tw/cas/v1/tickets/TGT-one", "Content-Type": "text/html"}),
                FakeResponse(status_code=200, text="ST-one", content_type="text/plain"),
                FakeResponse(status_code=200, json_data={"user_id": 1}, headers={"X-SESSION-ID": "SID-one"}),
                FakeResponse(status_code=401, json_data={"message": "expired"}),
                FakeResponse(status_code=201, headers={"Location": "http://elearn2.fju.edu.tw/cas/v1/tickets/TGT-two", "Content-Type": "text/html"}),
                FakeResponse(status_code=200, text="ST-two", content_type="text/plain"),
                FakeResponse(status_code=200, json_data={"user_id": 1}, headers={"X-SESSION-ID": "SID-two"}),
                FakeResponse(status_code=200, json_data={"todo_list": []}),
            ]
        )
        client = tronclass_mcp.TronClassClient(
            tronclass_mcp.TronClassConfig(username="user", password="pass"),
            session=session,
        )

        result = client.request("GET", "/api/todos")

        assert result["status"] == 200
        assert client.session_id == "SID-two"
        request_calls = [call for call in session.calls if call[0] == "GET" and call[1].endswith("/api/todos")]
        assert len(request_calls) == 2

    def _logged_in_client(self, responses):
        session = FakeSession(responses=responses)
        client = tronclass_mcp.TronClassClient(
            tronclass_mcp.TronClassConfig(username="user", password="pass"),
            session=session,
        )
        client._session_id = "SID"
        return client, session

    def test_request_does_not_follow_redirects_off_host(self):
        client, session = self._logged_in_client([
            FakeResponse(status_code=302, headers={"Location": "https://evil.example.com/steal"}, content_type=None),
        ])
        result = client.request("GET", "/api/x")
        assert result["ok"] is False and result["redirect"] == "https://evil.example.com/steal"
        assert len(session.calls) == 1
        assert session.calls[0][2]["allow_redirects"] is False

    def test_request_follows_same_host_api_redirects(self):
        client, session = self._logged_in_client([
            FakeResponse(status_code=301, headers={"Location": "/api/y?page=2"}, content_type=None),
            FakeResponse(status_code=200, json_data={"done": True}),
        ])
        result = client.request("GET", "/api/x")
        assert result["data"] == {"done": True}
        assert session.calls[1][1].endswith("/api/y?page=2")

    def test_request_does_not_replay_writes_on_redirect(self):
        client, session = self._logged_in_client([
            FakeResponse(status_code=302, headers={"Location": "/api/y"}, content_type=None),
        ])
        result = client.request("POST", "/api/x", json_body={"a": 1})
        assert result["ok"] is False and result["redirect"] == "/api/y"
        assert len(session.calls) == 1

    def test_json_labelled_as_html_is_parsed(self):
        response = FakeResponse(status_code=200, text='{"a": 1}', content_type="text/html")
        assert tronclass_mcp.TronClassClient._normalize_response(response)["data"] == {"a": 1}

    def test_raw_api_helpers(self):
        path, query = tronclass_mcp._raw_api_target("/api/a?x=1&x=2&y=3#frag", "https://elearn2.fju.edu.tw")
        assert path == "/api/a" and query == {"x": ["1", "2"], "y": "3"}
        assert tronclass_mcp._raw_api_params({"b": False, "l": [1, 2], "o": [{"k": 1}]}) == {"b": "false", "l": [1, 2], "o": '[{"k":1}]'}
        with pytest.raises(tronclass_mcp.TronClassError):
            tronclass_mcp._raw_api_target("https://elearn2.fju.edu.tw.evil.com/api/a", "https://elearn2.fju.edu.tw")
        with pytest.raises(tronclass_mcp.TronClassError):
            tronclass_mcp._raw_api_target("/api/a\\..\\b", "https://elearn2.fju.edu.tw")
        assert tronclass_mcp._raw_writes_open("student") and not tronclass_mcp._raw_writes_open("read")

    def test_request_rejects_non_api_paths(self):
        client = tronclass_mcp.TronClassClient(
            tronclass_mcp.TronClassConfig(username="user", password="pass"),
            session=FakeSession(),
        )
        with pytest.raises(tronclass_mcp.TronClassError):
            client.request("GET", "/dashboard")


@pytest.mark.skipif(not tronclass_mcp._MCP_SERVER_AVAILABLE, reason="mcp package not installed")
class _SubmitClient(tronclass_mcp.TronClassClient):
    def __init__(self, first_ok=True):
        super().__init__(tronclass_mcp.TronClassConfig(username="u", password="p"), session=FakeSession())
        self.first_ok = first_ok
        self.sent = []

    def auth_status(self):
        return {"user_id": 482135}

    def request(self, method, path, *, params=None, json_body=None, form_body=None, **kwargs):
        self.sent.append((method, path, json_body))
        if method == "POST" and path.endswith("/submissions"):
            return {"ok": self.first_ok, "status": 201 if self.first_ok else 500}
        return {"ok": True, "status": 200, "data": {"id": 1}}


class TestSubmitHomework:
    def test_posts_web_app_body_to_submissions(self):
        client = _SubmitClient()
        result = client.submit_homework_uploads(3216811, [38808787, "38808706"])
        assert result["ok"] is True
        posts = [call for call in client.sent if call[0] == "POST"]
        assert posts == [(
            "POST",
            "/api/course/activities/3216811/submissions",
            {
                "comment": "",
                "uploads": [38808787, 38808706],
                "slides": [],
                "is_draft": False,
                "mode": "normal",
                "other_resources": [],
                "uploads_in_rich_text": [],
            },
        )]
        assert client.sent[-1] == ("GET", "/api/course/activities/3216811/students/482135/submission", None)

    def test_falls_back_to_legacy_endpoint(self):
        client = _SubmitClient(first_ok=False)
        result = client.submit_homework_uploads(7, [1], draft=True)
        posts = [call for call in client.sent if call[0] == "POST"]
        assert posts[1] == ("POST", "/api/course/activities/7/students/482135/submission", {"comment": "", "uploads": [{"id": 1}], "is_draft": True})
        assert result["ok"] is True and result["result"]["first_attempt"]["status"] == 500


class TestFileHelpers:
    def test_collect_uploads_walks_nested_activities(self):
        data = {
            "activities": [
                {"id": 1, "title": "Week 1", "uploads": [{"id": 10, "reference_id": 100, "name": "a.pdf", "size": 3}]},
                {"id": 2, "title": "Week 2", "uploads": [], "sub": {"uploads": [{"id": 11, "name": "b.pptx"}]}},
            ]
        }
        files = tronclass_mcp._collect_uploads(data)
        assert [f["upload_id"] for f in files] == [10, 11]
        assert files[0]["reference_id"] == 100
        assert files[0]["activity_title"] == "Week 1"

    def test_extract_text_docx_and_pptx(self):
        docx = _office_zip({"word/document.xml": "<w:document><w:p><w:t>Hello &amp; hi</w:t></w:p><w:p><w:t>Line 2</w:t></w:p></w:document>"})
        pptx = _office_zip(
            {
                "ppt/slides/slide2.xml": "<p:sld><a:p><a:t>Second</a:t></a:p></p:sld>",
                "ppt/slides/slide10.xml": "<p:sld><a:p><a:t>Tenth</a:t></a:p></p:sld>",
                "ppt/slides/slide1.xml": "<p:sld><a:p><a:t>First</a:t></a:p></p:sld>",
            }
        )
        assert tronclass_mcp._extract_text("n.docx", "", docx) == "Hello & hi\nLine 2"
        slides = tronclass_mcp._extract_text("s.pptx", "", pptx)
        assert slides.index("First") < slides.index("Second") < slides.index("Tenth")
        assert tronclass_mcp._extract_text("x.bin", "application/octet-stream", b"\x00") is None

    def test_filename_from_disposition(self):
        assert tronclass_mcp._filename_from_disposition("attachment; filename*=UTF-8''%E8%AC%9B%E7%BE%A9.pdf") == "講義.pdf"
        assert tronclass_mcp._filename_from_disposition('attachment; filename="notes.txt"') == "notes.txt"
        assert tronclass_mcp._filename_from_disposition("") is None


class TestMcpServer:
    def test_tools_registered(self):
        server = tronclass_mcp.create_mcp_server(client=StubClient(), toolset="all")
        tool_names = {tool.name for tool in server._tool_manager.list_tools()}
        assert {
            "server_info",
            "auth_status",
            "endpoint_catalog",
            "endpoint_groups",
            "raw_api",
            "list_todos",
            "list_my_courses",
            "list_courses_page",
            "get_course",
            "list_recently_visited_courses",
            "list_semesters",
            "list_calendar_events",
            "create_calendar_event",
            "update_calendar_event",
            "delete_calendar_event",
            "list_calendar_timetables",
            "create_calendar_timetable",
            "update_calendar_timetable",
            "list_course_activities",
            "get_activity",
            "create_activity",
            "update_activity",
            "delete_activity",
            "check_activity_delete",
            "get_activity_dependencies",
            "mark_activity_read",
            "get_homework",
            "update_homework",
            "list_exams",
            "create_exam",
            "delete_exam",
            "batch_delete_exams",
            "list_questionnaires",
            "list_submissions",
            "create_submission",
            "list_peer_review_todos",
            "get_peer_submission",
            "submit_peer_review_score",
            "list_notes",
            "create_note",
            "update_note",
            "delete_note",
            "list_grades",
            "list_org_bulletins",
            "create_org_bulletin",
            "update_org_bulletin",
            "delete_org_bulletin",
            "list_org_bulletin_classifications",
            "list_resource_groups",
            "get_resource_group",
            "create_resource_group",
            "update_resource_group",
            "delete_resource_group",
            "list_resource_group_folders",
            "list_resource_group_resources",
            "list_entries",
            "list_due",
            "list_activity_reads",
            "list_course_bulletins",
            "list_forum_categories",
            "list_forum_topics",
            "get_forum_topic",
            "resolve_url",
        }.issubset(tool_names)

    def test_endpoint_catalog_tool(self):
        server = tronclass_mcp.create_mcp_server(client=StubClient())
        result = _run_tool(server, "endpoint_catalog", {"group": "notes", "method": "GET", "limit": 10})
        assert result["total_matches"] >= 1
        assert all(item["group"] == "notes" for item in result["items"])

    def test_endpoint_groups_tool(self):
        server = tronclass_mcp.create_mcp_server(client=StubClient())
        result = _run_tool(server, "endpoint_groups")
        assert result["group_count"] >= 5
        assert any(group["group"] == "resource-groups" for group in result["groups"])

    def test_raw_api_tool_delegates_to_client(self):
        server = tronclass_mcp.create_mcp_server(client=StubClient())
        result = _run_tool(
            server,
            "raw_api",
            {
                "path": "/api/todos",
                "method": "GET",
                "params": {"page": 1},
            },
        )
        assert result["path"] == "/api/todos"
        assert result["params"] == {"page": 1}

    def test_list_course_activities_uses_expected_endpoint(self):
        client = StubClient()
        server = tronclass_mcp.create_mcp_server(client=client)
        result = _run_tool(server, "list_course_activities", {"course_id": 101})
        assert result["ok"] is True
        assert [call["path"] for call in client.calls] == ["/api/courses/101/activities", "/api/courses/101/exams"]
        assert all(call["method"] == "GET" for call in client.calls)

    def test_create_note_posts_body(self):
        client = StubClient()
        server = tronclass_mcp.create_mcp_server(client=client)
        result = _run_tool(server, "create_note", {"body": {"title": "A"}})
        assert result["path"] == "/api/notes"
        assert result["method"] == "POST"
        assert result["json_body"] == {"title": "A"}

    def test_update_resource_group_targets_item_endpoint(self):
        client = StubClient()
        server = tronclass_mcp.create_mcp_server(client=client, toolset="all")
        result = _run_tool(server, "update_resource_group", {"group_id": 7, "body": {"name": "Docs"}})
        assert result["path"] == "/api/resource-groups/7"
        assert result["method"] == "PUT"
        assert result["json_body"] == {"name": "Docs"}

    def test_batch_delete_exams_sends_json_body(self):
        client = StubClient()
        server = tronclass_mcp.create_mcp_server(client=client, toolset="all")
        result = _run_tool(server, "batch_delete_exams", {"exam_ids": [1, 2, 3]})
        assert result["path"] == "/api/exams/batch_delete"
        assert result["method"] == "DELETE"
        assert result["json_body"] == {"exam_ids": [1, 2, 3]}

    def test_list_resource_group_resources_passes_group_id(self):
        client = StubClient()
        server = tronclass_mcp.create_mcp_server(client=client)
        result = _run_tool(server, "list_resource_group_resources", {"group_id": 9})
        assert result["path"] == "/api/resource-groups/resources"
        assert result["params"] == {"group_id": 9}

    def test_upload_file_tool_delegates_to_client(self, tmp_path):
        upload = tmp_path / "answer.pdf"
        upload.write_bytes(b"pdf")
        client = StubClient()
        server = tronclass_mcp.create_mcp_server(client=client)

        result = _run_tool(
            server,
            "upload_file",
            {"file_path": str(upload), "name": "HW.pdf", "parent_type": "homework", "parent_id": 2975679},
        )

        assert result["upload"]["id"] == 123
        assert client.calls[-1] == {
            "method": "UPLOAD_FILE",
            "file_path": str(upload),
            "name": "HW.pdf",
            "parent_type": "homework",
            "parent_id": 2975679,
            "source": "",
        }

    def test_upload_file_content_tool_decodes_base64(self):
        client = StubClient()
        server = tronclass_mcp.create_mcp_server(client=client)

        result = _run_tool(
            server,
            "upload_file_content",
            {"name": "HW.pdf", "content_base64": "cGRm", "parent_type": "homework", "parent_id": 7},
        )

        assert result["upload"]["id"] == 124
        assert client.calls[-1] == {
            "method": "UPLOAD_BYTES",
            "content": b"pdf",
            "name": "HW.pdf",
            "parent_type": "homework",
            "parent_id": 7,
            "source": "",
        }

    def test_submit_homework_uploads_tool_delegates_to_client(self):
        client = StubClient()
        server = tronclass_mcp.create_mcp_server(client=client)

        result = _run_tool(
            server,
            "submit_homework_uploads",
            {"activity_id": 2975679, "upload_ids": [35331102], "comment": "done"},
        )

        assert result["submission"]["id"] == 456
        assert client.calls[-1] == {
            "method": "SUBMIT_HOMEWORK_UPLOADS",
            "activity_id": 2975679,
            "upload_ids": [35331102],
            "comment": "done",
            "draft": False,
            "user_id": None,
        }

    def test_peer_review_tools_delegate_to_client(self):
        client = StubClient()
        server = tronclass_mcp.create_mcp_server(client=client)

        todos = _run_tool(server, "list_peer_review_todos")
        submission = _run_tool(server, "get_peer_submission", {"activity_id": 2862999, "submitter_id": 314117})
        result = _run_tool(
            server,
            "submit_peer_review_score",
            {
                "activity_id": 2862999,
                "submitter_id": 314117,
                "score": 82.0,
                "comment": "優點是主題清楚，待改進是截圖可以再完整一點。",
                "inter_score_id": 5108154,
            },
        )

        assert todos["count"] == 1
        assert submission["data"]["submitter_id"] == 314117
        assert result["ok"] is True
        assert client.calls[-1] == {
            "method": "SUBMIT_PEER_REVIEW_SCORE",
            "activity_id": 2862999,
            "submitter_id": 314117,
            "score": 82.0,
            "comment": "優點是主題清楚，待改進是截圖可以再完整一點。",
            "inter_score_id": 5108154,
            "upload_ids": None,
            "rubric_score": None,
        }


class TestFileTools:
    def test_list_activity_files(self):
        client = FileStubClient(activity={"id": 5, "title": "HW", "uploads": [{"id": 7, "reference_id": 70, "name": "spec.pdf"}]})
        server = tronclass_mcp.create_mcp_server(client=client)
        result = _run_tool(server, "list_activity_files", {"activity_id": 5})
        assert client.calls[-1]["path"] == "/api/activities/5"
        assert result["count"] == 1
        assert result["files"][0]["upload_id"] == 7

    def test_download_file_returns_text(self):
        client = FileStubClient(download={"ok": True, "name": "notes.txt", "content_type": "text/plain; charset=utf-8", "content": "abcdef".encode()})
        server = tronclass_mcp.create_mcp_server(client=client)
        result = _run_tool(server, "download_file", {"reference_id": 70, "max_chars": 4})
        assert client.calls[-1] == {"method": "DOWNLOAD", "upload_id": None, "reference_id": 70}
        assert result["text"] == "abcd"
        assert result["truncated"] is True
        assert result["size"] == 6

    def test_download_file_returns_image_content(self):
        client = FileStubClient(download={"ok": True, "name": "fig.png", "content_type": "image/png", "content": b"\x89PNG"})
        server = tronclass_mcp.create_mcp_server(client=client)
        result = _run_tool(server, "download_file", {"upload_id": 7})
        assert result[1].type == "image"
        assert result[1].mimeType == "image/png"

    def test_download_file_saves_only_inside_download_dir(self, tmp_path, monkeypatch):
        monkeypatch.setenv("TRONCLASS_DOWNLOAD_DIR", str(tmp_path))
        client = FileStubClient(download={"ok": True, "name": "../../evil.txt", "content_type": "text/plain", "content": b"hi"})
        server = tronclass_mcp.create_mcp_server(client=client)
        result = _run_tool(server, "download_file", {"upload_id": 7, "save_to_download_dir": True})
        assert Path(result["saved_to"]) == tmp_path / "evil.txt"
        assert (tmp_path / "evil.txt").read_bytes() == b"hi"

    def test_client_download_follows_redirect_without_session_header(self):
        blob = FakeResponse(status_code=302, headers={"Location": "https://storage.example/signed?sig=1"}, content_type="text/html")
        session = FakeSession(responses=[blob])
        client = tronclass_mcp.TronClassClient(tronclass_mcp.TronClassConfig(username="u", password="p"), session=session)
        client._session_id = "SID"
        storage = FakeResponse(status_code=200, headers={"Content-Disposition": 'attachment; filename="a.pdf"'}, content_type="application/pdf")
        storage.content = b"%PDF"

        with patch.object(tronclass_mcp.requests, "get", return_value=storage) as get:
            result = client.download_upload(upload_id=9)

        assert session.calls[0][1].endswith("/api/uploads/9/blob")
        assert session.calls[0][2]["allow_redirects"] is False
        get.assert_called_once()
        assert get.call_args[0][0] == "https://storage.example/signed?sig=1"
        assert "headers" not in get.call_args[1]
        assert result == {"ok": True, "name": "a.pdf", "content_type": "application/pdf", "content": b"%PDF"}


class TestMain:
    def test_run_mcp_server_without_mcp_exits(self):
        with patch.object(tronclass_mcp, "_MCP_SERVER_AVAILABLE", False):
            with pytest.raises(SystemExit):
                tronclass_mcp.run_mcp_server()

    def test_http_transport_requires_token(self):
        with patch.object(tronclass_mcp, "create_mcp_server") as create:
            with pytest.raises(SystemExit):
                tronclass_mcp.run_mcp_server(transport="http", token=None)
        create.assert_not_called()

    def test_load_dotenv_does_not_override_existing(self, tmp_path, monkeypatch):
        env_file = tmp_path / ".env"
        env_file.write_text(
            "# comment\nTRONCLASS_USERNAME='student'\nexport TRONCLASS_MCP_PORT=9000\nTRONCLASS_PASSWORD=from_file\n",
            encoding="utf-8",
        )
        monkeypatch.delenv("TRONCLASS_USERNAME", raising=False)
        monkeypatch.delenv("TRONCLASS_MCP_PORT", raising=False)
        monkeypatch.setenv("TRONCLASS_PASSWORD", "from_shell")

        tronclass_mcp.load_dotenv(env_file, tmp_path / "missing.env")

        assert os.environ["TRONCLASS_USERNAME"] == "student"
        assert os.environ["TRONCLASS_MCP_PORT"] == "9000"
        assert os.environ["TRONCLASS_PASSWORD"] == "from_shell"


class RoutedClient(StubClient):
    """Answers GETs from a path -> payload table; unknown paths get a 404 like TronClass does."""

    def __init__(self, routes):
        super().__init__()
        self.routes = routes

    def request(self, method, path, params=None, json_body=None, form_body=None):
        self.calls.append({"method": method, "path": path, "params": params, "json_body": json_body})
        if path in self.routes:
            return {"ok": True, "status": 200, "data": self.routes[path]}
        return {"ok": False, "status": 404, "data": {"message": "未找到資源"}}


def _future(days):
    from datetime import datetime, timedelta, timezone

    return (datetime.now(timezone.utc) + timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%SZ")


class TestSecurity:
    def test_normalize_response_drops_headers_and_session_token(self):
        response = FakeResponse(
            json_data={"todo_list": []},
            headers={"Set-Cookie": "session=SECRET", "X-SESSION-ID": "SECRET", "Content-Type": "application/json"},
        )
        result = tronclass_mcp.TronClassClient._normalize_response(response)
        assert "headers" not in result
        assert "SECRET" not in json.dumps(result)
        assert result["data"] == {"todo_list": []}

    def test_normalize_response_does_not_decode_binary(self):
        response = FakeResponse(status_code=200, content_type="application/octet-stream")
        response.content = b"\x00\x01\x02"
        result = tronclass_mcp.TronClassClient._normalize_response(response)
        assert result["size"] == 3
        assert "text" not in result

    def test_normalize_response_trims_html_error_pages(self):
        response = FakeResponse(status_code=500, text="<html><body><div>系統錯誤</div></body></html>", content_type="text/html")
        result = tronclass_mcp.TronClassClient._normalize_response(response)
        assert result["text"] == "系統錯誤"

    def test_raw_api_refuses_writes_in_read_toolset(self):
        client = StubClient()
        server = tronclass_mcp.create_mcp_server(client=client, toolset="read")
        with pytest.raises(Exception, match="read-only"):
            _run_tool(server, "raw_api", {"path": "/api/notes", "method": "POST", "json_body": {"a": 1}})
        assert client.calls == []

    def test_raw_api_rejects_dot_dot(self):
        server = tronclass_mcp.create_mcp_server(client=StubClient())
        with pytest.raises(Exception, match=r"\.\."):
            _run_tool(server, "raw_api", {"path": "/api/../cas/v1/tickets"})

    def test_raw_api_write_allow_list(self, monkeypatch):
        monkeypatch.setenv("TRONCLASS_RAW_API_WRITE_ALLOW", "POST /api/topics/*/replies")
        client = StubClient()
        server = tronclass_mcp.create_mcp_server(client=client, toolset="read")
        result = _run_tool(server, "raw_api", {"path": "/api/topics/5/replies", "method": "post", "json_body": {"content": "hi"}})
        assert result["method"] == "POST"
        with pytest.raises(Exception, match="read-only"):
            _run_tool(server, "raw_api", {"path": "/api/topics/5", "method": "DELETE"})

    def test_raw_api_writes_allowed_in_all_toolset(self):
        client = StubClient()
        server = tronclass_mcp.create_mcp_server(client=client, toolset="all")
        result = _run_tool(server, "raw_api", {"path": "/api/notes", "method": "POST", "json_body": {"a": 1}})
        assert result["method"] == "POST"

    def test_raw_api_writes_in_student_toolset(self, monkeypatch):
        client = StubClient()
        server = tronclass_mcp.create_mcp_server(client=client)
        result = _run_tool(server, "raw_api", {"path": "/api/topics/5/replies", "method": "POST", "json_body": {"content": "hi"}})
        assert result["method"] == "POST" and result["json_body"] == {"content": "hi"}
        listed = _run_tool(server, "raw_api", {"path": "/api/exams/batch-delete", "method": "PUT", "json_body": [1, 2]})
        assert listed["json_body"] == [1, 2]
        monkeypatch.setenv("TRONCLASS_RAW_API_READ_ONLY", "true")
        with pytest.raises(Exception, match="read-only"):
            _run_tool(server, "raw_api", {"path": "/api/notes", "method": "POST", "json_body": {"a": 1}})

    def test_raw_api_paths_urls_and_params(self):
        client = StubClient()
        server = tronclass_mcp.create_mcp_server(client=client)
        result = _run_tool(server, "raw_api", {
            "path": "https://elearn2.fju.edu.tw/api/my-courses?page=2",
            "params": {"conditions": {"status": ["ongoing"]}, "showAll": True, "skip": None},
        })
        assert result["path"] == "/api/my-courses"
        assert result["params"] == {"page": "2", "conditions": '{"status":["ongoing"]}', "showAll": "true"}
        assert _run_tool(server, "raw_api", {"path": "api/todos"})["path"] == "/api/todos"
        for bad in (
            "https://evil.example.com/api/todos",
            "//evil.example.com/api/todos",
            "/api/x/%2e%2e/cas",
            "/api//evil",
            "/cas/v1/tickets",
            "/api/cas-login",
            "/api/user/check-expired-password",
            "/api/logout",
        ):
            with pytest.raises(Exception):
                _run_tool(server, "raw_api", {"path": bad})
        with pytest.raises(Exception, match="method"):
            _run_tool(server, "raw_api", {"path": "/api/todos", "method": "TRACE"})

    def test_raw_api_404_hint(self):
        class NotFound(StubClient):
            def request(self, method, path, params=None, json_body=None, form_body=None):
                return {"status": 404, "ok": False, "data": {"message": "未找到資源"}}

        result = _run_tool(tronclass_mcp.create_mcp_server(client=NotFound()), "raw_api", {"path": "/api/homework/1"})
        assert "/api/activities/" in result["hint"]

    def test_get_homework_falls_back_to_activity(self):
        class Routes(StubClient):
            def request(self, method, path, params=None, json_body=None, form_body=None):
                self.calls.append(path)
                if path.startswith("/api/homework/"):
                    return {"status": 404, "ok": False, "data": {"message": "未找到資源"}}
                return {"status": 200, "ok": True, "data": {"id": 3216811, "type": "homework"}}

        client = Routes()
        result = _run_tool(tronclass_mcp.create_mcp_server(client=client), "get_homework", {"homework_id": 3216811})
        assert result["data"]["id"] == 3216811 and result["source"] == "/api/activities/3216811"
        assert client.calls == ["/api/homework/3216811", "/api/activities/3216811"]

    def test_toolsets_control_registered_tools(self):
        names = {
            toolset: {tool.name for tool in tronclass_mcp.create_mcp_server(client=StubClient(), toolset=toolset)._tool_manager.list_tools()}
            for toolset in ("read", "student", "all")
        }
        assert names["read"] < names["student"] < names["all"]
        assert "submit_homework_uploads" not in names["read"]
        assert "submit_homework_uploads" in names["student"]
        for instructor_tool in ("create_exam", "batch_delete_exams", "delete_activity", "create_org_bulletin"):
            assert instructor_tool not in names["student"]
            assert instructor_tool in names["all"]

    def test_toolset_env_and_validation(self, monkeypatch):
        monkeypatch.setenv("TRONCLASS_TOOLSET", "read")
        server = tronclass_mcp.create_mcp_server(client=StubClient())
        assert "create_note" not in {tool.name for tool in server._tool_manager.list_tools()}
        with pytest.raises(tronclass_mcp.TronClassError):
            tronclass_mcp.create_mcp_server(client=StubClient(), toolset="admin")

    def test_peer_review_todos_do_not_include_raw_payload(self):
        client = tronclass_mcp.TronClassClient(tronclass_mcp.TronClassConfig(username="u", password="p"), session=FakeSession())
        with patch.object(client, "request", return_value={"ok": True, "status": 200, "data": {"todo_list": [{"id": 1, "not_scored_num": 2}]}}):
            result = client.list_peer_review_todos()
        assert "raw" not in result
        assert result["count"] == 1

    def test_download_host_allow_list(self, monkeypatch):
        base = "https://elearn2.fju.edu.tw"
        assert tronclass_mcp._download_host_allowed("https://mediaelearn2.fju.edu.tw/a/b.pdf?sig=1", base)
        assert tronclass_mcp._download_host_allowed("https://elearn2.fju.edu.tw/api/uploads/1/blob", base)
        assert not tronclass_mcp._download_host_allowed("https://evil.example/fju.edu.tw", base)
        assert not tronclass_mcp._download_host_allowed("http://mediaelearn2.fju.edu.tw/x", base)
        assert not tronclass_mcp._download_host_allowed("https://x.edu.tw/x", base)
        monkeypatch.setenv("TRONCLASS_DOWNLOAD_HOSTS", "files.example.com")
        assert tronclass_mcp._download_host_allowed("https://files.example.com/x", base)
        assert not tronclass_mcp._download_host_allowed("https://mediaelearn2.fju.edu.tw/x", base)

    def test_download_url_rejects_other_hosts(self):
        client = tronclass_mcp.TronClassClient(tronclass_mcp.TronClassConfig(username="u", password="p"), session=FakeSession())
        with pytest.raises(tronclass_mcp.TronClassError):
            client.download_url("https://169.254.169.254/latest/meta-data")


class TestOutputSize:
    def test_oversized_output_is_flagged_not_silently_cut(self, monkeypatch):
        monkeypatch.setenv("TRONCLASS_MAX_OUTPUT_CHARS", "5000")
        text = tronclass_mcp._json({"ok": True, "items": ["x" * 100] * 200})
        payload = json.loads(text)
        assert payload["output_truncated"] is True
        assert payload["total_chars"] > 5000
        assert len(text) < 5000

    def test_page_helper(self):
        page = tronclass_mcp._page(list(range(10)), 4, 3)
        assert page["items"] == [4, 5, 6]
        assert page["next_offset"] == 7
        assert tronclass_mcp._page(list(range(10)), 8, 5)["has_more"] is False

    def test_html_to_text(self):
        assert tronclass_mcp._html_to_text("<p>A&amp;B</p><ol><li>one</li><li>two</li></ol>") == "A&B\n\n- one\n- two"


class TestCoursesAndActivities:
    COURSES = {
        "courses": [
            {"id": 1, "name": "Now", "start_date": "2026-08-01", "end_date": "2027-02-01", "semester": {"id": 393}, "academic_year": {"name": "115"}, "instructors": [{"id": 9, "name": "T"}]},
            {"id": 2, "name": "Old", "start_date": "2026-02-01", "end_date": "2026-07-31", "semester": None, "academic_year": None},
        ]
    }

    def test_select_current_courses_by_dates(self):
        from datetime import date

        courses = self.COURSES["courses"]
        assert [c["id"] for c in tronclass_mcp._select_current_courses(courses, date(2026, 12, 13))] == [1]
        # Between terms: fall back to the most recently started term.
        assert [c["id"] for c in tronclass_mcp._select_current_courses(courses, date(2027, 3, 1))] == [1]

    def test_list_my_courses_defaults_to_current(self):
        client = RoutedClient({"/api/my-courses": self.COURSES})
        server = tronclass_mcp.create_mcp_server(client=client)
        with patch.object(tronclass_mcp, "_select_current_courses", side_effect=lambda courses: courses[:1]):
            result = _run_tool(server, "list_my_courses")
        assert result["count"] == 1 and result["total_enrolled"] == 2
        assert result["courses"][0] == {
            "id": 1, "name": "Now", "course_code": None, "semester_id": 393, "academic_year": "115",
            "instructors": ["T"], "department": None, "start_date": "2026-08-01", "end_date": "2027-02-01",
        }
        everything = _run_tool(server, "list_my_courses", {"all_semesters": True})
        assert everything["count"] == 2

    def test_list_course_activities_is_slim_and_merges_exams(self):
        activities = [
            {"id": 10, "type": "material", "title": "Slides", "data": {"description": "<p>long</p>"}, "uploads": [{"id": 1, "reference_id": 2, "name": "a.pdf"}], "rubric_instance": {"x": 1}},
            {"id": 11, "type": "homework", "title": "HW", "end_time": "2026-12-13T15:59:00Z"},
            {"id": 12, "type": "forum", "title": "Board", "topic_category_id": 99},
        ]
        client = RoutedClient(
            {
                "/api/courses/5/activities": {"activities": activities},
                "/api/courses/5/exams": {"exams": [{"id": 77, "type": "exam", "title": "Quiz", "exam_submissions": [77]}]},
                "/api/course/5/activity-reads-for-user": {"activity_reads": [
                    {"activity_id": 10, "activity_type": "learning_activity", "completeness": "full"},
                    {"activity_id": 77, "activity_type": "exam_activity", "completeness": "full"},
                ]},
            }
        )
        server = tronclass_mcp.create_mcp_server(client=client)
        result = _run_tool(server, "list_course_activities", {"course_id": 5, "include_read_status": True, "limit": 10})
        by_id = {item["id"]: item for item in result["items"]}
        assert result["total"] == 4
        assert "rubric_instance" not in by_id[10] and "description" not in by_id[10]
        assert by_id[10]["file_count"] == 1 and by_id[10]["completeness"] == "full"
        assert by_id[11]["end_time_local"] == "2026-12-13 23:59"
        assert by_id[11]["completeness"] == "none"
        assert by_id[12]["forum_category_id"] == 99
        assert by_id[77]["type"] == "exam" and by_id[77]["submitted"] is True and by_id[77]["completeness"] == "full"

        detailed = _run_tool(server, "list_course_activities", {"course_id": 5, "types": ["material"], "include_details": True})
        assert detailed["total"] == 1
        assert detailed["items"][0]["description"] == "long"
        assert detailed["items"][0]["files"][0]["download_file_args"] == {"reference_id": 2}

    def test_list_course_activities_reports_errors_after_retry(self):
        client = RoutedClient({})
        server = tronclass_mcp.create_mcp_server(client=client)
        with patch.object(tronclass_mcp.time, "sleep"):
            result = _run_tool(server, "list_course_activities", {"course_id": 8})
        assert result["ok"] is False and result["status"] == 404 and result["retried"] is True
        assert "hint" in result
        assert [call["path"] for call in client.calls] == ["/api/courses/8/activities"] * 2

    def test_list_due_merges_todos_forums_questionnaires_and_exams(self):
        soon, later, far = _future(2), _future(5), _future(60)
        client = RoutedClient(
            {
                "/api/my-courses": {"courses": [{"id": 1, "name": "AI", "start_date": "2000-01-01", "end_date": "2999-01-01"}]},
                "/api/todos": {"todo_list": [{"id": 11, "type": "homework", "title": "HW", "course_id": 1, "course_name": "AI", "end_time": soon, "not_scored_num": 3}]},
                "/api/courses/1/activities": {"activities": [
                    {"id": 11, "type": "homework", "title": "HW", "end_time": soon},
                    {"id": 12, "type": "forum", "title": "Discuss", "end_time": later},
                    {"id": 13, "type": "questionnaire", "title": "Survey", "end_time": later},
                    {"id": 14, "type": "forum", "title": "Feedback board", "end_time": None},
                    {"id": 15, "type": "homework", "title": "Far", "end_time": far},
                    {"id": 16, "type": "material", "title": "Slides", "end_time": soon},
                ]},
                "/api/courses/1/exams": {"exams": [{"id": 12, "title": "Quiz", "end_time": later, "exam_submissions": []}]},
                "/api/course/1/activity-reads-for-user": {"activity_reads": [{"activity_id": 13, "activity_type": "learning_activity", "completeness": "full"}]},
            }
        )
        server = tronclass_mcp.create_mcp_server(client=client)
        result = _run_tool(server, "list_due", {"days": 14})
        got = {(item["type"], item["id"]): item["status"] for item in result["items"]}
        # Exam 12 and forum 12 share a number but are different records.
        assert got == {("homework", 11): "todo", ("forum", 12): "open", ("exam", 12): "open"}
        assert result["items"][0]["peer_reviews_pending"] == 3
        with_done = _run_tool(server, "list_due", {"days": 14, "include_done": True, "include_undated": True})
        got = {(item["type"], item["id"]): item["status"] for item in with_done["items"]}
        assert got[("questionnaire", 13)] == "done" and ("forum", 14) in got
        excluded = _run_tool(server, "list_due", {"exclude_course_ids": [1]})
        assert excluded["count"] == 0


class TestForumsBulletinsUrls:
    def test_forum_categories_and_topics(self):
        client = RoutedClient(
            {
                "/api/courses/3/topic-categories": {"topic_categories": [
                    {"id": 1, "activity_id": 0, "title": "", "topics": []},
                    {"id": 2, "activity_id": 20, "title": "Week1", "activity": {"is_closed": False}, "topics": [{"id": 7, "reply_count": 4}, {"id": 8, "reply_count": 1}]},
                ]},
                "/api/forum/categories/2": {"activity_id": 20, "id": 2, "result": {"page": 1, "pages": 1, "total": 1, "topics": [
                    {"id": 7, "title": "Q1", "content": "<p>Answer&nbsp;this</p>", "created_by": {"id": 5, "name": "Prof"}, "enrollments": [{"roles": ["instructor"]}], "reply_count": 4, "unread_reply_count": 2}
                ]}},
            }
        )
        server = tronclass_mcp.create_mcp_server(client=client)
        categories = _run_tool(server, "list_forum_categories", {"course_id": 3})
        assert categories["items"][0]["title"] == "(course discussion board)"
        assert categories["items"][1] == {"category_id": 2, "activity_id": 20, "title": "Week1", "topic_count": 2, "reply_count": 5, "topic_ids": [7, 8], "is_closed": False, "end_time": None}
        topics = _run_tool(server, "list_forum_topics", {"category_id": 2})
        assert topics["items"][0]["content"] == "Answer this"
        assert topics["items"][0]["author_role"] == "instructor"
        assert client.calls[-1]["params"] == {"page": 1, "page_size": 20}

    def test_get_forum_topic_drops_roster_and_student_numbers(self):
        replies = [
            {"id": 100 + i, "content": f"<div>reply {i}</div>", "created_at": f"2026-12-11T0{i}:00:00Z", "created_by": {"id": 40 + i, "name": f"S{i}", "user_no": "412401135"}, "comments": [], "uploads": []}
            for i in range(5)
        ]
        topic = {
            "id": 9, "title": "T", "category_id": 2, "activity_id": 20, "content": "<p>Q</p>", "created_by": {"id": 5, "name": "Prof"},
            "enrollments": [{"roles": ["instructor"], "user_id": 5}] + [{"roles": ["student"], "user_id": 40 + i} for i in range(5)],
            "replies": replies,
        }
        server = tronclass_mcp.create_mcp_server(client=RoutedClient({"/api/topics/9": topic}))
        result = _run_tool(server, "get_forum_topic", {"topic_id": 9, "reply_limit": 2, "newest_first": True})
        text = json.dumps(result, ensure_ascii=False)
        assert "412401135" not in text and "enrollments" not in text
        assert result["topic"]["author_role"] == "instructor" and result["topic"]["forum_category_id"] == 2
        assert [reply["content"] for reply in result["replies"]["items"]] == ["reply 4", "reply 3"]
        assert result["replies"]["total"] == 5 and result["replies"]["next_offset"] == 2
        assert result["replies"]["items"][0]["author_role"] == "student"

    def test_course_bulletins_single_course(self):
        bulletins = {"bulletins": [
            {"id": 1, "title": "Old", "created_at": "2026-09-30T02:42:28Z", "content": "<p>Room change</p>", "created_by": {"name": "T"}, "uploads": []},
            {"id": 2, "title": "New", "created_at": "2026-12-05T04:06:17Z", "content": "<p>Quiz</p>", "created_by": {"name": "T"}, "uploads": [{"id": 37722298, "reference_id": 32759416, "name": "Sample.pdf"}]},
        ]}
        server = tronclass_mcp.create_mcp_server(client=RoutedClient({"/api/courses/4/bulletins": bulletins}))
        result = _run_tool(server, "list_course_bulletins", {"course_id": 4})
        assert [item["title"] for item in result["items"]] == ["New", "Old"]
        assert result["items"][0]["content"] == "Quiz"
        assert result["items"][0]["files"][0]["download_file_args"] == {"reference_id": 32759416}
        assert result["items"][0]["created_at_local"] == "2026-12-05 12:06"

    def test_parse_tronclass_url_variants(self):
        parse = tronclass_mcp._parse_tronclass_url
        assert parse("https://elearn2.fju.edu.tw/course/401373/learning-activity#/3240070")["activity_id"] == 3240070
        parsed = parse("https://elearn2.fju.edu.tw/course/401373/learning-activity/full-screen#/3225274")
        assert parsed["course_id"] == 401373 and parsed["activity_id"] == 3225274
        assert parse("https://elearn2.fju.edu.tw/course/401373/forum#/topics/2217628")["topic_id"] == 2217628
        assert parse("https://elearn2.fju.edu.tw/course/390480/content#/")["course_id"] == 390480
        assert "activity_id" not in parse("https://elearn2.fju.edu.tw/course/390480/content#/")
        assert parse("https://elearn2.fju.edu.tw/course/1/learning-activity?activity_id=55")["activity_id"] == 55
        assert parse("https://elearn2.fju.edu.tw/course/1/exam/176746")["exam_id"] == 176746

    def test_resolve_url_looks_up_ids(self):
        client = RoutedClient(
            {
                "/api/activities/3240070": {"id": 3240070, "type": "forum", "title": "Week13", "course_id": 401373, "topic_category_id": 989413},
                "/api/courses/401373": {"id": 401373, "name": "AI", "semester": {"id": 393}},
            }
        )
        server = tronclass_mcp.create_mcp_server(client=client)
        result = _run_tool(server, "resolve_url", {"url": "https://elearn2.fju.edu.tw/course/401373/learning-activity#/3240070"})
        assert result["resolved"]["activity"]["forum_category_id"] == 989413
        assert result["resolved"]["course"]["name"] == "AI"
        assert "list_course_activities" in result["next_tools"]


class TestDownloadModes:
    def test_base64_mode_returns_real_chunks(self):
        payload = bytes(range(256)) * 3
        client = FileStubClient(download={"ok": True, "name": "blob.bin", "content_type": "application/octet-stream", "content": payload})
        server = tronclass_mcp.create_mcp_server(client=client)
        first = _run_tool(server, "download_file", {"upload_id": 1, "mode": "base64", "byte_length": 500})
        second = _run_tool(server, "download_file", {"upload_id": 1, "mode": "base64", "byte_offset": first["next_offset"], "byte_length": 500})
        assert first["byte_length"] == 500 and second["next_offset"] is None
        import base64 as b64

        assert b64.b64decode(first["content_base64"]) + b64.b64decode(second["content_base64"]) == payload

    def test_xlsx_returns_rows_per_sheet(self):
        from openpyxl import Workbook

        workbook = Workbook()
        sheet = workbook.active
        sheet.title = "Scores"
        sheet.append(["name", "score"])
        sheet.append(["amy", 90])
        sheet.append(["bob", 85.5])
        other = workbook.create_sheet("Notes")
        other.append(["hello"])
        buffer = io.BytesIO()
        workbook.save(buffer)
        client = FileStubClient(download={"ok": True, "name": "作業二.xlsx", "content_type": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", "content": buffer.getvalue()})
        server = tronclass_mcp.create_mcp_server(client=client)
        result = _run_tool(server, "download_file", {"reference_id": 3, "max_rows": 2})
        assert result["sheet_names"] == ["Scores", "Notes"]
        scores = result["sheets"][0]
        assert scores["rows"] == [["name", "score"], ["amy", 90]]
        assert scores["total_rows"] == 3 and scores["truncated"] is True
        only = _run_tool(server, "download_file", {"reference_id": 3, "sheet": "Notes"})
        assert only["sheets"] == [{"name": "Notes", "total_rows": 1, "returned_rows": 1, "truncated": False, "rows": [["hello"]]}]

    def test_pdf_pages_mode_renders_images(self):
        from pypdf import PdfWriter

        writer = PdfWriter()
        for _ in range(3):
            writer.add_blank_page(width=200, height=100)
        buffer = io.BytesIO()
        writer.write(buffer)
        client = FileStubClient(download={"ok": True, "name": "slides.pdf", "content_type": "application/pdf", "content": buffer.getvalue()})
        server = tronclass_mcp.create_mcp_server(client=client)
        blocks = _run_tool(server, "download_file", {"upload_id": 1, "mode": "pages", "pages": "2-3"})
        info = json.loads(blocks[0].text)
        assert info["page_count"] == 3 and info["rendered_pages"] == [2, 3]
        images = [block for block in blocks if block.type == "image"]
        assert len(images) == 2 and images[0].mimeType == "image/jpeg"
        text = _run_tool(server, "download_file", {"upload_id": 1})
        assert "mode='pages'" in text["hint"]

    def test_pptx_pages_mode_returns_slide_pictures(self):
        pptx = _office_zip(
            {
                "ppt/slides/slide1.xml": "<p:sld><a:p><a:t>Diagram</a:t></a:p></p:sld>",
                "ppt/slides/_rels/slide1.xml.rels": '<Relationships><Relationship Target="../media/image1.png"/><Relationship Target="../media/image2.emf"/></Relationships>',
                "ppt/media/image1.png": "\x89PNG",
                "ppt/media/image2.emf": "emf",
            }
        )
        client = FileStubClient(download={"ok": True, "name": "deck.pptx", "content_type": "application/octet-stream", "content": pptx})
        server = tronclass_mcp.create_mcp_server(client=client)
        blocks = _run_tool(server, "download_file", {"upload_id": 1, "mode": "pages"})
        info = json.loads(blocks[0].text)
        assert info["image_count"] == 1 and "Diagram" in info["text"]
        assert any("image2.emf" in item for item in info["skipped"])
        assert blocks[-1].type == "image" and blocks[-1].mimeType == "image/png"

    def test_download_file_requires_exactly_one_source(self):
        server = tronclass_mcp.create_mcp_server(client=FileStubClient())
        with pytest.raises(Exception, match="exactly one"):
            _run_tool(server, "download_file", {"upload_id": 1, "url": "https://mediaelearn2.fju.edu.tw/x"})

    def test_client_download_url_fetches_signed_link_without_session(self):
        session = FakeSession()
        client = tronclass_mcp.TronClassClient(tronclass_mcp.TronClassConfig(username="u", password="p"), session=session)
        client._session_id = "SID"
        storage = FakeResponse(status_code=200, content_type="application/pdf")
        storage.content = b"%PDF"
        with patch.object(tronclass_mcp.requests, "get", return_value=storage) as get:
            result = client.download_url("https://mediaelearn2.fju.edu.tw/files/%E8%AC%9B%E7%BE%A9.pdf?sig=abc")
        assert session.calls == []
        assert "headers" not in get.call_args[1]
        assert result["name"] == "講義.pdf" and result["content"] == b"%PDF"



class _FakeClock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


class _FakeRequestContext:
    def __init__(self, headers, scheme="http"):
        from types import SimpleNamespace

        self.request = SimpleNamespace(headers=headers, url=SimpleNamespace(scheme=scheme))


class _FakeCtx:
    def __init__(self, headers):
        self.request_context = _FakeRequestContext(headers)


class TestDownloadCacheAndLinks:
    TOKEN = "mcp-secret-token"

    def _blob(self, name="blob.bin", content=bytes(range(256)) * 3, content_type="application/octet-stream"):
        return FileStubClient(download={"ok": True, "name": name, "content_type": content_type, "content": content})

    def _downloads(self, client):
        return [call for call in client.calls if call["method"] == "DOWNLOAD"]

    def _link_server(self, client):
        return tronclass_mcp.create_mcp_server(client=client, serve_links=True, streamable_http_path=f"/{self.TOKEN}/mcp")

    def test_base64_chunks_download_once(self):
        client = self._blob()
        server = tronclass_mcp.create_mcp_server(client=client)
        first = _run_tool(server, "download_file", {"upload_id": 1, "mode": "base64", "byte_length": 500})
        _run_tool(server, "download_file", {"upload_id": 1, "mode": "base64", "byte_offset": first["next_offset"]})
        _run_tool(server, "download_file", {"upload_id": 1, "mode": "text"})
        assert len(self._downloads(client)) == 1
        _run_tool(server, "download_file", {"reference_id": 1, "mode": "base64"})
        assert len(self._downloads(client)) == 2  # reference 1 is a different file from upload 1

    def test_cache_expires(self, monkeypatch):
        clock = _FakeClock()
        monkeypatch.setattr(tronclass_mcp, "_clock", clock)
        client = self._blob()
        server = tronclass_mcp.create_mcp_server(client=client)
        _run_tool(server, "download_file", {"upload_id": 1, "mode": "base64"})
        clock.now += tronclass_mcp._DEFAULT_DOWNLOAD_CACHE_SECONDS + 1
        _run_tool(server, "download_file", {"upload_id": 1, "mode": "base64"})
        assert len(self._downloads(client)) == 2

    def test_failed_download_is_not_cached(self):
        client = FileStubClient(download={"ok": False, "status": 503, "text": "busy"})
        server = tronclass_mcp.create_mcp_server(client=client)
        _run_tool(server, "download_file", {"upload_id": 1})
        _run_tool(server, "download_file", {"upload_id": 1})
        assert len(self._downloads(client)) == 2

    def test_cache_can_be_disabled(self, monkeypatch):
        monkeypatch.setenv("TRONCLASS_DOWNLOAD_CACHE_SECONDS", "0")
        client = self._blob()
        server = tronclass_mcp.create_mcp_server(client=client)
        _run_tool(server, "download_file", {"upload_id": 1, "mode": "base64"})
        _run_tool(server, "download_file", {"upload_id": 1, "mode": "base64"})
        assert len(self._downloads(client)) == 2

    def test_store_evicts_oldest_past_byte_cap(self):
        store = tronclass_mcp._ExpiringStore(ttl=60, max_bytes=10)
        assert store.put("a", "A", 6) and store.put("b", "B", 6)
        assert store.get("a") is None and store.get("b") == "B"
        assert not store.put("huge", "H", 11)

    def test_link_mode_needs_http_transport(self):
        server = tronclass_mcp.create_mcp_server(client=self._blob())
        with pytest.raises(Exception, match="HTTP transport"):
            _run_tool(server, "download_file", {"upload_id": 1, "mode": "link"})

    def test_link_mode_needs_a_public_url(self):
        server = self._link_server(self._blob())
        with pytest.raises(Exception, match="TRONCLASS_PUBLIC_URL"):
            _run_tool(server, "download_file", {"upload_id": 1, "mode": "link"})

    def test_public_base_url_from_forwarded_headers(self, monkeypatch):
        ctx = _FakeCtx({"host": "abc.trycloudflare.com", "x-forwarded-proto": "https"})
        assert tronclass_mcp._public_base_url(ctx) == "https://abc.trycloudflare.com"
        with pytest.raises(tronclass_mcp.TronClassError):
            tronclass_mcp._public_base_url(_FakeCtx({"host": "evil.com/path?x=", "x-forwarded-proto": "https"}))
        monkeypatch.setenv("TRONCLASS_PUBLIC_URL", "https://files.example.com/")
        assert tronclass_mcp._public_base_url(ctx) == "https://files.example.com"

    def test_link_serves_exact_bytes(self, monkeypatch):
        from starlette.testclient import TestClient

        monkeypatch.setenv("TRONCLASS_PUBLIC_URL", "https://tunnel.example.com")
        payload = bytes(range(256)) * 1000
        client = self._blob(name="作業二 final.xlsx", content=payload)
        server = self._link_server(client)
        result = _run_tool(server, "download_file", {"upload_id": 5, "mode": "link"})
        assert result["url"].startswith("https://tunnel.example.com/dl/")
        assert self.TOKEN not in result["url"]
        assert "content_base64" not in result and result["size"] == len(payload)
        path = result["url"][len("https://tunnel.example.com"):]
        with TestClient(server.streamable_http_app()) as http:
            response = http.get(path)
            assert response.status_code == 200
            assert response.content == payload
            assert response.headers["x-content-type-options"] == "nosniff"
            disposition = response.headers["content-disposition"]
            assert disposition.startswith("attachment;") and "UTF-8''" in disposition
            assert http.get(path).status_code == 200  # usable more than once (link previews)
            bad = path.split("/")
            bad[2] = "not-a-ticket"
            assert http.get("/".join(bad)).status_code == 404

    def test_link_expires(self, monkeypatch):
        from starlette.testclient import TestClient

        clock = _FakeClock()
        monkeypatch.setattr(tronclass_mcp, "_clock", clock)
        monkeypatch.setenv("TRONCLASS_PUBLIC_URL", "https://tunnel.example.com")
        server = self._link_server(self._blob())
        result = _run_tool(server, "download_file", {"upload_id": 5, "mode": "link"})
        path = result["url"][len("https://tunnel.example.com"):]
        clock.now += result["expires_in_seconds"] + 1
        with TestClient(server.streamable_http_app()) as http:
            assert http.get(path).status_code == 404

    def test_link_survives_cache_expiry(self, monkeypatch):
        from starlette.testclient import TestClient

        clock = _FakeClock()
        monkeypatch.setattr(tronclass_mcp, "_clock", clock)
        monkeypatch.setenv("TRONCLASS_PUBLIC_URL", "https://tunnel.example.com")
        monkeypatch.setenv("TRONCLASS_DOWNLOAD_CACHE_SECONDS", "10")
        server = self._link_server(self._blob(content=b"hello"))
        result = _run_tool(server, "download_file", {"upload_id": 5, "mode": "link"})
        clock.now += 60
        with TestClient(server.streamable_http_app()) as http:
            assert http.get(result["url"][len("https://tunnel.example.com"):]).content == b"hello"

    def test_repeat_links_reuse_one_ticket(self, monkeypatch):
        clock = _FakeClock()
        monkeypatch.setattr(tronclass_mcp, "_clock", clock)
        monkeypatch.setenv("TRONCLASS_PUBLIC_URL", "https://tunnel.example.com")
        server = self._link_server(self._blob())
        first = _run_tool(server, "download_file", {"upload_id": 5, "mode": "link"})
        clock.now += 100
        again = _run_tool(server, "download_file", {"upload_id": 5, "mode": "link"})
        other = _run_tool(server, "download_file", {"upload_id": 6, "mode": "link"})
        assert again["url"] == first["url"] and other["url"] != first["url"]

    def test_link_tool_schema_hides_context(self):
        tool = tronclass_mcp.create_mcp_server(client=self._blob())._tool_manager.get_tool("download_file")
        assert "ctx" not in tool.parameters["properties"]


class _UploadRecorder:
    def __init__(self, results=None):
        self.calls = []
        self.results = list(results or [])

    def __call__(self, content, name, *, parent_type=None, parent_id=0, source=""):
        self.calls.append({"content": content, "name": name, "parent_type": parent_type, "parent_id": parent_id, "source": source})
        if self.results:
            result = self.results.pop(0)
            if isinstance(result, Exception):
                raise result
            return result
        return {"ok": True, "upload": {"id": 9001, "name": name}}


class TestUploadLinkRoute:
    """The upload route without the MCP SDK: plain Starlette around _upload_route_handler."""

    def _app(self, tickets, recorder, max_bytes=1024):
        from starlette.applications import Starlette
        from starlette.routing import Route

        handler = tronclass_mcp._upload_route_handler(tickets, recorder, max_bytes)
        return Starlette(routes=[Route(tronclass_mcp._UPLOAD_ROUTE_PREFIX + "/{ticket}", handler, methods=["PUT", "POST"])])

    def _ticket(self, tickets, name="HW5.pdf"):
        ticket, _ = tickets.create({"name": name, "parent_type": None, "parent_id": 0, "source": ""})
        return ticket

    def test_put_uploads_raw_body_once(self):
        from starlette.testclient import TestClient

        tickets = tronclass_mcp._UploadTickets(ttl=60)
        recorder = _UploadRecorder()
        ticket = self._ticket(tickets)
        payload = bytes(range(256)) * 3
        with TestClient(self._app(tickets, recorder)) as http:
            response = http.put(f"/ul/{ticket}", content=payload)
            assert response.status_code == 200, response.text
            assert response.json()["upload_id"] == 9001
            assert response.headers["cache-control"] == "no-store"
            assert recorder.calls == [{"content": payload, "name": "HW5.pdf", "parent_type": None, "parent_id": 0, "source": ""}]
            assert http.put(f"/ul/{ticket}", content=b"again").status_code == 410
        assert len(recorder.calls) == 1
        status = tickets.status(ticket)
        assert status["state"] == "done" and status["result"]["upload"]["id"] == 9001

    def test_post_with_data_binary_works(self):
        from starlette.testclient import TestClient

        tickets = tronclass_mcp._UploadTickets(ttl=60)
        recorder = _UploadRecorder()
        ticket = self._ticket(tickets)
        with TestClient(self._app(tickets, recorder)) as http:
            response = http.post(f"/ul/{ticket}", content=b"%PDF-1.7", headers={"Content-Type": "application/octet-stream"})
        assert response.status_code == 200 and recorder.calls[0]["content"] == b"%PDF-1.7"

    def test_unknown_and_expired_tickets_are_404(self, monkeypatch):
        from starlette.testclient import TestClient

        clock = _FakeClock()
        monkeypatch.setattr(tronclass_mcp, "_clock", clock)
        tickets = tronclass_mcp._UploadTickets(ttl=60)
        recorder = _UploadRecorder()
        ticket = self._ticket(tickets)
        with TestClient(self._app(tickets, recorder)) as http:
            assert http.put("/ul/not-a-ticket", content=b"x").status_code == 404
            clock.now += 61
            assert http.put(f"/ul/{ticket}", content=b"x").status_code == 404
            assert http.get(f"/ul/{ticket}").status_code == 405
        assert recorder.calls == []

    def test_refusals_keep_the_link_usable(self):
        from starlette.testclient import TestClient

        tickets = tronclass_mcp._UploadTickets(ttl=60)
        recorder = _UploadRecorder()
        ticket = self._ticket(tickets)
        with TestClient(self._app(tickets, recorder, max_bytes=10)) as http:
            assert http.put(f"/ul/{ticket}", content=b"x" * 11).status_code == 413
            assert http.put(f"/ul/{ticket}", content=b"").status_code == 400
            multipart = http.post(f"/ul/{ticket}", files={"file": ("a.pdf", b"abc")})
            assert multipart.status_code == 415
            assert http.put(f"/ul/{ticket}", content=b"ok").status_code == 200
        assert [call["content"] for call in recorder.calls] == [b"ok"]

    def test_streamed_body_over_limit_without_length_is_refused(self):
        from starlette.testclient import TestClient

        tickets = tronclass_mcp._UploadTickets(ttl=60)
        recorder = _UploadRecorder()
        ticket = self._ticket(tickets)

        def chunks():
            for _ in range(5):
                yield b"x" * 4

        with TestClient(self._app(tickets, recorder, max_bytes=10)) as http:
            assert http.put(f"/ul/{ticket}", content=chunks()).status_code == 413
        assert recorder.calls == [] and tickets.status(ticket)["state"] == "pending"

    def test_tronclass_failure_lets_the_client_retry(self):
        from starlette.testclient import TestClient

        tickets = tronclass_mcp._UploadTickets(ttl=60)
        recorder = _UploadRecorder(results=[
            {"ok": False, "stage": "upload_binary", "status": 503},
            tronclass_mcp.TronClassError("network down"),
        ])
        ticket = self._ticket(tickets)
        with TestClient(self._app(tickets, recorder)) as http:
            assert http.put(f"/ul/{ticket}", content=b"pdf").status_code == 502
            assert tickets.status(ticket)["state"] == "pending"
            assert http.put(f"/ul/{ticket}", content=b"pdf").status_code == 502
            assert "network down" in tickets.status(ticket)["last_error"]
            assert http.put(f"/ul/{ticket}", content=b"pdf").status_code == 200
        assert len(recorder.calls) == 3

    def test_pending_tickets_are_capped(self):
        tickets = tronclass_mcp._UploadTickets(ttl=60, max_pending=2)
        self._ticket(tickets)
        self._ticket(tickets)
        with pytest.raises(tronclass_mcp.TronClassError, match="still unused"):
            self._ticket(tickets)

    def test_disabled_when_ttl_is_zero(self):
        with pytest.raises(tronclass_mcp.TronClassError, match="disabled"):
            tronclass_mcp._UploadTickets(ttl=0).create({"name": "a"})

    def test_tickets_are_long_and_random(self):
        tickets = tronclass_mcp._UploadTickets(ttl=60, max_pending=50)
        made = {self._ticket(tickets) for _ in range(20)}
        assert len(made) == 20 and all(len(ticket) >= 40 for ticket in made)

    def test_max_mb_env(self, monkeypatch):
        monkeypatch.setenv("TRONCLASS_UPLOAD_MAX_MB", "5")
        assert tronclass_mcp._upload_max_bytes() == 5 * 1024 * 1024
        monkeypatch.delenv("TRONCLASS_UPLOAD_MAX_MB")
        assert tronclass_mcp._upload_max_bytes() == tronclass_mcp._DEFAULT_UPLOAD_MAX_MB * 1024 * 1024


class TestUploadLinkTools:
    TOKEN = "mcp-secret-token"

    def _server(self, client, serve_links=True):
        return tronclass_mcp.create_mcp_server(client=client, serve_links=serve_links, streamable_http_path=f"/{self.TOKEN}/mcp")

    def test_needs_http_transport(self):
        server = tronclass_mcp.create_mcp_server(client=StubClient())
        with pytest.raises(Exception, match="HTTP transport"):
            _run_tool(server, "create_upload_link", {"name": "HW.pdf"})

    def test_link_upload_then_status(self, monkeypatch):
        from starlette.testclient import TestClient

        monkeypatch.setenv("TRONCLASS_PUBLIC_URL", "https://tunnel.example.com")
        client = StubClient()
        server = self._server(client)
        link = _run_tool(server, "create_upload_link", {"name": "OS_HW5.pdf", "parent_type": "homework", "parent_id": 7})
        assert link["upload_url"].startswith("https://tunnel.example.com/ul/")
        assert self.TOKEN not in link["upload_url"]
        pending = _run_tool(server, "get_upload_link_status", {"upload_url": link["upload_url"]})
        assert pending["state"] == "pending" and pending["upload_id"] is None
        payload = b"%PDF" + bytes(range(256)) * 100
        with TestClient(server.streamable_http_app()) as http:
            response = http.put(link["upload_url"][len("https://tunnel.example.com"):], content=payload)
        assert response.status_code == 200 and response.json()["upload_id"] == 124
        assert client.calls[-1] == {
            "method": "UPLOAD_BYTES",
            "content": payload,
            "name": "OS_HW5.pdf",
            "parent_type": "homework",
            "parent_id": 7,
            "source": "",
        }
        done = _run_tool(server, "get_upload_link_status", {"upload_url": link["upload_url"]})
        assert done["state"] == "done" and done["upload_id"] == 124

    def test_tools_are_student_tier_and_hide_context(self):
        names = {tool.name for tool in tronclass_mcp.create_mcp_server(client=StubClient(), toolset="read")._tool_manager.list_tools()}
        assert "create_upload_link" not in names and "get_upload_link_status" not in names
        tool = tronclass_mcp.create_mcp_server(client=StubClient())._tool_manager.get_tool("create_upload_link")
        assert "ctx" not in tool.parameters["properties"]


class TestServerInfo:
    def test_server_info_reports_version_and_toolset(self):
        server = tronclass_mcp.create_mcp_server(client=StubClient(), toolset="read")
        info = _run_tool(server, "server_info")
        assert info["version"] == tronclass_mcp.__version__
        assert info["toolset"] == "read"
        assert info["raw_api_writes"] == "blocked (GET only)"
        assert "endpoint_groups" not in info

    def test_catalog_has_no_scraper_artifacts(self):
        groups = set(tronclass_mcp.TRONCLASS_API_GROUPS)
        assert not groups & {"angular.element", "ng.", "ngSanitize"}
        assert tronclass_mcp.TRONCLASS_API_COUNT == sum(len(v) for v in tronclass_mcp.TRONCLASS_API_GROUPS.values())


class TestReviewFixes:
    def _client(self):
        return tronclass_mcp.TronClassClient(tronclass_mcp.TronClassConfig(username="u", password="p"), session=FakeSession())

    def test_download_url_revalidates_each_redirect_hop(self):
        hop = FakeResponse(status_code=302, headers={"Location": "http://169.254.169.254/latest"}, content_type="text/html")
        with patch.object(tronclass_mcp.requests, "get", return_value=hop) as get:
            with pytest.raises(tronclass_mcp.TronClassError, match="redirect"):
                self._client().download_url("https://mediaelearn2.fju.edu.tw/open?next=x")
        assert get.call_args[1]["allow_redirects"] is False

    def test_download_url_follows_allowed_redirects(self):
        hop = FakeResponse(status_code=302, headers={"Location": "https://files.fju.edu.tw/b.pdf"}, content_type="text/html")
        final = FakeResponse(status_code=200, content_type="application/pdf")
        final.content = b"%PDF"
        with patch.object(tronclass_mcp.requests, "get", side_effect=[hop, final]) as get:
            result = self._client().download_url("https://mediaelearn2.fju.edu.tw/a")
        assert result["content"] == b"%PDF" and result["name"] == "b.pdf"
        assert get.call_args_list[1][0][0] == "https://files.fju.edu.tw/b.pdf"

    def test_download_url_rejects_dot_dot_on_tronclass_host(self):
        with pytest.raises(tronclass_mcp.TronClassError):
            self._client().download_url("https://elearn2.fju.edu.tw/api/../cas/v1/tickets")

    def test_list_due_lists_recent_undated_forums_and_overdue_todos(self):
        from datetime import datetime, timedelta, timezone

        recent = (datetime.now(timezone.utc) - timedelta(days=2)).strftime("%Y-%m-%dT%H:%M:%SZ")
        old = (datetime.now(timezone.utc) - timedelta(days=90)).strftime("%Y-%m-%dT%H:%M:%SZ")
        past = (datetime.now(timezone.utc) - timedelta(days=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
        client = RoutedClient(
            {
                "/api/my-courses": {"courses": [{"id": 1, "name": "AI", "start_date": "2000-01-01", "end_date": "2999-01-01"}]},
                "/api/todos": {"todo_list": [{"id": 20, "type": "homework", "title": "Late HW", "course_id": 1, "end_time": past}]},
                "/api/courses/1/activities": {"activities": [
                    {"id": 20, "type": "homework", "title": "Late HW", "end_time": past},
                    {"id": 21, "type": "forum", "title": "Week13", "end_time": None, "is_started": True, "data": {"publish_time": recent}},
                    {"id": 22, "type": "forum", "title": "Week12", "end_time": None, "is_started": True, "data": {"publish_time": recent}},
                    {"id": 23, "type": "forum", "title": "Feedback board", "end_time": None, "is_started": True, "data": {"publish_time": old}},
                    {"id": 24, "type": "homework", "title": "Missed, not on todo", "end_time": past},
                ]},
                "/api/courses/1/exams": {"exams": []},
                "/api/course/1/activity-reads-for-user": {"activity_reads": [
                    {"activity_id": 21, "activity_type": "learning_activity", "completeness": "full"},
                    {"activity_id": 22, "activity_type": "learning_activity", "completeness": "part"},
                ]},
            }
        )
        result = _run_tool(tronclass_mcp.create_mcp_server(client=client), "list_due")
        assert [(item["id"], item["status"]) for item in result["items"]] == [(20, "overdue")]
        assert [(item["id"], item["status"]) for item in result["undated_open"]] == [(22, "partial")]

    def test_list_due_prefers_todo_deadline_for_peer_review(self):
        client = RoutedClient(
            {
                "/api/my-courses": {"courses": [{"id": 1, "name": "AI", "start_date": "2000-01-01", "end_date": "2999-01-01"}]},
                "/api/todos": {"todo_list": [{"id": 30, "type": "homework", "title": "Video", "course_id": 1, "end_time": _future(10), "not_scored_num": 18}]},
                "/api/courses/1/activities": {"activities": [{"id": 30, "type": "homework", "title": "Video", "end_time": "2020-01-01T00:00:00Z"}]},
                "/api/courses/1/exams": {"exams": []},
                "/api/course/1/activity-reads-for-user": {"activity_reads": []},
            }
        )
        result = _run_tool(tronclass_mcp.create_mcp_server(client=client), "list_due")
        assert result["items"][0]["status"] == "todo" and result["items"][0]["peer_reviews_pending"] == 18
