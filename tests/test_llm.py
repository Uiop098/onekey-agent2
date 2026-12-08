import json
import os
import unittest
from unittest import mock

from onekey import llm
from onekey.providers import Credentials
from onekey.tools import TOOL_SPECS

from mock_api import (MockAPI, anthropic_sse, anthropic_text, anthropic_tool, openai_sse, openai_text, openai_tool)

KEY = "sk-test-SECRETKEY-123456"
NOSLEEP = lambda s: None


def anth(url, keys=(KEY,), **kw):
    return llm.AnthropicClient(list(keys), "m-1", url, sleep=NOSLEEP, **kw)


def oai(url, keys=(KEY,), **kw):
    return llm.OpenAICompatClient(list(keys), "gpt-x", url, sleep=NOSLEEP, **kw)


class AnthropicTests(unittest.TestCase):
    def test_request_shape_and_cache_markers(self):
        with MockAPI([anthropic_tool("list_dir", {"path": "."}, text="looking")]) as api:
            r = anth(api.url).chat("SYS", [{"role": "user", "text": "hi"}], TOOL_SPECS)
        path, headers, body = api.requests[0]
        self.assertEqual(path, "/v1/messages")
        self.assertEqual(headers["x-api-key"], KEY)
        self.assertEqual(headers["anthropic-version"], "2023-06-01")
        self.assertEqual(body["system"][0]["text"], "SYS")
        self.assertEqual(body["system"][0]["cache_control"], {"type": "ephemeral"})
        self.assertIn("cache_control", body["tools"][-1])
        self.assertEqual(body["messages"][-1]["content"][-1]["cache_control"], {"type": "ephemeral"})
        self.assertNotIn("stream", body)
        self.assertEqual(r.text, "looking")
        self.assertEqual(r.tool_calls[0].name, "list_dir")
        self.assertEqual((r.input_tokens, r.output_tokens), (20, 8))

    def test_cache_can_be_disabled(self):
        with MockAPI([anthropic_text("x")]) as api:
            anth(api.url, cache=False).chat("S", [{"role": "user", "text": "hi"}], TOOL_SPECS)
        body = api.requests[0][2]
        self.assertNotIn("cache_control", json.dumps(body))

    def test_streaming_text_and_tool_json_reassembled(self):
        got = []
        stream = anthropic_sse(["Hel", "lo ", "world"], tool=("tu9", "read_file", {"path": "a/b.py", "start_line": 3}), usage=(40, 11, 25))
        with MockAPI([stream]) as api:
            r = anth(api.url).chat("S", [{"role": "user", "text": "hi"}], TOOL_SPECS, on_text=got.append)
        self.assertEqual("".join(got), "Hello world")
        self.assertEqual(got, ["Hel", "lo ", "world"])
        self.assertEqual(r.text, "Hello world")
        self.assertEqual(r.tool_calls[0].args, {"path": "a/b.py", "start_line": 3})
        self.assertEqual((r.input_tokens, r.output_tokens, r.cached_tokens), (65, 11, 25))
        self.assertTrue(api.requests[0][2]["stream"])

    def test_non_sse_reply_still_works_when_streaming_requested(self):
        got = []
        with MockAPI([anthropic_text("plain")]) as api:
            r = anth(api.url).chat("S", [{"role": "user", "text": "x"}], None, on_text=got.append)
        self.assertEqual((r.text, got), ("plain", ["plain"]))

    def test_tool_results_wire_format(self):
        msgs = [{"role": "user", "text": "t"},
                {"role": "assistant", "text": "", "tool_calls": [llm.ToolCall("a1", "read_file", {"path": "x"})]},
                {"role": "tool", "results": [{"id": "a1", "name": "read_file", "content": "boom", "is_error": True}]}]
        wire = llm.AnthropicClient.to_wire(msgs)
        self.assertEqual(wire[1]["content"][0]["type"], "tool_use")
        self.assertEqual(wire[2]["content"][0], {"type": "tool_result", "tool_use_id": "a1", "content": "boom", "is_error": True})

    def test_retry_then_success(self):
        sleeps = []
        with MockAPI([(429, {"error": "slow"}), anthropic_text("ok")]) as api:
            c = llm.AnthropicClient([KEY], "m", api.url, sleep=sleeps.append)
            self.assertEqual(c.chat("s", [{"role": "user", "text": "x"}]).text, "ok")
        self.assertEqual((len(api.requests), len(sleeps)), (2, 1))

    def test_error_redacts_key(self):
        with MockAPI([(401, {"error": f"bad key {KEY}"})]) as api:
            with self.assertRaises(llm.LLMError) as ctx:
                anth(api.url).chat("s", [{"role": "user", "text": "x"}])
        self.assertEqual(ctx.exception.status, 401)
        self.assertNotIn(KEY, str(ctx.exception))

    def test_key_pool_rotates_on_rate_limit(self):
        with MockAPI([(429, {"error": "limit"}), anthropic_text("fine")]) as api:
            r = anth(api.url, keys=("key-one-111111", "key-two-222222")).chat("s", [{"role": "user", "text": "x"}])
        self.assertEqual(r.text, "fine")
        self.assertEqual([h["x-api-key"] for _, h, _ in api.requests], ["key-one-111111", "key-two-222222"])

    def test_list_models(self):
        with MockAPI(models={"data": [{"id": "b"}, {"id": "a"}]}) as api:
            self.assertEqual(anth(api.url).list_models(), ["a", "b"])
        self.assertEqual(api.requests[0][0], "/v1/models")


