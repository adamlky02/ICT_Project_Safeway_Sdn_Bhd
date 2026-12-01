"""Chat failure diagnostics without cloud services, credentials or company data."""

import asyncio
import json
import os
import unittest
from threading import Event
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from fastapi import FastAPI, HTTPException, Response
from httpx import ASGITransport, AsyncClient
from sqlalchemy.exc import ProgrammingError

with patch.dict(os.environ, {"DATABASE_URL": "sqlite://", "SECRET_KEY": "test-only-secret-not-for-deployment-12345"}), patch("dotenv.load_dotenv"), patch("boto3.client"):
    from backend.ai import providers
    from backend.route import chat


GROUNDED_REPLY = {
    "answer": "Synthetic answer [S1]", "status": "answered", "source_ids": ["S1"],
    "source_excerpts": [{"source_id": "S1", "quote": "Synthetic policy"}],
    "missing_information": [],
}


class ChatFailureTests(unittest.TestCase):
    def setUp(self):
        self.db = MagicMock()
        self.db.execute.return_value.fetchall.return_value = [
            ("Synthetic policy", "Test manual", "General", "test.txt", "1", 0.1, 1, 1),
        ]
        self.user = SimpleNamespace(id="test-user")
        self.session_id = "test-session"
        self.response = Response()
        for name, options in (
            ("get_or_create_session", {"return_value": SimpleNamespace(id=self.session_id)}),
            ("get_embedding", {"return_value": [0.1] * 3072}),
            ("generate_ai_response", {"return_value": json.dumps(GROUNDED_REPLY)}),
            ("save_chat_turn", {}),
        ):
            mocked = patch.object(chat, name, **options)
            setattr(self, name, mocked.start())
            self.addCleanup(mocked.stop)

    def request(self):
        return chat.chat_with_ai(chat.ChatRequest(message="Synthetic question"), self.db, self.user, self.response)

    def test_missing_column_or_table_reports_schema_update_without_exposing_sql(self):
        for sqlstate in ("42703", "42P01"):
            with self.subTest(sqlstate=sqlstate):
                original = RuntimeError("private-document-text-or-credential")
                original.pgcode = sqlstate
                self.db.execute.side_effect = ProgrammingError("private-sql", {"secret": "private-parameter"}, original)
                with self.assertLogs(chat.logger, level="ERROR") as logs:
                    result = self.request()
                self.assertEqual(self.response.status_code, 503)
                self.assertEqual(result["error_code"], "retrieval_schema_mismatch")
                self.assertIn("database update", result["message"])
                self.assertIn(f"sqlstate={sqlstate}", logs.output[0])
                self.assertIn("20261109_ai_retrieval_v2.sql", logs.output[0])
                for secret in ("private-document-text-or-credential", "private-sql", "private-parameter"):
                    self.assertNotIn(secret, str(result) + str(logs.output))
                self.generate_ai_response.assert_not_called()
                self.save_chat_turn.assert_not_called()
                self.db.rollback.assert_called()

    def test_other_programming_error_does_not_claim_a_migration_will_fix_it(self):
        original = RuntimeError("private-sql-details")
        original.pgcode = "42601"
        self.db.execute.side_effect = ProgrammingError("private-sql", {}, original)
        with self.assertLogs(chat.logger, level="ERROR") as logs:
            result = self.request()
        self.assertEqual(result["error_code"], "chat_retrieval_failed")
        self.assertEqual(self.response.status_code, 500)
        self.assertIn("sqlstate=42601", logs.output[0])
        self.assertNotIn("private-sql", str(logs.output))

    def test_http_error_preserves_session_and_actionable_message(self):
        original = RuntimeError("private-sql-details")
        original.pgcode = "42703"
        self.db.execute.side_effect = ProgrammingError("private-sql", {}, original)
        app = FastAPI()
        app.include_router(chat.router)
        app.dependency_overrides[chat.database.get_db] = lambda: self.db
        app.dependency_overrides[chat.get_current_user] = lambda: self.user

        async def exercise():
            async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
                with self.assertLogs(chat.logger, level="ERROR"):
                    result = await client.post("/api/chat", json={"message": "Synthetic question"})
                self.assertEqual(result.status_code, 503)
                self.assertEqual(result.json()["error_code"], "retrieval_schema_mismatch")
                self.assertEqual(result.json()["session_id"], self.session_id)
                self.assertEqual(result.json()["sources"], [])

        asyncio.run(exercise())

    def test_each_failure_identifies_its_stage_and_preserves_session_without_leaking_details(self):
        for stage, target in (
            ("embedding", self.get_embedding),
            ("retrieval", self.db.execute),
            ("generation", self.generate_ai_response),
        ):
            with self.subTest(stage=stage):
                target.side_effect = RuntimeError("private-document-text-or-credential")
                with self.assertLogs(chat.logger, level="ERROR") as logs:
                    result = self.request()
                target.side_effect = None
                self.assertEqual(result["error_code"], f"chat_{stage}_failed")
                self.assertEqual(result["session_id"], self.session_id)
                self.assertEqual(result["sources"], [])
                self.assertNotIn("currently busy", result["message"])
                self.assertIn(f"stage={stage}", logs.output[0])
                self.assertNotIn("private-document-text-or-credential", str(result) + str(logs.output))
                self.save_chat_turn.assert_not_called()

    def test_embedding_configuration_failure_does_not_call_generation(self):
        self.get_embedding.side_effect = chat.EmbeddingError(
            "embedding_not_configured", "Document search is not configured. Please contact an administrator.",
        )
        with self.assertLogs(chat.logger, level="ERROR"):
            result = self.request()
        self.assertEqual(result["error_code"], "embedding_not_configured")
        self.assertIn("Document search is not configured", result["message"])
        self.db.execute.assert_not_called()
        self.generate_ai_response.assert_not_called()

    def test_saved_key_configuration_failure_is_distinct_from_a_busy_provider(self):
        self.generate_ai_response.side_effect = HTTPException(503, "private-configuration-detail")
        with self.assertLogs(chat.logger, level="ERROR") as logs:
            result = self.request()
        self.assertEqual(result["error_code"], "generation_configuration_error")
        self.assertIn("not configured correctly", result["message"])
        self.assertIn("status=503", logs.output[0])
        self.assertNotIn("private-configuration-detail", str(result) + str(logs.output))

    def test_provider_failure_exposes_safe_status_details_in_chat_and_server_log(self):
        self.generate_ai_response.side_effect = chat.ProviderError("The AI provider request failed (HTTP 429).")
        with self.assertLogs(chat.logger, level="ERROR") as logs:
            result = self.request()
        self.assertEqual(result["error_code"], "generation_provider_error")
        self.assertIn("HTTP 429", logs.output[0])
        self.assertEqual(result["message"], "The AI provider request failed (HTTP 429).")
        self.save_chat_turn.assert_not_called()

    def test_chat_retries_once_when_inline_citation_has_no_verified_excerpt(self):
        invalid = json.dumps({**GROUNDED_REPLY, "source_excerpts": []})
        self.generate_ai_response.side_effect = providers.generate_ai_response
        with patch.object(providers, "_get_setting", return_value=None), patch.object(
            providers, "_provider_request", side_effect=[invalid, json.dumps(GROUNDED_REPLY)],
        ) as provider_request:
            result = self.request()
        self.assertEqual(provider_request.call_count, 2)
        self.assertEqual(result["sources"][0]["excerpts"], ["Synthetic policy"])
        self.save_chat_turn.assert_called_once()

    def test_stock_question_retries_invalid_source_ids_and_hides_persistent_errors(self):
        product = "DEMO-DCT-1L: RM49.00 per unit before tax and freight."
        stock = "DEMO-MYY: 12 available."
        self.db.execute.return_value.fetchall.return_value = [
            (f"6 November 2026\n{product}\n{stock}", "Mock stock snapshot", "Catalogue", "stock.pdf", "1", 0.1, 1, 1),
        ]
        question = chat.ChatRequest(message="Can DEMO-MYY supply six bottles of DEMO-DCT-1L and what is the total price?")
        valid = {
            **GROUNDED_REPLY,
            "answer": "Yes. 12 bottles are available. Six cost RM294 before tax and freight [S1].",
            "source_excerpts": [{"source_id": "S1", "quote": quote} for quote in (product, stock)],
        }
        invalid = {**valid, "source_ids": ["S9"]}
        self.generate_ai_response.side_effect = providers.generate_ai_response
        for second_reply in (valid, invalid):
            with self.subTest(second_reply=second_reply), patch.object(providers, "_get_setting", return_value=None), patch.object(
                providers, "_provider_request", side_effect=[json.dumps(invalid), json.dumps(second_reply)],
            ) as request:
                result = chat.chat_with_ai(question, self.db, self.user, self.response)
                self.assertEqual(request.call_count, 2)
                if second_reply == valid:
                    self.assertEqual(result["message"], valid["answer"])
                    self.assertEqual(result["sources"][0]["excerpts"], [product, stock])
                else:
                    self.assertEqual(result["message"], "Sorry, I couldn’t verify an answer to this question right now.")
                    self.assertEqual(result["sources"], [])
        self.save_chat_turn.assert_called_once()

    def test_chat_rejects_a_quote_that_is_still_unverified_after_retry(self):
        invalid = json.dumps({
            **GROUNDED_REPLY, "source_excerpts": [{"source_id": "S1", "quote": "Invented quote"}],
        })
        self.generate_ai_response.side_effect = providers.generate_ai_response
        with patch.object(providers, "_get_setting", return_value=None), patch.object(
            providers, "_provider_request", return_value=invalid,
        ) as provider_request, self.assertLogs(chat.logger, level="ERROR"):
            result = self.request()
        self.assertEqual(provider_request.call_count, 2)
        self.assertEqual(result["error_code"], "generation_missing_evidence_references")
        self.assertEqual(result["sources"], [])
        self.save_chat_turn.assert_not_called()

    def test_empty_safe_provider_error_retains_a_readable_fallback_message(self):
        self.generate_ai_response.side_effect = chat.ProviderError("")
        with self.assertLogs(chat.logger, level="ERROR"):
            result = self.request()
        self.assertEqual(result["error_code"], "generation_provider_error")
        self.assertTrue(result["message"])

    def test_missing_evidence_references_show_a_localized_unavailable_message(self):
        raw_answer = json.dumps({
            "answer": "Unverified answer", "status": "answered", "source_ids": ["S1"],
            "missing_information": [],
        })
        self.generate_ai_response.side_effect = providers.generate_ai_response
        with patch.object(providers, "_get_setting", return_value=None), patch.object(
            providers, "_provider_request", return_value=raw_answer,
        ):
            for question, message in (
                ("How many leave days?", "Sorry, I couldn’t verify an answer to this question right now."),
                ("Berapa hari cuti?", "Maaf, buat masa ini saya tidak dapat mengesahkan jawapan untuk soalan ini."),
                ("有多少天假？", "抱歉，我暂时无法核实这个问题的答案。"),
            ):
                with self.subTest(question=question), self.assertLogs(chat.logger, level="ERROR"):
                    result = chat.chat_with_ai(chat.ChatRequest(message=question), self.db, self.user, self.response)
                    self.assertEqual(result["message"], message)
                    self.assertEqual(result["sources"], [])
                    self.assertEqual(result["error_code"], "generation_missing_evidence_references")
                    self.assertEqual(self.response.status_code, 502)
        self.save_chat_turn.assert_not_called()

    def test_exhausted_503_reports_temporary_outage_with_the_numeric_status_in_logs(self):
        self.generate_ai_response.side_effect = chat.ProviderError("Safe provider failure", status_code=503)
        with self.assertLogs(chat.logger, level="ERROR") as logs:
            result = self.request()
        self.assertEqual(result["error_code"], "generation_service_unavailable")
        self.assertIn("temporarily unavailable (HTTP 503)", result["message"])
        self.assertIn("status=503", logs.output[0])
        self.save_chat_turn.assert_not_called()

    def test_timeout_is_reported_explicitly_without_saving_a_failed_answer(self):
        self.generate_ai_response.side_effect = chat.ProviderTimeoutError("Safe timeout detail")
        with self.assertLogs(chat.logger, level="ERROR"):
            result = self.request()
        self.assertEqual(result["error_code"], "generation_timeout")
        self.assertIn("took too long", result["message"])
        self.save_chat_turn.assert_not_called()

    def test_waiting_for_provider_does_not_block_other_requests(self):
        entered, release = Event(), Event()

        def slow_provider(*args):
            entered.set()
            if not release.wait(timeout=3):
                raise RuntimeError("Another request could not run while the provider was waiting")
            return json.dumps(GROUNDED_REPLY)

        self.generate_ai_response.side_effect = slow_provider
        app = FastAPI()
        app.include_router(chat.router)
        app.dependency_overrides[chat.database.get_db] = lambda: self.db
        app.dependency_overrides[chat.get_current_user] = lambda: self.user

        @app.get("/probe")
        async def probe():
            release.set()
            return {"ok": True}

        async def exercise():
            async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
                pending = asyncio.create_task(client.post("/api/chat", json={"message": "Synthetic question"}))
                try:
                    self.assertTrue(await asyncio.to_thread(entered.wait, 2))
                    self.assertEqual((await client.get("/probe")).status_code, 200)
                finally:
                    release.set()
                    response = await pending
                self.assertEqual(response.json()["message"], "Synthetic answer [S1]")

        asyncio.run(exercise())

    def test_success_returns_and_saves_only_sources_cited_in_the_answer(self):
        self.db.execute.return_value.fetchall.return_value = [
            ("Source page: 2\nSynthetic policy.\nUp to 7 unused days\ncarry forward with approval.", "Test manual", "General", "test.pdf", "1", 0.1, 1, 1),
            ("Synthetic background", "Background manual", "General", "background.txt", "2", 0.2, 2, 2),
        ]
        self.generate_ai_response.return_value = json.dumps({
            "answer": "Up to 7 days can carry forward with approval. [S1]",
            "status": "answered", "source_ids": ["S1"], "missing_information": [],
            "source_excerpts": [
                {"source_id": "S1", "quote": "Up to 7 unused days carry forward with approval."},
                {"source_id": "S1", "quote": "Up to 9 unused days carry forward with approval."},
                {"source_id": "S1", "quote": "Source page: 2"},
                {"source_id": "S2", "quote": "Synthetic background"},
            ],
        })
        result = self.request()

        prompt = self.generate_ai_response.call_args.args[1]
        self.assertEqual(prompt.source_ids, ("S1", "S2"))
        self.assertEqual(result["message"], "Up to 7 days can carry forward with approval. [S1]")
        self.assertEqual(result["session_id"], self.session_id)
        self.assertEqual([source["source_id"] for source in result["sources"]], ["S1"])
        self.assertEqual(result["sources"][0]["title"], "Test manual")
        self.assertEqual(result["sources"][0]["excerpts"], ["Up to 7 unused days carry forward with approval."])
        self.assertNotIn("error_code", result)
        self.save_chat_turn.assert_called_once_with(
            self.db, self.session_id, "Synthetic question", result["message"], result["sources"],
        )


if __name__ == "__main__":
    unittest.main()
