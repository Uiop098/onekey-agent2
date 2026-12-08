import unittest

from onekey import providers


class DetectTests(unittest.TestCase):
    def test_prefixes(self):
        cases = {"sk-ant-abc123": "anthropic", "sk-or-v1-abc": "openrouter", "gsk_abcdef": "groq", "AIzaSyABC": "google",
                 "xai-abc": "xai", "csk-abc": "cerebras", "sk-proj-abc": "openai", "sk-abc": "openai"}
        for key, expected in cases.items():
            self.assertEqual(providers.detect_provider(key), expected, key)
        self.assertIsNone(providers.detect_provider("totally-unknown"))


class ResolveTests(unittest.TestCase):
    def test_universal_env_var_detects_provider(self):
        c = providers.resolve({}, env={"ONEKEY_API_KEY": "sk-ant-zzz", "OPENAI_API_KEY": "sk-x"})
        self.assertEqual((c.provider, c.api_key, c.source), ("anthropic", "sk-ant-zzz", "ONEKEY_API_KEY"))
        self.assertEqual((c.protocol, c.base_url, c.context), ("anthropic", "https://api.anthropic.com", 200_000))
        self.assertEqual(c.model, providers.PROVIDERS["anthropic"].default_model)

    def test_provider_specific_env_is_picked_up(self):
        c = providers.resolve({}, env={"GROQ_API_KEY": "gsk_123"})
        self.assertEqual((c.provider, c.source, c.protocol), ("groq", "GROQ_API_KEY", "openai"))

    def test_config_key_used_last(self):
        c = providers.resolve({"api_key": "AIzaKey", "provider": "google"}, env={})
        self.assertEqual((c.provider, c.source), ("google", "config file"))

    def test_config_key_is_never_sent_to_a_different_provider(self):
        with self.assertRaises(providers.KeyResolutionError):
            providers.resolve({"api_key": "sk-abc", "provider": "openai"}, env={}, provider_override="openrouter")
        c = providers.resolve({"api_key": "sk-abc", "provider": "openai", "model": "gpt-x"}, env={}, model_override="gpt-y")
        self.assertEqual((c.provider, c.model), ("openai", "gpt-y"))

    def test_distinctive_prefix_beats_stale_config_provider_but_generic_sk_does_not(self):
        c = providers.resolve({"provider": "openai", "model": "gpt-x"}, env={"ONEKEY_API_KEY": "sk-ant-1"})
        self.assertEqual(c.provider, "anthropic")
        self.assertNotEqual(c.model, "gpt-x")
        c = providers.resolve({"provider": "deepseek"}, env={"ONEKEY_API_KEY": "sk-deepseekkey"})
        self.assertEqual((c.provider, c.base_url), ("deepseek", "https://api.deepseek.com/v1"))

    def test_model_spec_selects_provider(self):
        c = providers.resolve({}, env={"OPENROUTER_API_KEY": "sk-or-1"}, model_override="openrouter/anthropic/claude-sonnet-4.5")
        self.assertEqual((c.provider, c.model), ("openrouter", "anthropic/claude-sonnet-4.5"))
        c = providers.resolve({}, env={"ONEKEY_API_KEY": "k"}, provider_override="openrouter", model_override="some/model")
        self.assertEqual(c.model, "some/model")

    def test_local_providers_need_no_key(self):
        c = providers.resolve({}, env={}, provider_override="ollama")
        self.assertEqual((c.provider, c.api_key, c.local, c.base_url), ("ollama", "", True, "http://localhost:11434/v1"))
        self.assertTrue(c.needs_model)
        c = providers.resolve({}, env={}, model_override="ollama/qwen2.5-coder:7b")
        self.assertEqual((c.provider, c.model, c.needs_model), ("ollama", "qwen2.5-coder:7b", False))
        for name, port in (("lmstudio", "1234"), ("llamacpp", "8080"), ("vllm", "8000")):
            self.assertIn(port, providers.resolve({}, env={}, provider_override=name).base_url)

    def test_base_url_alone_means_custom_endpoint(self):
        c = providers.resolve({}, env={}, base_url_override="http://localhost:9999/v1", model_override="foo")
        self.assertEqual((c.provider, c.model, c.local, c.base_url), ("custom", "foo", True, "http://localhost:9999/v1"))

    def test_custom_provider_from_config(self):
        cfg = {"providers": {"acme": {"base_url": "http://x/v1", "key_env": "ACME_KEY", "default_model": "m1", "context": 64000}}}
        c = providers.resolve(cfg, env={"ACME_KEY": "k"}, provider_override="acme")
        self.assertEqual((c.provider, c.model, c.base_url, c.api_key, c.context), ("acme", "m1", "http://x/v1", "k", 64000))
        with self.assertRaises(providers.KeyResolutionError):
            providers.resolve(cfg, env={}, provider_override="acme")        # hosted custom providers still need a key
        cfg["providers"]["acme"]["keyless"] = True
        self.assertEqual(providers.resolve(cfg, env={}, provider_override="acme").api_key, "")

    def test_key_pool(self):
        c = providers.resolve({}, env={"ONEKEY_API_KEYS": "sk-ant-a, sk-ant-b"})
        self.assertEqual((c.provider, c.keys, c.api_key), ("anthropic", ("sk-ant-a", "sk-ant-b"), "sk-ant-a"))

    def test_errors(self):
        with self.assertRaises(providers.KeyResolutionError):
            providers.resolve({}, env={})
        with self.assertRaises(providers.KeyResolutionError):
            providers.resolve({}, env={"ONEKEY_API_KEY": "mystery-key"})
        with self.assertRaises(providers.KeyResolutionError):
            providers.resolve({}, env={"ONEKEY_API_KEY": "k"}, provider_override="newco")      # unknown provider, no model
        c = providers.resolve({}, env={"ONEKEY_API_KEY": "k"}, provider_override="new-co", model_override="m1")
        self.assertEqual(c.key_env, "NEW_CO_API_KEY")

    def test_context_window_rules(self):
        self.assertEqual(providers.resolve({}, env={"ONEKEY_API_KEY": "sk-ant-1"}, context_override=50000).context, 50000)
        self.assertEqual(providers.resolve({"context": 12345}, env={}, provider_override="ollama", model_override="x").context, 12345)
        self.assertEqual(providers.resolve({}, env={"GOOGLE_API_KEY": "AIzaK"}).context, 1_000_000)


if __name__ == "__main__":
    unittest.main()