class OpenAITests(unittest.TestCase):
    def test_request_and_parse(self):
        with MockAPI([openai_tool("search", {"pattern": "x"})]) as api:
            r = oai(api.url + "/v1").chat("SYS", [{"role": "user", "text": "hi"}], TOOL_SPECS)
        path, headers, body = api.requests[0]
        self.assertEqual(path, "/v1/chat/completions")
        self.assertEqual(headers["authorization"], f"Bearer {KEY}")
        self.assertEqual(body["messages"][0], {"role": "system", "content": "SYS"})
        self.assertEqual(body["tools"][0]["type"], "function")
        self.assertEqual(r.tool_calls[0].args, {"pattern": "x"})

    def test_keyless_local_sends_no_auth_header(self):
        with MockAPI([openai_text("hi")]) as api:
            oai(api.url + "/v1", keys=()).chat("s", [{"role": "user", "text": "x"}])
        self.assertNotIn("authorization", api.requests[0][1])

    def test_streaming_text_and_tool_calls(self):
        got = []
        stream = openai_sse(["He", "llo"], tool=("c7", "write_file", {"path": "a.txt", "content": "A"}), usage=(33, 7))
        with MockAPI([stream]) as api:
            r = oai(api.url).chat("s", [{"role": "user", "text": "x"}], TOOL_SPECS, on_text=got.append)
        self.assertEqual("".join(got), "Hello")
        self.assertEqual(r.tool_calls[0].id, "c7")
        self.assertEqual(r.tool_calls[0].args, {"path": "a.txt", "content": "A"})
        self.assertEqual((r.input_tokens, r.output_tokens), (33, 7))
        self.assertEqual(api.requests[0][2]["stream_options"], {"include_usage": True})

    def test_stream_options_rejected_then_retried_without(self):
        with MockAPI([(400, {"error": "unknown field stream_options"}), openai_sse(["ok"])]) as api:
            got = []
            c = oai(api.url)
            r = c.chat("s", [{"role": "user", "text": "x"}], None, on_text=got.append)
        self.assertEqual(r.text, "ok")
        self.assertNotIn("stream_options", api.requests[1][2])
        self.assertFalse(c.usage_opt)

    def test_bad_tool_arguments_surface_as_error(self):
        with MockAPI([openai_tool("search", {}, raw_args="{not json")]) as api:
            r = oai(api.url).chat("s", [{"role": "user", "text": "x"}])
        self.assertIn("__error__", r.tool_calls[0].args)

    def test_tool_message_wire_format(self):
        msgs = [{"role": "assistant", "text": "", "tool_calls": [llm.ToolCall("c1", "list_dir", {})]},
                {"role": "tool", "results": [{"id": "c1", "name": "list_dir", "content": "a", "is_error": False}]}]
        wire = llm.OpenAICompatClient.to_wire("S", msgs)
        self.assertEqual(wire[1]["tool_calls"][0]["function"]["arguments"], "{}")
        self.assertEqual(wire[2], {"role": "tool", "tool_call_id": "c1", "content": "a"})

    def test_list_models_shapes(self):
        with MockAPI(models={"data": [{"id": "qwen2.5-coder:7b"}, {"id": "llama3.1"}]}) as api:
            self.assertEqual(oai(api.url + "/v1").list_models(), ["llama3.1", "qwen2.5-coder:7b"])
        with MockAPI(models={"models": [{"name": "x1"}]}) as api:
            self.assertEqual(oai(api.url).list_models(), ["x1"])


