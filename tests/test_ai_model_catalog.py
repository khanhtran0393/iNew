import asyncio
import unittest
from unittest.mock import AsyncMock, MagicMock, patch
from app.services.ai_model_catalog import model_listing_urls
from app.services.llm_providers import (
    LLMError,
    _responses_completion_text,
    complete,
    openai_api_endpoints,
    openai_models_url,
)


class TestAiModelCatalog(unittest.TestCase):
    def test_responses_and_chat_urls_preserve_full_endpoint(self):
        chat, responses, mode = openai_api_endpoints(
            "https://api.xingchiapi.com/v1/responses"
        )
        self.assertEqual(chat, "https://api.xingchiapi.com/v1/chat/completions")
        self.assertEqual(responses, "https://api.xingchiapi.com/v1/responses")
        self.assertEqual(mode, "responses")
        self.assertEqual(
            openai_models_url("https://api.xingchiapi.com/v1/responses"),
            "https://api.xingchiapi.com/v1/models",
        )

    def test_discovery_uses_sibling_models_for_full_endpoints(self):
        for suffix in ("/v1", "/v1/models", "/v1/chat/completions", "/v1/responses"):
            with self.subTest(suffix=suffix):
                self.assertEqual(
                    model_listing_urls("custom", "https://api.xingchiapi.com" + suffix),
                    ["https://api.xingchiapi.com/v1/models"],
                )

    def test_custom_placeholder_never_falls_back_to_an_unrelated_model(self):
        for model in (None, "", "default", "custom-model"):
            with self.subTest(model=model):
                with self.assertRaises(LLMError) as raised:
                    asyncio.run(
                        complete(
                            provider="custom",
                            api_key="test-key",
                            model=model,
                            base_url="http://127.0.0.1:1/v1/responses",
                            prompt="hello",
                            timeout=0.2,
                            retry_on_rate_limit=False,
                        )
                    )
                self.assertIn("model", str(raised.exception).lower())

    def test_pollinations_keyed_routing_preserves_anonymous_and_custom_endpoints(self):
        async def exercise(api_key, base_url=None, model="openai"):
            response = MagicMock()
            response.status_code = 200
            response.json.return_value = {"choices": [{"message": {"content": "OK"}, "finish_reason": "stop"}]}
            with patch("httpx.AsyncClient.post", new_callable=AsyncMock, return_value=response) as post:
                result = await complete(
                    provider="pollinations",
                    api_key=api_key,
                    model=model,
                    base_url=base_url,
                    prompt="test",
                    retry_on_rate_limit=False,
                )
            self.assertEqual(result, "OK")
            return post.call_args

        keyed = asyncio.run(exercise("test-key"))
        self.assertEqual(keyed.args[0], "https://gen.pollinations.ai/v1/chat/completions")
        self.assertEqual(keyed.kwargs["json"]["model"], "openai/gpt-6-luna")
        self.assertEqual(keyed.kwargs["headers"]["Authorization"], "Bearer test-key")

        legacy = asyncio.run(exercise("test-key", "https://text.pollinations.ai/openai"))
        self.assertEqual(legacy.args[0], "https://gen.pollinations.ai/v1/chat/completions")
        self.assertEqual(legacy.kwargs["json"]["model"], "openai/gpt-6-luna")

        classic = asyncio.run(exercise("test-key", model="openai/gpt-6-luna:classic"))
        self.assertEqual(classic.kwargs["json"]["model"], "openai/gpt-6-luna")

        anonymous = asyncio.run(exercise(""))
        self.assertEqual(anonymous.args[0], "https://text.pollinations.ai/openai")
        self.assertEqual(anonymous.kwargs["json"]["model"], "openai")

        custom = asyncio.run(exercise("test-key", "https://api.example.test/v1", "vendor/custom-model"))
        self.assertEqual(custom.args[0], "https://api.example.test/v1/chat/completions")
        self.assertEqual(custom.kwargs["json"]["model"], "vendor/custom-model")

    def test_responses_text_and_incomplete_status_are_checked(self):
        response = {
            "status": "completed",
            "output": [
                {"type": "reasoning", "summary": []},
                {"type": "message", "content": [{"type": "output_text", "text": "OK"}]},
            ],
        }
        self.assertEqual(_responses_completion_text(response, "custom"), "OK")
        with self.assertRaisesRegex(LLMError, "max_output_tokens"):
            _responses_completion_text(
                {
                    "status": "incomplete",
                    "incomplete_details": {"reason": "max_output_tokens"},
                    "output": [],
                },
                "custom",
            )


if __name__ == "__main__":
    unittest.main()
