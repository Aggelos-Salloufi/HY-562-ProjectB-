import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import requests

from sumqa import run
from sumqa.common import read_jsonl, write_jsonl
from sumqa.llm import LLM, OLLAMA_MAX_OUTPUT
from sumqa.common import sha


class ResumeTests(unittest.TestCase):
    def test_ollama_retry_preserves_prompt_and_caches_success(self):
        with tempfile.TemporaryDirectory() as tmp:
            client = LLM("ollama:test", cache_dir=tmp)
            try:
                response = Mock()
                response.json.return_value = {"message": {"content": "answer"}}
                with patch("sumqa.llm.requests.post", side_effect=[requests.ReadTimeout(), response]) as post, \
                        patch("sumqa.llm.time.sleep"):
                    self.assertEqual(client.generate("system", "prompt")["text"], "answer")
                    self.assertTrue(client.generate("system", "prompt")["cached"])
                    self.assertEqual(post.call_count, 2)
                    self.assertEqual(post.call_args_list[0].kwargs["json"], post.call_args_list[1].kwargs["json"])
                    self.assertEqual(post.call_args.kwargs["json"]["options"]["num_predict"], OLLAMA_MAX_OUTPUT)
            finally:
                client.close()

    def test_interrupted_run_reuses_completed_query_outcomes(self):
        with tempfile.TemporaryDirectory() as tmp:
            previous = os.getcwd()
            os.chdir(tmp)
            try:
                Path("toy.nt").write_text('<urn:a> <urn:p> <urn:b> .\n')
                questions = [{"id": i, "question": str(i), "entities": [], "sparql": "ASK { ?s ?p ?o }",
                              "gold_answers": ["true"]} for i in ("first", "second", "third")]
                write_jsonl("gold.jsonl", questions)
                argv = ["run", "--resume", "--model", "ollama:test", "--kg", "toy", "--context", "none",
                        "--bench", "gold.jsonl", "--endpoint", "file:toy.nt", "--out", "result.jsonl"]
                choices = []
                def generate(_, system, user, record):
                    choices.append(record["id"])
                    if len(choices) == 2:
                        raise requests.ReadTimeout()
                    return {"text": record["sparql"], "completion_tokens": 10}
                with patch.object(sys, "argv", argv), patch.object(LLM, "generate", generate):
                    with patch.object(run.SparqlClient, "query", return_value={
                            "ok": False, "answers": [], "error": "timeout after 30s"}):
                        with self.assertRaises(SystemExit) as interrupted:
                            run.main()
                        self.assertEqual(interrupted.exception.code, 75)
                    self.assertFalse(Path("result.jsonl").exists())
                    run.main()
                rows = list(read_jsonl("result.jsonl"))
                self.assertEqual(choices, ["first", "second", "third", "second"])
                self.assertEqual([r["id"] for r in rows], ["first", "second", "third"])
                self.assertEqual(rows[0]["error"], "timeout after 30s")
                self.assertEqual(rows[1]["answers"], ["true"])
                self.assertEqual(json.loads(Path("result.jsonl.context.json").read_text()), {"lines": []})
            finally:
                os.chdir(previous)

    def test_reuse_only_compatible_legacy_generations(self):
        with tempfile.TemporaryDirectory() as tmp:
            client = LLM("ollama:test", cache_dir=tmp)
            try:
                key = sha("ollama:test\nsystem\nprompt")
                client.cache.put(key, {"text": "complete", "completion_tokens": 80})
                self.assertTrue(client.cached("system", "prompt")["cached"])
                client.cache.put(key, {"text": "too long", "completion_tokens": OLLAMA_MAX_OUTPUT + 1})
                self.assertIsNone(client.cached("system", "prompt"))
            finally:
                client.close()