class TransportTests(unittest.TestCase):
    def test_keep_alive_reuses_one_connection(self):
        with MockAPI([openai_text("a"), openai_text("b"), openai_text("c")]) as api:
            c = oai(api.url)
            for _ in range(3):
                c.chat("s", [{"role": "user", "text": "x"}])
        self.assertEqual(api.connections, 1)

    def test_refuses_key_over_plain_http_to_public_host(self):
        with self.assertRaises(llm.LLMError):
            llm.Transport("http://api.example.com/v1", ["k"], lambda k: {})
        with mock.patch.dict(os.environ, {"ONEKEY_ALLOW_INSECURE": "1"}):
            llm.Transport("http://api.example.com/v1", ["k"], lambda k: {})
        llm.Transport("http://192.168.1.20:8080/v1", ["k"], lambda k: {})    # private network is fine
        llm.Transport("http://api.example.com/v1", [], lambda k: {})         # no key, nothing to leak

    def test_invalid_endpoint(self):
        with self.assertRaises(llm.LLMError):
            llm.Transport("ftp://x", [], lambda k: {})

    def test_network_failure_is_a_clean_error(self):
        c = llm.OpenAICompatClient([], "m", "http://127.0.0.1:9/v1", sleep=NOSLEEP)
        with self.assertRaises(llm.LLMError) as ctx:
            c.chat("s", [{"role": "user", "text": "x"}])
        self.assertIn("network error", str(ctx.exception))


class TextToolTests(unittest.TestCase):
    NAMES = {"read_file", "write_file"}

    def test_parse_blocks(self):
        text = 'Let me check.\n```tool\n{"name": "read_file", "arguments": {"path": "a.py"}}\n```\nand\n```json\n{"name":"write_file","arguments":{"path":"b","content":"x"}}\n```'
        cleaned, calls = llm.parse_tool_blocks(text, self.NAMES)
        self.assertEqual([c.name for c in calls], ["read_file", "write_file"])
        self.assertEqual(calls[0].args, {"path": "a.py"})
        self.assertNotIn("```", cleaned)
        self.assertIn("Let me check.", cleaned)

    def test_bare_json_and_unknown_tool_and_bad_json(self):
        _, calls = llm.parse_tool_blocks('{"name": "read_file", "arguments": {"path": "x"}}', self.NAMES)
        self.assertEqual(len(calls), 1)
        cleaned, calls = llm.parse_tool_blocks('```tool\n{"name": "rm_everything", "arguments": {}}\n```', self.NAMES)
        self.assertEqual(calls, [])
        self.assertIn("rm_everything", cleaned)
        _, calls = llm.parse_tool_blocks('```tool\n{"name": "read_file", "arguments": {oops}\n```', self.NAMES)
        self.assertEqual(calls, [])
        _, calls = llm.parse_tool_blocks('```tool\n{"name": "read_file", "arguments": "{\\"path\\": \\"q\\"}"}\n```', self.NAMES)
        self.assertEqual(calls[0].args, {"path": "q"})

    def test_fence_filter_hides_tool_blocks_in_stream(self):
        out = []
        f = llm._FenceFilter(out.append)
        for piece in ["I will ", "read it.\n``", "`tool\n{\"name\"", ": 1}\n```"]:
            f.feed(piece)
        f.flush()
        self.assertEqual("".join(out), "I will read it.\n")
        out2 = []
        f2 = llm._FenceFilter(out2.append)
        for piece in ["plain `code` and ", "``` not a tool"]:
            f2.feed(piece)
        f2.flush()
        self.assertEqual("".join(out2), "plain `code` and ``` not a tool")

    def test_message_conversion(self):
        msgs = [{"role": "user", "text": "go"},
                {"role": "assistant", "text": "ok", "tool_calls": [llm.ToolCall("1", "read_file", {"path": "a"})]},
                {"role": "tool", "results": [{"id": "1", "name": "read_file", "content": "DATA", "is_error": False}]}]
        wire = llm._to_text_messages(msgs)
        self.assertIn("```tool", wire[1]["text"])
        self.assertTrue(wire[2]["text"].startswith("Tool results:"))
        self.assertIn("DATA", wire[2]["text"])


