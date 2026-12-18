"""DashScope Batch transport. The caller owns the durable job and file lifecycle."""
from contextlib import ExitStack
import json
import re
import time

import httpx

from ..attributed_extractor import TransientLLMError
from ..traffic import watch

_BASE = "https://dashscope.aliyuncs.com/compatible-mode/v1/"
_JSON_LIMIT = 2 * 1024 * 1024
_FILE_LIMIT = 32 * 1024 * 1024


def _identifier(value):
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,256}", value):
        raise TransientLLMError("batch_invalid_identifier")
    return value


class BatchAPI:
    def __init__(self, key):
        if not isinstance(key, str) or not re.fullmatch(r"sk-[!-~]+", key):
            raise TransientLLMError("batch_invalid_key")
        self._key = key

    def __enter__(self):
        with ExitStack() as stack:
            self._client = stack.enter_context(httpx.Client(
                base_url=_BASE, headers={"Authorization": "Bearer " + self._key,
                                         "Accept-Encoding": "identity"},
                trust_env=False, follow_redirects=False, timeout=httpx.Timeout(45, connect=10),
            ))
            stack.enter_context(watch(self._client, "clean_llm"))
            self._stack = stack.pop_all()
        return self

    def __exit__(self, *args):
        self._stack.close()

    def _request(self, method, path, *, binary=False, **kwargs):
        limit = _FILE_LIMIT if binary else _JSON_LIMIT
        deadline = time.monotonic() + 90
        try:
            with self._client.stream(method, path, **kwargs) as response:
                if method == "DELETE" and response.status_code in (204, 404):
                    return {"deleted": True}
                if not response.is_success:
                    raise TransientLLMError(f"batch_http_{response.status_code}")
                data = bytearray()
                for part in response.iter_bytes():
                    if time.monotonic() > deadline or len(data) + len(part) > limit:
                        raise TransientLLMError("batch_response_limit")
                    data.extend(part)
                if binary:
                    return bytes(data)
                obj = json.loads(data)
                if not isinstance(obj, dict):
                    raise TransientLLMError("batch_invalid_object")
                return obj
        except httpx.HTTPError:
            raise TransientLLMError("batch_transport_error") from None
        except (ValueError, RecursionError):
            raise TransientLLMError("batch_invalid_response") from None

    def upload(self, data: bytes) -> str:
        if not data or len(data) > _FILE_LIMIT:
            raise TransientLLMError("batch_invalid_upload_size")
        result = self._request("POST", "files", data={"purpose": "batch"},
                               files={"file": ("requests.jsonl", data, "application/jsonl")})
        return _identifier(result.get("id"))

    def create(self, file_id, tag) -> str:
        result = self._request("POST", "batches", json={
            "input_file_id": _identifier(file_id), "endpoint": "/v1/chat/completions",
            "completion_window": "24h", "metadata": {"fmr": tag},
        })
        return _identifier(result.get("id"))

    def find(self, file_id, tag):
        # A failed POST may have created a billable job. Never reissue it here.
        params = {"input_file_ids": _identifier(file_id), "limit": 100}
        found = set()
        for _ in range(3):
            page = self._request("GET", "batches", params=params)
            rows = page.get("data")
            if not isinstance(rows, list):
                raise TransientLLMError("batch_invalid_list")
            for row in rows:
                if not isinstance(row, dict) or row.get("input_file_id") != file_id:
                    continue
                job_id = _identifier(row.get("id"))
                if not isinstance(row.get("metadata"), dict) or "fmr" not in row["metadata"]:
                    row = self.status(job_id)
                metadata = row.get("metadata")
                if isinstance(metadata, dict) and metadata.get("fmr") == tag:
                    found.add(job_id)
            if not page.get("has_more"):
                if len(found) > 1:
                    raise TransientLLMError("batch_ambiguous_jobs")
                return next(iter(found), None)
            params["after"] = _identifier(page.get("last_id"))
        raise TransientLLMError("batch_lookup_limit")

    def status(self, job_id) -> dict:
        obj = self._request("GET", "batches/" + _identifier(job_id))
        if obj.get("id") != job_id or not isinstance(obj.get("status"), str):
            raise TransientLLMError("batch_invalid_status")
        return obj

    def content(self, file_id) -> bytes:
        return self._request("GET", "files/" + _identifier(file_id) + "/content", binary=True)

    def delete(self, file_id):
        result = self._request("DELETE", "files/" + _identifier(file_id))
        if result.get("deleted") is not True:
            raise TransientLLMError("batch_delete_failed")
