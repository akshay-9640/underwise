"""Fireworks requests through the actual OpenAI SDK, without network or credits."""
import json
import tempfile
from pathlib import Path
from unittest import TestCase
from unittest.mock import patch

import httpx
from openai import OpenAI
from knight_intake.ai import AIClient, FIREWORKS_BASE_URL
from test_pipeline import analysis


class FireworksTests(TestCase):
    def run_case(self, *, finish="stop", text=None, refusal=None, code=200):
        requests = []

        def handle(request):
            requests.append(request)
            if code != 200:
                return httpx.Response(code, json={"error": {"message": "bad credentials", "type": "authentication_error"}})
            return httpx.Response(200, json={
                "id": "fw-test-response", "object": "chat.completion", "created": 0, "model": "actual-fw-model",
                "choices": [{"index": 0, "finish_reason": finish,
                             "message": {"role": "assistant", "content": text if text is not None else analysis().model_dump_json(), "refusal": refusal}}],
                "usage": {"prompt_tokens": 20, "completion_tokens": 10, "total_tokens": 30}})

        sdk = OpenAI(api_key="fake-fireworks-key", base_url=FIREWORKS_BASE_URL, max_retries=0,
                     http_client=httpx.Client(transport=httpx.MockTransport(handle)))
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.addCleanup(sdk.close)
        ai = AIClient(Path(tmp.name), provider="fireworks", model="requested-fw-model", client=sdk)
        return ai, requests

    def test_actual_sdk_request_schema_provider_and_cache(self):
        ai, requests = self.run_case()
        result = ai.analyze({}, {})
        self.assertEqual(result["status"], "live")
        self.assertEqual(result["provider"], "fireworks")
        self.assertEqual(result["model"], "actual-fw-model")
        self.assertEqual(str(requests[0].url), FIREWORKS_BASE_URL + "/chat/completions")
        request = json.loads(requests[0].content)
        self.assertEqual(request["response_format"]["type"], "json_schema")
        self.assertIn('"properties"', request["messages"][0]["content"])
        self.assertEqual(request["messages"][1]["content"][0]["type"], "text")
        self.assertEqual(ai.calls[0]["usage"]["total_tokens"], 30)
        self.assertEqual(ai.analyze({}, {})["status"], "cached")
        self.assertEqual(len(requests), 1)
        openai = AIClient(ai.cache_dir, provider="openai", model=ai.model, api_key="")
        self.assertEqual(openai.analyze({}, {})["status"], "unavailable")

    def test_incomplete_refused_and_invalid_are_never_cached(self):
        for kwargs, expected in [({"finish": "length"}, "incomplete"),
                                 ({"refusal": "Cannot comply"}, "refused"),
                                 ({"finish": "content_filter"}, "refused"),
                                 ({"text": "{}"}, "invalid"), ({"text": "not json"}, "invalid")]:
            with self.subTest(expected=expected, kwargs=kwargs):
                ai, _ = self.run_case(**kwargs)
                self.assertEqual(ai.analyze({}, {})["status"], expected)
                self.assertFalse(list(ai.cache_dir.glob("*.json")))

    def test_auth_failure_is_nonfatal(self):
        ai, _ = self.run_case(code=401)
        self.assertEqual(ai.analyze({}, {})["status"], "failed")

    def test_text_model_does_not_receive_images_or_use_budget(self):
        ai, requests = self.run_case()
        text, status = ai.transcribe(b"not-an-image", "document", 1)
        self.assertEqual((text, status), ("", "unavailable"))
        self.assertEqual(ai.live_calls, 0)
        self.assertEqual(requests, [])

    def test_provider_configuration_and_missing_key(self):
        with tempfile.TemporaryDirectory() as tmp, patch.dict("os.environ", {"FIREWORKS_API_KEY": "", "FIREWORKS_MODEL": ""}):
            ai = AIClient(Path(tmp), provider="fireworks", api_key="")
            self.assertFalse(ai.available)
            self.assertIn("FIREWORKS_API_KEY", ai.describe())
            self.assertIn("gpt-oss-120b", ai.model)
            self.assertFalse(AIClient(Path(tmp), provider="unknown", api_key="x", model="m").available)