class AdaptiveTests(unittest.TestCase):
    def test_auto_switches_to_text_tools_when_model_rejects_tools(self):
        reject = (400, {"error": {"message": "registry.ollama.ai/library/gemma does not support tools"}})
        text_call = openai_text('I\'ll look.\n```tool\n{"name": "list_dir", "arguments": {"path": "."}}\n```')
        switched = []
        with MockAPI([reject, text_call, openai_text("done")]) as api:
            c = llm.AdaptiveClient(oai(api.url), "auto", on_switch=lambda: switched.append(1))
            r = c.chat("SYS", [{"role": "user", "text": "x"}], TOOL_SPECS)
            self.assertEqual([tc.name for tc in r.tool_calls], ["list_dir"])
            self.assertEqual(r.text, "I'll look.")
            self.assertTrue(c.prompt_mode)
            r2 = c.chat("SYS", [{"role": "user", "text": "y"}], TOOL_SPECS)
        self.assertEqual(switched, [1])
        first, second, third = (req[2] for req in api.requests)
        self.assertIn("tools", first)
        self.assertNotIn("tools", second)
        self.assertIn("```tool", second["messages"][0]["content"])
        self.assertNotIn("tools", third)

    def test_native_mode_does_not_swallow_errors(self):
        with MockAPI([(400, {"error": "tools are not supported"})]) as api:
            c = llm.AdaptiveClient(oai(api.url), "native")
            with self.assertRaises(llm.LLMError):
                c.chat("s", [{"role": "user", "text": "x"}], TOOL_SPECS)

    def test_unrelated_400_is_not_treated_as_missing_tool_support(self):
        with MockAPI([(400, {"error": "context length exceeded"})]) as api:
            c = llm.AdaptiveClient(oai(api.url), "auto")
            with self.assertRaises(llm.LLMError):
                c.chat("s", [{"role": "user", "text": "x"}], TOOL_SPECS)
        self.assertFalse(c.prompt_mode)

    def test_prompt_mode_streaming_hides_blocks(self):
        shown = []
        stream = openai_sse(["Looking. ", "```tool\n", '{"name": "list_dir", "arguments": {}}', "\n```"])
        with MockAPI([stream]) as api:
            c = llm.AdaptiveClient(oai(api.url), "prompt")
            r = c.chat("s", [{"role": "user", "text": "x"}], TOOL_SPECS, on_text=shown.append)
        self.assertEqual("".join(shown).strip(), "Looking.")
        self.assertEqual(r.tool_calls[0].name, "list_dir")


class MakeClientTests(unittest.TestCase):
    def creds(self, **kw):
        base = dict(provider="x", key_env="X_API_KEY", api_key="k", model="m", source="t", protocol="openai",
                    base_url="http://127.0.0.1:1/v1", context=1000, keys=("k",), local=True)
        base.update(kw)
        return Credentials(**base)

    def test_routing(self):
        self.assertIsInstance(llm.make_client(self.creds(protocol="anthropic", base_url="http://127.0.0.1:1")).inner, llm.AnthropicClient)
        self.assertIsInstance(llm.make_client(self.creds()).inner, llm.OpenAICompatClient)
        with self.assertRaises(llm.LLMError):
            llm.make_client(self.creds(base_url=""))


if __name__ == "__main__":
    unittest.main()
