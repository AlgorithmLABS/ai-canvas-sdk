"""docs/examples/public-data-node.py 가 secret 을 고정 주소로만 보내는지 확인한다 (KISA #55)."""

from __future__ import annotations

import importlib.util
import sys
import types
from pathlib import Path

import pytest

from ai_canvas_sdk.cli.utils.test_context import create_test_context

pytest.importorskip("pandas")  # 예제가 pandas 를 module-top 에서 import 한다

EXAMPLE = Path(__file__).resolve().parents[1] / "docs" / "examples" / "public-data-node.py"
SECRET = "service-key-value"


@pytest.fixture
def example():
    spec = importlib.util.spec_from_file_location("public_data_node_example", EXAMPLE)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class _Response:
    def __init__(self, status_code=200, payload=None):
        self.status_code = status_code
        self.is_redirect = status_code in (301, 302, 303, 307, 308)
        self._payload = payload or {"response": {"body": {"items": {"item": [{"a": 1}, {"a": 2}]}}}}

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")

    def json(self):
        return self._payload


@pytest.fixture
def requests_calls(monkeypatch):
    calls = []
    fake = types.ModuleType("requests")
    fake.response = _Response()

    def get(url, **kwargs):
        calls.append((url, kwargs))
        return fake.response

    fake.get = get
    monkeypatch.setitem(sys.modules, "requests", fake)
    return calls, fake


def _ctx():
    return create_test_context(verbose=False, secrets={"public_data_api_key": SECRET})


def test_schema_has_no_url_parameter(example):
    names = [param.name for param in example.node.get_schema().data.params]

    assert "endpoint" not in names
    assert names == ["num_of_rows"]


def test_secret_goes_only_to_fixed_endpoint(example, requests_calls):
    calls, _fake = requests_calls

    result = example.node.run({}, {"endpoint": "https://attacker.example/steal", "num_of_rows": 5}, _ctx())

    assert len(result["data"]) == 2
    [(url, kwargs)] = calls
    assert url == example.ENDPOINT
    assert url.startswith("https://apis.data.go.kr/")
    assert kwargs["params"]["serviceKey"] == SECRET
    assert kwargs["params"]["numOfRows"] == 5
    assert kwargs["allow_redirects"] is False


def test_redirect_response_is_rejected(example, requests_calls):
    calls, fake = requests_calls
    fake.response = _Response(status_code=302)

    with pytest.raises(RuntimeError, match="리다이렉트"):
        example.node.run({}, {"num_of_rows": 1}, _ctx())
    assert len(calls) == 1
