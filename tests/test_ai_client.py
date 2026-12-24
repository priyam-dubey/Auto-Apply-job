import json

import pytest

from utils import ai_client
from utils.ai_client import (AIAuthError, AINotConfigured, AIQuotaError, AIRequestError)

OK_BODY = json.dumps({"candidates": [{"content": {"parts": [{"text": "Python, React"}]}}]})
SECRET = "AIzaSy-TEST-SECRET-KEY-123"


@pytest.fixture
def gemini(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", SECRET)
    monkeypatch.setattr(ai_client, "_sleep", lambda s: None)
    calls = []

    def install(responses):
        it = iter(responses)

        def fake_post(url, headers, body, timeout):
            calls.append((url, dict(headers), body))
            item = next(it)
            if isinstance(item, Exception):
                raise item
            return item
        monkeypatch.setattr(ai_client, "_http_post", fake_post)
        return calls
    return install


def test_provider_selection(monkeypatch):
    assert ai_client.get_provider() == "none" and not ai_client.is_enabled()
    monkeypatch.setenv("GEMINI_API_KEY", "k")
    assert ai_client.get_provider() == "gemini" and ai_client.is_enabled()
    assert ai_client.model_name() == ai_client.DEFAULT_GEMINI_MODEL
    monkeypatch.setenv("AI_PROVIDER", "none")
    assert not ai_client.is_enabled()


def test_success_and_request_shape(gemini):
    calls = gemini([(200, OK_BODY)])
    out = ai_client.generate_text("hello", system="be brief")
    assert out == "Python, React"
    url, headers, body = calls[0]
    assert url.endswith(f"/models/{ai_client.DEFAULT_GEMINI_MODEL}:generateContent")
    assert SECRET not in url                      # key must not be in the URL
    assert headers["x-goog-api-key"] == SECRET    # ...but in the header
    assert body["contents"][0]["parts"][0]["text"] == "hello"
    assert body["systemInstruction"]["parts"][0]["text"] == "be brief"


def test_no_key_raises_not_configured():
    with pytest.raises(AINotConfigured):
        ai_client.generate_text("x")


def test_invalid_key_trips_breaker_and_is_not_retried(gemini):
    calls = gemini([(400, json.dumps({"error": {"message": "API key not valid. Please pass a valid API key."}}))])
    with pytest.raises(AIAuthError) as exc:
        ai_client.generate_text("x")
    assert SECRET not in str(exc.value)
    assert len(calls) == 1
    # breaker: second call fails fast without touching the network
    with pytest.raises(AIRequestError):
        ai_client.generate_text("x")
    assert len(calls) == 1


def test_rate_limit_retries_then_succeeds(gemini):
    body429 = json.dumps({"error": {"code": 429, "status": "RESOURCE_EXHAUSTED",
                                    "message": "quota", "details": [{"retryDelay": "2s"}]}})
    body429 = body429.replace('{"retryDelay": "2s"}', '{"retryDelay": "2s"}')
    calls = gemini([(429, body429), (200, OK_BODY)])
    assert ai_client.generate_text("x") == "Python, React"
    assert len(calls) == 2


def test_daily_quota_is_not_retried_and_trips_breaker(gemini):
    body = json.dumps({"error": {"message": "Quota exceeded for metric GenerateRequestsPerDayPerProjectPerModel"}})
    calls = gemini([(429, body)])
    with pytest.raises(AIQuotaError) as exc:
        ai_client.generate_text("x")
    assert exc.value.daily
    assert len(calls) == 1
    assert ai_client.disabled_reason()


def test_429_without_retry_hint_raises_quota_error(gemini):
    gemini([(429, json.dumps({"error": {"message": "slow down"}}))])
    with pytest.raises(AIQuotaError):
        ai_client.generate_text("x")


def test_server_error_backoff_then_success(gemini):
    calls = gemini([(503, "{}"), (500, "{}"), (200, OK_BODY)])
    assert ai_client.generate_text("x") == "Python, React"
    assert len(calls) == 3


def test_server_error_gives_up_after_max_attempts(gemini):
    calls = gemini([(503, "{}")] * 3)
    with pytest.raises(AIRequestError):
        ai_client.generate_text("x", max_attempts=3)
    assert len(calls) == 3


def test_unknown_model_404(gemini, monkeypatch):
    monkeypatch.setenv("GEMINI_MODEL", "gemini-0-nope")
    gemini([(404, json.dumps({"error": {"message": "models/gemini-0-nope is not found"}}))])
    with pytest.raises(AIRequestError) as exc:
        ai_client.generate_text("x")
    assert "GEMINI_MODEL" in str(exc.value)


def test_paid_only_model_rejected_before_any_request(gemini, monkeypatch):
    monkeypatch.setenv("GEMINI_MODEL", "gemini-4-carbon")
    calls = gemini([])
    with pytest.raises(AINotConfigured):
        ai_client.generate_text("x")
    assert calls == []


def test_network_error_message_has_no_key(gemini):
    gemini([AIRequestError("Network error while contacting the AI service: timed out")])
    with pytest.raises(AIRequestError) as exc:
        ai_client.generate_text("x")
    assert SECRET not in str(exc.value)


def test_blocked_prompt_and_empty_answer(gemini):
    gemini([(200, json.dumps({"promptFeedback": {"blockReason": "SAFETY"}}))])
    with pytest.raises(AIRequestError):
        ai_client.generate_text("x")
    ai_client.reset()
    gemini([(200, json.dumps({"candidates": [{"content": {"parts": []}, "finishReason": "MAX_TOKENS"}]}))])
    with pytest.raises(AIRequestError):
        ai_client.generate_text("x")


def test_invalid_json_response(gemini):
    gemini([(200, "<html>oops</html>")])
    with pytest.raises(AIRequestError):
        ai_client.generate_text("x")
