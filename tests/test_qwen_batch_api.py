"""Offline transport contract for DashScope Batch."""
import json

import httpx
import pytest

from fmr_core.traffic import TrafficLimit
from fmr_tg_scanner.traffic import cycle
from fmr_tg_scanner.qwen_only import batch_api
from fmr_tg_scanner.qwen_only.batch_api import BatchAPI, TransientLLMError


@pytest.fixture
def wire(monkeypatch):
    replies, seen = [], []

    def send(req):
        assert req.url.host == "dashscope.aliyuncs.com"
        assert req.url.scheme == "https"
        assert req.url.path.startswith("/compatible-mode/v1/")
        assert req.headers["authorization"] == "Bearer sk-test"
        seen.append(req)
        response = replies.pop(0)
        if isinstance(response, Exception):
            raise response
        return response if isinstance(response, httpx.Response) else httpx.Response(200, json=response)

    monkeypatch.setattr(httpx.Client, "_init_transport", lambda *a, **kw: httpx.MockTransport(send))
    return replies, seen


def test_lifecycle(wire, tmp_path, monkeypatch):
    replies, seen = wire
    replies.extend([{"id": "file-batch-123"}, {"id": "batch_123"},
                    {"id": "batch_123", "status": "completed", "output_file_id": "out"},
                    httpx.Response(200, content=b"{}\n"), {"deleted": True}, httpx.Response(404)])
    monkeypatch.setenv("FMR_TRAFFIC_DIR", str(tmp_path))
    monkeypatch.delenv("FMR_TRAFFIC_PIN", raising=False)
    with cycle(tmp_path, "clean", None) as meter, BatchAPI("sk-test") as api:
        file_id = api.upload(b'{"custom_id":"id"}\n')
        job_id = api.create(file_id, "tag")
        out = api.status(job_id)["output_file_id"]
        assert api.content(out) == b"{}\n"
        api.delete(out)
        api.delete(file_id)
        stats = meter.counters["clean_llm"]
        assert stats["requests"] == 6
        assert stats["download_bytes"] > 0 and stats["upload_bytes"] > 0
    assert b'filename="requests.jsonl"' in seen[0].content
    assert b'name="purpose"\r\n\r\nbatch' in seen[0].content
    assert json.loads(seen[1].content) == {
        "input_file_id": file_id, "endpoint": "/v1/chat/completions",
        "completion_window": "24h", "metadata": {"fmr": "tag"},
    }
    assert [r.method for r in seen] == ["POST", "POST", "GET", "GET", "DELETE", "DELETE"]


def test_uncertain_submit_looks_up_without_resubmitting(wire):
    replies, seen = wire
    replies.extend([httpx.ReadTimeout("sk-test"), {"data": [], "has_more": True, "last_id": "prior"},
                    {"data": [{"id": "job", "input_file_id": "in"}]},
                    {"id": "job", "status": "running", "metadata": {"fmr": "tag"}},
                    {"data": []}])
    with BatchAPI("sk-test") as api:
        with pytest.raises(TransientLLMError, match="^batch_transport_error$"):
            api.create("in", "tag")
        assert api.find("in", "tag") == "job"
        assert api.find("in", "tag") is None
    assert seen[2].url.params["after"] == "prior"
    assert seen[2].url.params["input_file_ids"] == "in"
    assert sum(r.method == "POST" for r in seen) == 1


@pytest.mark.parametrize("code", [302, 401, 429, 500])
def test_safe_errors_and_no_redirect(wire, code):
    replies, seen = wire
    replies.append(httpx.Response(code, content=b"sk-test", headers={"Location": "https://other.invalid"}))
    with BatchAPI("sk-test") as api:
        with pytest.raises(TransientLLMError, match=f"^batch_http_{code}$"):
            api.status("job")
    assert len(seen) == 1


def test_bounded_and_meter_failure_propagates(wire, monkeypatch):
    replies, seen = wire
    monkeypatch.setattr(batch_api, "_FILE_LIMIT", 2)
    replies.extend([httpx.Response(200, content=b"large"), TrafficLimit("stopped")])
    with BatchAPI("sk-test") as api:
        with pytest.raises(TransientLLMError, match="identifier"):
            api.content("../batches")
        with pytest.raises(TransientLLMError, match="response_limit"):
            api.content("out")
        with pytest.raises(TrafficLimit):
            api.status("job")
    assert len(seen) == 2
