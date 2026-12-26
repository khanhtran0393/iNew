import unittest

from bs4 import BeautifulSoup

from app.models import AiApiKey
from app.models import Topic
from app.services.ai_key_router import resolve_candidates
from app.services.security_crypto import encrypt_secret
from tests.test_harness import IsolatedDatabaseHarness, create_test_client


class AiRouteGateTests(unittest.TestCase):
    def setUp(self):
        self.harness = IsolatedDatabaseHarness()
        self.client = create_test_client(self.harness, as_user_id=1)

    def tearDown(self):
        self.client.close()
        self.harness.teardown()

    def add_key(self, provider, purpose, *, active=True, base_url=None, topic_id=None):
        with self.harness.session_scope() as db:
            if topic_id == "create":
                topic = Topic(name="Route Scope", slug="route-scope")
                db.add(topic)
                db.flush()
                topic_id = topic.id
            key = AiApiKey(
                provider=provider,
                label=f"route-test-{provider}-{purpose}-{active}",
                api_key_encrypted=encrypt_secret("test-secret-key"),
                model="gpt-4o-mini" if provider != "custom" else "custom-image-model",
                base_url=base_url,
                purpose=purpose,
                is_active=active,
                topic_id=topic_id,
            )
            db.add(key)
            db.flush()
            return key.id

    def save_route(self, task, key_id, model=""):
        return self.client.post(
            "/settings/ai-routes/save",
            data={f"{task}__key0": str(key_id), f"{task}__model0": model},
            follow_redirects=False,
        )

    def test_explicit_route_uses_active_key_even_when_automatic_purpose_differs(self):
        key_id = self.add_key("openai", "rewrite")

        response = self.save_route("verify", key_id, "gpt-4o-mini")

        self.assertEqual(response.status_code, 303)
        candidates = resolve_candidates("verify")
        self.assertTrue(candidates)
        self.assertEqual(candidates[0]["key_id"], key_id)

    def test_inactive_key_cannot_be_saved_as_explicit_route(self):
        key_id = self.add_key("openai", "verify", active=False)

        response = self.save_route("verify", key_id, "gpt-4o-mini")

        self.assertEqual(response.status_code, 422)
        self.assertFalse(any(c["key_id"] == key_id for c in resolve_candidates("verify")))

    def test_topic_scoped_key_cannot_be_saved_on_global_task_route(self):
        key_id = self.add_key("openai", "verify", topic_id="create")

        response = self.save_route("verify", key_id, "gpt-4o-mini")

        self.assertEqual(response.status_code, 422)

    def test_openrouter_and_custom_image_routes_reach_candidate_resolution(self):
        cases = (
            ("openrouter", "https://openrouter.ai/api/v1"),
            ("custom", "https://images.example.test/v1"),
        )
        for provider, base_url in cases:
            with self.subTest(provider=provider):
                key_id = self.add_key(provider, "image_gen", base_url=base_url)
                response = self.save_route("image_gen", key_id)

                self.assertEqual(response.status_code, 303)
                candidates = resolve_candidates("image_gen")
                self.assertTrue(any(candidate["key_id"] == key_id for candidate in candidates))

    def test_routing_page_shows_supported_image_keys_and_disables_inactive_keys(self):
        openrouter_id = self.add_key("openrouter", "rewrite", base_url="https://openrouter.ai/api/v1")
        custom_id = self.add_key("custom", "rewrite", base_url="https://images.example.test/v1")
        inactive_id = self.add_key("openai", "image_gen", active=False)

        response = self.client.get("/settings/ai")

        self.assertEqual(response.status_code, 200)
        route_form = BeautifulSoup(response.text, "html.parser").select_one("#task-routes form")
        self.assertIsNotNone(route_form)
        options = {option.get("value"): option for option in route_form.select("option[value]")}
        self.assertIn(str(openrouter_id), options)
        self.assertIn(str(custom_id), options)
        self.assertIn("disabled", options[str(inactive_id)].attrs)


if __name__ == "__main__":
    unittest.main()
