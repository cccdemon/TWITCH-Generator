"""llama.cpp provider of src/llm.py against a recorded-shape fake server (no GPU, no network)."""
import json

import httpx
import pytest

from src import llm, pricing
from src.llm import ImagePart, TextPart

CFG = {"llm": {"provider": "llamacpp", "llamacpp": {"base_url": "http://llama:8080", "models": {"refine": "big"}}}}
SCHEMA = {"type": "object", "properties": {"n": {"type": "integer"}}, "required": ["n"]}


def answer(content, finish="stop", prompt=100, gen=20):
    return {"choices": [{"finish_reason": finish, "message": {"role": "assistant", "content": content}}],
            "usage": {"prompt_tokens": prompt, "completion_tokens": gen},
            "timings": {"prompt_ms": 50.0, "predicted_ms": 400.0}}


@pytest.fixture
def server(monkeypatch):
    """Replaces httpx.Client; `replies` are popped per request, `sent` records the bodies."""
    state = {"replies": [], "sent": []}

    def handler(request: httpx.Request) -> httpx.Response:
        state["sent"].append((str(request.url), json.loads(request.content) if request.content else None))
        reply = state["replies"].pop(0)
        if isinstance(reply, tuple):
            return httpx.Response(reply[0], text=reply[1])
        return httpx.Response(200, json=reply)

    real = httpx.Client
    monkeypatch.setattr(httpx, "Client", lambda **kw: real(transport=httpx.MockTransport(handler)))
    for name in ("post", "get"):
        monkeypatch.setattr(httpx, name, lambda url, _n=name, **kw: getattr(real(transport=httpx.MockTransport(handler)), _n)(
            url, **{k: v for k, v in kw.items() if k != "timeout"}))
    return state


def call(role="analyze", content=None, meter=None, max_tokens=500, log=lambda s: None):
    return llm.structured(role=role, system="Sys.", content=content or [TextPart("Text")], schema=SCHEMA,
                          tool_name="report", cfg=CFG, meter=meter, max_tokens=max_tokens, log=log)


def test_request_shape_and_result(server):
    server["replies"] = [answer('{"n": 7}')]
    assert call() == {"n": 7}
    url, body = server["sent"][0]
    assert url == "http://llama:8080/v1/chat/completions"
    assert body["model"] == "qwen3-14b" and body["seed"] == 42 and body["temperature"] == 0.1
    assert body["chat_template_kwargs"] == {"enable_thinking": False}
    assert body["response_format"] == {"type": "json_schema",
                                       "json_schema": {"name": "report", "strict": True, "schema": SCHEMA}}
    assert body["messages"][0]["role"] == "system" and body["messages"][1]["content"] == "Text"


def test_role_selects_the_model(server):
    server["replies"] = [answer('{"n": 1}'), answer('{"n": 1}')]
    call(role="refine")
    call(role="vision")
    assert [b["model"] for _, b in server["sent"]] == ["big", "qwen3-vl-4b"]


def test_images_go_as_data_urls(server, tmp_path):
    img = tmp_path / "f.jpg"
    img.write_bytes(b"\xff\xd8jpeg")
    server["replies"] = [answer('{"n": 1}')]
    call(role="vision", content=[TextPart("Was siehst du?"), ImagePart(img)])
    parts = server["sent"][0][1]["messages"][1]["content"]
    assert parts[0] == {"type": "text", "text": "Was siehst du?"}
    assert parts[1]["image_url"]["url"].startswith("data:image/jpeg;base64,")


def test_cut_off_answer_is_retried_with_another_seed(server):
    server["replies"] = [answer('{"n": ', finish="length"), answer('{"n": 3}')]
    assert call() == {"n": 3}
    assert [b["seed"] for _, b in server["sent"]] == [42, 43]


def test_three_bad_answers_raise(server):
    server["replies"] = [answer("kein json")] * 3
    with pytest.raises(llm.LLMError):
        call()
    assert len(server["sent"]) == 3


def test_400_is_not_retried(server):
    server["replies"] = [(400, '{"error":{"message":"model not found"}}')]
    with pytest.raises(llm.LLMError, match="400"):
        call()
    assert len(server["sent"]) == 1


def test_usage_is_metered_at_no_cost(server):
    meter = pricing.CostMeter()
    server["replies"] = [answer('{"n": 1}', prompt=1200, gen=300)]
    call(meter=meter)
    assert (meter.input_tokens, meter.output_tokens, meter.usd) == (1200, 300, 0.0)


def test_helpers_know_the_provider():
    assert llm.is_local(CFG) and not llm.is_local({})
    assert llm.model_for("vision", CFG, "claude-x") == "qwen3-vl-4b"
    assert llm.vision_concurrency(CFG, 8) == 1
    # ctx 8192 * 0.85 - 1500 text tokens, 450 tokens per image
    assert llm.images_per_call(CFG, 64) == 12
    assert "llm=llamacpp" in llm.describe(CFG)


def test_unload_and_loaded_models(server):
    server["replies"] = [{"success": True},
                         {"data": [{"id": "qwen3-14b", "status": {"value": "loaded"}},
                                   {"id": "qwen3-vl-4b", "status": {"value": "unloaded"}}]}]
    assert llm.unload(CFG, "analyze") is True
    assert server["sent"][0] == ("http://llama:8080/models/unload", {"model": "qwen3-14b"})
    assert llm.loaded_models(CFG) == [{"name": "qwen3-14b", "context": 16384}]
