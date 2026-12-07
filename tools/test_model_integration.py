"""Credential isolation, real request envelopes, configuration, and agent integration."""
from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app import app
from core import agent, llm_client, model_config


def response(message, status=200, reason="stop"):
    return Mock(status_code=status, json=lambda: {"choices": [{"message": message, "finish_reason": reason}]})


def tool_message():
    return {"role": "assistant", "content": None, "tool_calls": [{"id": "probe-one", "type": "function",
            "function": {"name": "connection_probe", "arguments": '{"value":"filinglens-ok"}'}}]}


class ModelIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        patch.dict(os.environ, {}, clear=True).start()
        patch.object(model_config, "CONFIG_PATH", Path(self.directory.name) / "model.local").start()
        self.post = patch.object(llm_client.requests, "post").start()
        self.addCleanup(patch.stopall)
        self.client = app.test_client()
        self.config = {"base_url": "https://api.deepseek.com", "model": "deepseek-flash", "api_key": "fixture-secret-only"}
        llm_client.clear_error()

    def test_missing_key_stays_unconfigured_and_sends_no_request(self):
        self.assertFalse(llm_client.is_available())
        self.assertIsNone(llm_client.chat_tools([], []))
        result = self.client.post("/api/model", json={"model": "deepseek-flash"})
        self.assertEqual(result.status_code, 400)
        self.post.assert_not_called()
        self.assertFalse(model_config.CONFIG_PATH.exists())

    def test_success_tests_full_tool_round_trip_then_saves_and_activates(self):
        self.post.side_effect = [response(tool_message()), response({"role": "assistant", "content": "连接成功"})]
        result = self.client.post("/api/model", json=self.config)
        data = result.get_json()
        self.assertEqual(result.status_code, 200)
        self.assertTrue(data["tool_calling"])
        self.assertNotIn(self.config["api_key"], result.get_data(as_text=True))
        self.assertTrue(llm_client.is_available())
        self.assertEqual(model_config.current(), self.config)
        first = self.post.call_args_list[0]
        self.assertEqual(first.args[0], "https://api.deepseek.com/chat/completions")
        self.assertEqual(first.kwargs["headers"]["Authorization"], "Bearer fixture-secret-only")
        self.assertEqual(first.kwargs["json"]["thinking"], {"type": "disabled"})
        self.assertFalse(first.kwargs["allow_redirects"])
        second_messages = self.post.call_args_list[1].kwargs["json"]["messages"]
        self.assertEqual(second_messages[-1]["role"], "tool")
        self.assertEqual(second_messages[-1]["tool_call_id"], "probe-one")

    def test_invalid_credentials_are_redacted_and_do_not_replace_saved_config(self):
        model_config.save(self.config)
        self.post.return_value = response({}, status=401)
        result = self.client.post("/api/model", json={**self.config, "api_key": "invalid-new-key"})
        self.assertEqual(result.status_code, 400)
        self.assertIn("API Key 无效", result.get_json()["error"])
        self.assertNotIn("invalid-new-key", result.get_data(as_text=True))
        self.assertEqual(model_config.current(), self.config)

    def test_model_that_cannot_call_tools_is_not_saved(self):
        self.post.return_value = response({"content": "我能回答"})
        result = self.client.post("/api/model", json=self.config)
        self.assertEqual(result.status_code, 400)
        self.assertIn("没有正确调用工具", result.get_json()["error"])
        self.assertFalse(model_config.CONFIG_PATH.exists())

    def test_status_reports_knowledge_and_never_returns_saved_key(self):
        model_config.save(self.config)
        result = self.client.get("/api/model")
        self.assertTrue(result.get_json()["has_api_key"])
        self.assertEqual(result.get_json()["knowledge"]["docs"], 17)
        self.assertIsNone(result.get_json()["knowledge"]["database"])
        self.assertNotIn(self.config["api_key"], result.get_data(as_text=True))

    def test_blank_key_preserves_same_endpoint_but_is_not_sent_to_another(self):
        model_config.save(self.config)
        self.assertEqual(model_config.candidate({**self.config, "api_key": ""})["api_key"], self.config["api_key"])
        with self.assertRaises(ValueError):
            model_config.candidate({"base_url": "https://another.example/v1", "model": "custom"})
        self.post.assert_not_called()

    def test_loopback_model_can_work_without_key_and_custom_payload_is_portable(self):
        config = model_config.validate({"base_url": "http://127.0.0.1:11434/v1/chat/completions", "model": "local-model"})
        self.assertTrue(model_config.ready(config))
        self.post.return_value = response({"content": "local reply"})
        llm_client._request(config, [{"role": "user", "content": "test"}])
        self.assertNotIn("Authorization", self.post.call_args.kwargs["headers"])
        self.assertNotIn("thinking", self.post.call_args.kwargs["json"])
        for url in ["http://cloud.example", "https://key:secret@cloud.example", "https://cloud.example?key=secret"]:
            with self.assertRaises(ValueError):
                model_config.validate({"base_url": url})

    def test_configuration_mutations_reject_foreign_origins_hosts_and_non_json(self):
        for kwargs in [{"headers": {"Origin": "https://foreign.example"}}, {"base_url": "http://foreign.example"},
                       {"environ_overrides": {"REMOTE_ADDR": "10.0.0.2"}}]:
            self.assertEqual(self.client.post("/api/model", json=self.config, **kwargs).status_code, 403)
        self.assertEqual(self.client.post("/api/model", data='{}').status_code, 400)
        self.assertEqual(self.client.post("/api/model", json=[]).status_code, 400)
        self.post.assert_not_called()

    def test_environment_configuration_is_supported_and_not_overwritten(self):
        with patch.dict(os.environ, {"DEEPSEEK_API_KEY": "environment-fixture"}):
            self.assertTrue(llm_client.is_available())
            result = self.client.get("/api/model")
            self.assertEqual(result.get_json()["source"], "environment")
            self.assertNotIn("environment-fixture", result.get_data(as_text=True))
            self.assertEqual(self.client.post("/api/model", json=self.config).status_code, 400)

    def test_open_questions_use_model_and_are_marked_as_general_knowledge(self):
        model_config.save(self.config)
        self.post.return_value = response({"role": "assistant", "content": "先列出目标，再安排任务。"})
        result = agent.ask("帮我写一段工作计划")
        self.assertEqual(result["engine"], "llm")
        self.assertFalse(result["calls"])
        self.assertIn("通用知识", result["answer_basis"])

    def test_live_data_requires_tools_and_tool_messages_remain_valid_json(self):
        model_config.save(self.config)
        messages = [{"role": "assistant", "content": "不能用未核实的数字"},
                    {"role": "assistant", "tool_calls": [{"id": "calendar", "type": "function", "function": {
                        "name": "get_earnings_calendar", "arguments": '{"start":"2026-10-01","end":"2026-10-31"}'}}]},
                    {"role": "assistant", "content": "以下是来源已核实的日历。"}]
        env = {"ok": True, "tool": "get_earnings_calendar", "args": {}, "source": "fixture",
               "data": {"items": [{"name": "x" * 30000}]}, "text": "财报日历测试摘要"}
        with patch.object(llm_client, "chat_tools", side_effect=messages) as chat, patch.object(agent, "call", return_value=env):
            result = agent.ask("十月份有哪些公司出财报")
            self.assertEqual(result["engine"], "llm")
            tool = next(m for m in chat.call_args.args[0] if m["role"] == "tool")
            self.assertTrue(json.loads(tool["content"])["data"]["truncated"])

    def test_model_error_falls_back_visibly_without_leaking_upstream_body(self):
        model_config.save(self.config)
        self.post.return_value = response({}, status=429)
        result = agent.ask("20-F 是什么")
        self.assertEqual(result["engine"], "rule")
        self.assertIn("429", result["llm_fallback"])
        self.assertNotIn(self.config["api_key"], json.dumps(result))


if __name__ == "__main__":
    unittest.main(verbosity=2)
