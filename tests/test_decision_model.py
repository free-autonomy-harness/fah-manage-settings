"""Тесты decision-клиента Nemotron (NVIDIA chat-completions): без сети, urlopen и sleep подменяются.

Проверяем контракт целиком: успешные noul/choice/score, строгую валидацию
вопроса и ответа, fail-closed без ключа, отсутствие ретраев на 401/422,
ограниченные ретраи 429 (Retry-After) и 5xx, и то, что значение ключа
никогда не попадает в текст исключений.
"""
from __future__ import annotations

import io
import json
import os
import tempfile
import unittest
import urllib.error
from pathlib import Path
from unittest import mock

from scripts import decision_model
from scripts.decision_model import DecisionModelError, decide

API_KEY = "nvidia-test-key-do-not-log-0123456789"
ENV_NAMES = (
    "NVIDIA_API_KEY",
    "HARNESS_DECISION_BASE_URL",
    "HARNESS_DECISION_MODEL",
    "HARNESS_DECISION_TIMEOUT",
    "SUBQ_BASE_URL",
    "SUBQ_SNAP_MODEL",
    "SUBQ_SNAP_TIMEOUT",
    "FAH_TEST_KEY",
)
NO_CONFIG = Path(tempfile.gettempdir()) / "fah-no-such-config.yml"


def _response(payload: object, *, fenced: bool = False) -> mock.MagicMock:
    """Ответ urlopen: chat-completions envelope с JSON-текстом модели."""
    content = json.dumps(payload)
    if fenced:
        content = "```json\n" + content + "\n```"
    return _raw_response(
        json.dumps({"choices": [{"message": {"content": content}}]}).encode("utf-8")
    )


def _raw_response(raw: bytes) -> mock.MagicMock:
    response = mock.MagicMock()
    response.__enter__.return_value = response
    response.read.return_value = raw
    return response


def _http_error(
    code: int, body: object = None, headers: dict[str, str] | None = None
) -> urllib.error.HTTPError:
    if isinstance(body, dict):
        raw = json.dumps(body).encode("utf-8")
    else:
        raw = str(body or "").encode("utf-8")
    return urllib.error.HTTPError(
        "https://integrate.api.nvidia.com/v1/chat/completions", code, "error", headers or {}, io.BytesIO(raw)
    )


def _noul_question(name: str = "gate") -> dict:
    return {"name": name, "type": "noul", "instructions": "Нужно ли действие?"}


def _noul_payload(value: float = 0.8, name: str = "gate") -> dict:
    return {
        "model": "nvidia/nemotron-3-ultra-550b-a55b",
        "answers": {name: {"type": "noul", "noul": value}},
        "usage": {"input_tokens": 12, "output_tokens": 0},
    }


class DecisionTestCase(unittest.TestCase):
    """Изоляция от реального конфига, env и сети."""

    def setUp(self) -> None:
        self._saved_env = {name: os.environ.get(name) for name in ENV_NAMES}
        for name in ENV_NAMES:
            os.environ.pop(name, None)
        os.environ["NVIDIA_API_KEY"] = API_KEY
        self.addCleanup(self._restore_env)

        config_patch = mock.patch.object(decision_model, "CONFIG_PATH", NO_CONFIG)
        config_patch.start()
        self.addCleanup(config_patch.stop)

        sleep_patch = mock.patch.object(decision_model, "_sleep")
        self.sleep = sleep_patch.start()
        self.addCleanup(sleep_patch.stop)

    def _restore_env(self) -> None:
        for name in ENV_NAMES:
            if self._saved_env[name] is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = self._saved_env[name]

    def urlopen(self, *outcomes: object) -> mock.MagicMock:
        """Подменить urllib.request.urlopen последовательностью исходов."""
        patcher = mock.patch("urllib.request.urlopen", side_effect=list(outcomes))
        fake = patcher.start()
        self.addCleanup(patcher.stop)
        return fake


class SuccessTest(DecisionTestCase):
    def test_noul_request_and_answer(self) -> None:
        fake = self.urlopen(_response(_noul_payload(0.8)))
        result = decide("текст задачи", [_noul_question()])
        self.assertEqual(result, {"gate": {"type": "noul", "noul": 0.8}})

        request = fake.call_args[0][0]
        self.assertEqual(request.full_url, "https://integrate.api.nvidia.com/v1/chat/completions")
        self.assertEqual(request.get_header("Authorization"), f"Bearer {API_KEY}")
        payload = json.loads(request.data)
        self.assertEqual(payload["model"], decision_model.DEFAULT_MODEL)
        self.assertEqual(
            [message["role"] for message in payload["messages"]],
            ["system", "user"],
        )
        self.assertIn("answers", payload["messages"][0]["content"])
        user = json.loads(payload["messages"][1]["content"])
        self.assertEqual(user["state"], "текст задачи")
        self.assertEqual(user["questions"], [_noul_question()])
        self.assertNotIn("store", payload)
        self.assertIs(payload["stream"], False)

    def test_markdown_fenced_json_is_accepted(self) -> None:
        self.urlopen(_response(_noul_payload(0.4), fenced=True))
        result = decide("s", [_noul_question()])
        self.assertEqual(result, {"gate": {"type": "noul", "noul": 0.4}})

    def test_choice_answer(self) -> None:
        question = {
            "name": "owner",
            "type": "choice",
            "instructions": "Кто владелец?",
            "criteria": ["core", "work"],
        }
        payload = {
            "answers": {
                "owner": {
                    "type": "choice",
                    "choice": "core",
                    "probabilities": {"core": 0.9, "work": 0.1},
                    "confidence": 0.9,
                }
            }
        }
        self.urlopen(_response(payload))
        result = decide({"queue": ["PR#1"]}, [question])
        self.assertEqual(result["owner"]["choice"], "core")
        self.assertEqual(result["owner"]["confidence"], 0.9)

    def test_choice_options_as_objects(self) -> None:
        question = {
            "name": "owner",
            "type": "choice",
            "criteria": [
                {"name": "core", "description": None},
                {"name": "work", "description": "агент"},
            ],
        }
        payload = {
            "answers": {
                "owner": {
                    "type": "choice",
                    "choice": "work",
                    "probabilities": {"core": 0.2, "work": 0.8},
                    "confidence": 0.8,
                }
            }
        }
        self.urlopen(_response(payload))
        self.assertEqual(decide("s", [question])["owner"]["choice"], "work")

    def test_score_answer(self) -> None:
        question = {
            "name": "urgency",
            "type": "score",
            "criteria": {"0": "низкая", "1": "средняя", "2": "высокая"},
        }
        payload = {
            "answers": {
                "urgency": {
                    "type": "score",
                    "score": 1.5,
                    "legend": {"0": "низкая", "1": "средняя", "2": "высокая"},
                    "probabilities": {"0": 0.1, "1": 0.4, "2": 0.5},
                    "confidence": 0.8,
                }
            }
        }
        self.urlopen(_response(payload))
        result = decide("s", [question])
        self.assertEqual(result["urgency"]["score"], 1.5)
        self.assertEqual(result["urgency"]["legend"]["2"], "высокая")

    def test_multiple_questions_answered_by_name(self) -> None:
        questions = [
            _noul_question("first"),
            _noul_question("second"),
        ]
        payload = {
            "answers": {
                "first": {"type": "noul", "noul": 0.1},
                "second": {"type": "noul", "noul": 0.9},
            }
        }
        self.urlopen(_response(payload))
        result = decide("s", questions)
        self.assertEqual(set(result), {"first", "second"})
        self.assertEqual(result["second"]["noul"], 0.9)


class ConfigTest(DecisionTestCase):
    def _write_config(self, text: str) -> Path:
        directory = tempfile.mkdtemp(prefix="fah-config-")
        path = Path(directory) / "fah.config.yml"
        path.write_text(text, encoding="utf-8")
        self.addCleanup(lambda: path.unlink(missing_ok=True))
        return path

    def test_alias_from_config_file(self) -> None:
        path = self._write_config(
            "models:\n"
            "  snap:\n"
            "    provider: nvidia\n"
            "    base_url: https://example.test/v1\n"
            "    key_env: FAH_TEST_KEY\n"
            "    model: test-snap-model\n"
            "    timeout: 5\n"
            "    queue: service\n"
        )
        os.environ["FAH_TEST_KEY"] = API_KEY
        with mock.patch.object(decision_model, "CONFIG_PATH", path):
            fake = self.urlopen(_response(_noul_payload()))
            decide("s", [_noul_question()])
        request = fake.call_args[0][0]
        self.assertEqual(request.full_url, "https://example.test/v1/chat/completions")
        payload = json.loads(request.data)
        self.assertEqual(payload["model"], "test-snap-model")
        self.assertLessEqual(fake.call_args.kwargs["timeout"], 5.0)

    def test_unknown_alias_falls_back_to_env(self) -> None:
        path = self._write_config("models:\n  other:\n    key_env: FAH_TEST_KEY\n")
        with mock.patch.object(decision_model, "CONFIG_PATH", path):
            fake = self.urlopen(_response(_noul_payload()))
            decide("s", [_noul_question()])
        self.assertEqual(
            json.loads(fake.call_args[0][0].data)["model"],
            decision_model.DEFAULT_MODEL,
        )

    def test_env_overrides_defaults(self) -> None:
        os.environ["HARNESS_DECISION_BASE_URL"] = "https://env.test/v1/"
        os.environ["HARNESS_DECISION_MODEL"] = "env-snap-model"
        fake = self.urlopen(_response(_noul_payload()))
        decide("s", [_noul_question()])
        request = fake.call_args[0][0]
        self.assertEqual(request.full_url, "https://env.test/v1/chat/completions")
        self.assertEqual(json.loads(request.data)["model"], "env-snap-model")

    def test_timeout_from_env_numeric_string(self) -> None:
        os.environ["HARNESS_DECISION_TIMEOUT"] = "60"
        self.assertEqual(decision_model.resolve_config()["timeout"], 60.0)
        os.environ["HARNESS_DECISION_TIMEOUT"] = " 2.5 "
        self.assertEqual(decision_model.resolve_config()["timeout"], 2.5)

    def test_timeout_from_env_rejects_invalid_values(self) -> None:
        for raw in ("abc", "-5", "0", " ", "nan", "inf"):
            with self.subTest(raw=raw):
                os.environ["HARNESS_DECISION_TIMEOUT"] = raw
                with self.assertRaisesRegex(DecisionModelError, "timeout"):
                    decision_model.resolve_config()

    def test_config_values_win_over_env(self) -> None:
        path = self._write_config(
            "models:\n"
            "  snap:\n"
            "    base_url: https://config.test/v1\n"
            "    model: config-model\n"
            "    timeout: 5\n"
        )
        os.environ["HARNESS_DECISION_BASE_URL"] = "https://env.test/v1"
        os.environ["HARNESS_DECISION_MODEL"] = "env-model"
        os.environ["HARNESS_DECISION_TIMEOUT"] = "60"
        with mock.patch.object(decision_model, "CONFIG_PATH", path):
            config = decision_model.resolve_config()
        self.assertEqual(config["base_url"], "https://config.test/v1")
        self.assertEqual(config["model"], "config-model")
        self.assertEqual(config["timeout"], 5.0)

    def test_invalid_yaml_fails_closed(self) -> None:
        path = self._write_config("models: [unclosed\n")
        with mock.patch.object(decision_model, "CONFIG_PATH", path):
            with self.assertRaisesRegex(DecisionModelError, "invalid YAML"):
                decide("s", [_noul_question()])

    def test_unsupported_provider_fails_closed(self) -> None:
        path = self._write_config("models:\n  snap:\n    provider: other\n")
        with mock.patch.object(decision_model, "CONFIG_PATH", path):
            with self.assertRaisesRegex(DecisionModelError, "provider"):
                decide("s", [_noul_question()])

    def test_resolve_config_never_returns_key(self) -> None:
        config = decision_model.resolve_config()
        self.assertNotIn("key", config)
        self.assertEqual(config["key_env"], "NVIDIA_API_KEY")
        self.assertEqual(config["queue"], "")

    def test_deprecated_subq_env_falls_back_with_warning(self) -> None:
        decision_model._WARNED_ENV.clear()
        os.environ["SUBQ_BASE_URL"] = "https://legacy.test/v1"
        os.environ["SUBQ_SNAP_MODEL"] = "legacy-model"
        os.environ["SUBQ_SNAP_TIMEOUT"] = "7"
        stderr = io.StringIO()
        with mock.patch("sys.stderr", stderr):
            config = decision_model.resolve_config()
        self.assertEqual(config["base_url"], "https://legacy.test/v1")
        self.assertEqual(config["model"], "legacy-model")
        self.assertEqual(config["timeout"], 7.0)
        text = stderr.getvalue()
        self.assertIn("SUBQ_SNAP_MODEL is deprecated", text)
        self.assertIn("HARNESS_DECISION_MODEL", text)
        self.assertNotIn("legacy-model", text)

    def test_new_env_wins_over_deprecated(self) -> None:
        decision_model._WARNED_ENV.clear()
        os.environ["SUBQ_SNAP_MODEL"] = "legacy-model"
        os.environ["HARNESS_DECISION_MODEL"] = "new-model"
        stderr = io.StringIO()
        with mock.patch("sys.stderr", stderr):
            config = decision_model.resolve_config()
        self.assertEqual(config["model"], "new-model")
        self.assertNotIn("deprecated", stderr.getvalue())


class FailClosedTest(DecisionTestCase):
    def test_missing_key_fails_before_http(self) -> None:
        os.environ.pop("NVIDIA_API_KEY", None)
        fake = self.urlopen(AssertionError("no network expected"))
        with self.assertRaisesRegex(DecisionModelError, "NVIDIA_API_KEY"):
            decide("s", [_noul_question()])
        fake.assert_not_called()

    def test_401_is_not_retried(self) -> None:
        fake = self.urlopen(
            _http_error(
                401,
                {"detail": {"error_type": "authentication_error", "message": "bad key"}},
            )
        )
        with self.assertRaisesRegex(DecisionModelError, "401"):
            decide("s", [_noul_question()])
        self.assertEqual(fake.call_count, 1)
        self.sleep.assert_not_called()

    def test_422_is_not_retried(self) -> None:
        fake = self.urlopen(
            _http_error(
                422,
                {"detail": {"error_type": "validation_error", "message": "bad request"}},
            )
        )
        with self.assertRaisesRegex(DecisionModelError, "422"):
            decide("s", [_noul_question()])
        self.assertEqual(fake.call_count, 1)
        self.sleep.assert_not_called()

    def test_400_is_not_retried(self) -> None:
        fake = self.urlopen(_http_error(400, {"detail": "too long"}))
        with self.assertRaisesRegex(DecisionModelError, "400"):
            decide("s", [_noul_question()])
        self.assertEqual(fake.call_count, 1)

    def test_402_403_413_are_not_retried(self) -> None:
        for code in (402, 403, 413):
            with self.subTest(code=code):
                fake = self.urlopen(
                    _http_error(code, {"detail": {"error_type": "client_error"}})
                )
                with self.assertRaisesRegex(DecisionModelError, str(code)):
                    decide("s", [_noul_question()])
                self.assertEqual(fake.call_count, 1)
                self.sleep.assert_not_called()

    def test_broken_json_response(self) -> None:
        self.urlopen(_raw_response(b"{not json"))
        with self.assertRaisesRegex(DecisionModelError, "invalid JSON"):
            decide("s", [_noul_question()])

    def test_empty_body(self) -> None:
        self.urlopen(_raw_response(b""))
        with self.assertRaisesRegex(DecisionModelError, "empty body"):
            decide("s", [_noul_question()])

    def test_chat_envelope_without_choices(self) -> None:
        self.urlopen(_raw_response(json.dumps({"choices": []}).encode()))
        with self.assertRaisesRegex(DecisionModelError, "no choices"):
            decide("s", [_noul_question()])

    def test_chat_envelope_empty_content(self) -> None:
        body = {"choices": [{"message": {"content": "   "}}]}
        self.urlopen(_raw_response(json.dumps(body).encode()))
        with self.assertRaisesRegex(DecisionModelError, "empty answer"):
            decide("s", [_noul_question()])

    def test_chat_envelope_non_object_json(self) -> None:
        body = {"choices": [{"message": {"content": "[1, 2]"}}]}
        self.urlopen(_raw_response(json.dumps(body).encode()))
        with self.assertRaisesRegex(DecisionModelError, "JSON object"):
            decide("s", [_noul_question()])

    def test_chat_envelope_invalid_json(self) -> None:
        body = {"choices": [{"message": {"content": "not json"}}]}
        self.urlopen(_raw_response(json.dumps(body).encode()))
        with self.assertRaisesRegex(DecisionModelError, "not valid JSON"):
            decide("s", [_noul_question()])

    def test_truncated_answer_fails_closed(self) -> None:
        body = {
            "choices": [
                {
                    "finish_reason": "length",
                    "message": {"content": '{"answers": {}}'},
                }
            ]
        }
        self.urlopen(_raw_response(json.dumps(body).encode()))
        with self.assertRaisesRegex(DecisionModelError, "truncated"):
            decide("s", [_noul_question()])

    def test_response_without_answers(self) -> None:
        self.urlopen(_response({"model": "nvidia/nemotron-3-ultra-550b-a55b"}))
        with self.assertRaisesRegex(DecisionModelError, "answers"):
            decide("s", [_noul_question()])

    def test_response_with_extra_top_level_fields(self) -> None:
        payload = _noul_payload()
        payload["free_text"] = "не по контракту"
        self.urlopen(_response(payload))
        with self.assertRaisesRegex(DecisionModelError, "unexpected fields"):
            decide("s", [_noul_question()])

    def test_answer_for_unknown_question(self) -> None:
        self.urlopen(_response({"answers": {"ghost": {"type": "noul", "noul": 0.5}}}))
        with self.assertRaisesRegex(DecisionModelError, "unknown questions"):
            decide("s", [_noul_question()])

    def test_missing_answer(self) -> None:
        self.urlopen(_response({"answers": {}}))
        with self.assertRaisesRegex(DecisionModelError, "misses answers"):
            decide("s", [_noul_question()])

    def test_answer_with_wrong_type(self) -> None:
        payload = {"answers": {"gate": {"type": "choice", "choice": "x"}}}
        self.urlopen(_response(payload))
        with self.assertRaisesRegex(DecisionModelError, "expected 'noul'"):
            decide("s", [_noul_question()])

    def test_answer_with_extra_field(self) -> None:
        payload = {"answers": {"gate": {"type": "noul", "noul": 0.5, "text": "hi"}}}
        self.urlopen(_response(payload))
        with self.assertRaisesRegex(DecisionModelError, "unsupported fields"):
            decide("s", [_noul_question()])

    def test_noul_out_of_range(self) -> None:
        self.urlopen(_response(_noul_payload(1.5)))
        with self.assertRaisesRegex(DecisionModelError, "0..1"):
            decide("s", [_noul_question()])

    def test_probabilities_must_sum_to_one(self) -> None:
        question = {"name": "owner", "type": "choice", "criteria": ["a", "b"]}
        payload = {
            "answers": {
                "owner": {
                    "type": "choice",
                    "choice": "a",
                    "probabilities": {"a": 0.5, "b": 0.2},
                    "confidence": 0.5,
                }
            }
        }
        self.urlopen(_response(payload))
        with self.assertRaisesRegex(DecisionModelError, "expected ~1"):
            decide("s", [question])

    def test_choice_with_foreign_value(self) -> None:
        question = {"name": "owner", "type": "choice", "criteria": ["a", "b"]}
        payload = {
            "answers": {
                "owner": {
                    "type": "choice",
                    "choice": "c",
                    "probabilities": {"a": 1.0, "b": 0.0},
                    "confidence": 1.0,
                }
            }
        }
        self.urlopen(_response(payload))
        with self.assertRaisesRegex(DecisionModelError, "not one of the options"):
            decide("s", [question])

    def test_choice_probabilities_must_cover_options(self) -> None:
        question = {"name": "owner", "type": "choice", "criteria": ["a", "b"]}
        payload = {
            "answers": {
                "owner": {
                    "type": "choice",
                    "choice": "a",
                    "probabilities": {"a": 1.0},
                    "confidence": 1.0,
                }
            }
        }
        self.urlopen(_response(payload))
        with self.assertRaisesRegex(DecisionModelError, "exactly the options"):
            decide("s", [question])

    def test_score_out_of_range(self) -> None:
        question = {"name": "u", "type": "score", "criteria": ["low", "high"]}
        payload = {
            "answers": {
                "u": {
                    "type": "score",
                    "score": 2.5,
                    "probabilities": {"0": 0.5, "1": 0.5},
                    "confidence": 0.5,
                }
            }
        }
        self.urlopen(_response(payload))
        with self.assertRaisesRegex(DecisionModelError, "score must be within"):
            decide("s", [question])

    def test_score_probabilities_must_match_levels(self) -> None:
        question = {"name": "u", "type": "score", "criteria": ["low", "mid", "high"]}
        payload = {
            "answers": {
                "u": {
                    "type": "score",
                    "score": 1,
                    "probabilities": {"0": 0.5, "1": 0.5},
                    "confidence": 0.5,
                }
            }
        }
        self.urlopen(_response(payload))
        with self.assertRaisesRegex(DecisionModelError, "one entry per level"):
            decide("s", [question])


class QuestionValidationTest(DecisionTestCase):
    def test_name_longer_than_100_is_rejected(self) -> None:
        fake = self.urlopen(AssertionError("no network expected"))
        with self.assertRaisesRegex(DecisionModelError, "100"):
            decide("s", [{"name": "x" * 101, "type": "noul"}])
        fake.assert_not_called()

    def test_more_than_256_questions_is_rejected(self) -> None:
        questions = [{"name": f"q{i}", "type": "noul"} for i in range(257)]
        fake = self.urlopen(AssertionError("no network expected"))
        with self.assertRaisesRegex(DecisionModelError, "1..256"):
            decide("s", questions)
        fake.assert_not_called()

    def test_no_questions_is_rejected(self) -> None:
        with self.assertRaisesRegex(DecisionModelError, "1..256"):
            decide("s", [])

    def test_unknown_type_is_rejected(self) -> None:
        with self.assertRaisesRegex(DecisionModelError, "type must be one of"):
            decide("s", [{"name": "q", "type": "text"}])

    def test_duplicate_names_are_rejected(self) -> None:
        questions = [_noul_question("same"), _noul_question("same")]
        with self.assertRaisesRegex(DecisionModelError, "duplicated"):
            decide("s", questions)

    def test_choice_needs_criteria(self) -> None:
        with self.assertRaisesRegex(DecisionModelError, "choice criteria"):
            decide("s", [{"name": "q", "type": "choice"}])

    def test_choice_needs_two_options(self) -> None:
        with self.assertRaisesRegex(DecisionModelError, "2..2500"):
            decide("s", [{"name": "q", "type": "choice", "criteria": ["only"]}])

    def test_score_needs_two_levels(self) -> None:
        with self.assertRaisesRegex(DecisionModelError, "2..10"):
            decide("s", [{"name": "q", "type": "score", "criteria": ["one"]}])

    def test_state_must_be_text_object_or_array(self) -> None:
        with self.assertRaisesRegex(DecisionModelError, "state must be"):
            decide(42, [_noul_question()])

    def test_question_extra_field_is_rejected(self) -> None:
        with self.assertRaisesRegex(DecisionModelError, "unsupported fields"):
            decide("s", [{"name": "q", "type": "noul", "free": "form"}])


class RetryTest(DecisionTestCase):
    def test_429_with_retry_after_retries_once(self) -> None:
        fake = self.urlopen(
            _http_error(
                429,
                {"detail": {"error_type": "rate_limit_error", "message": "slow down"}},
                {"Retry-After": "1"},
            ),
            _response(_noul_payload()),
        )
        result = decide("s", [_noul_question()])
        self.assertEqual(result["gate"]["noul"], 0.8)
        self.assertEqual(fake.call_count, 2)
        self.sleep.assert_called_once_with(1.0)

    def test_429_with_retry_after_http_date(self) -> None:
        from datetime import datetime, timedelta, timezone
        from email.utils import format_datetime

        moment = datetime.now(timezone.utc) + timedelta(seconds=30)
        fake = self.urlopen(
            _http_error(
                429,
                {"detail": "slow down"},
                {"Retry-After": format_datetime(moment, usegmt=True)},
            ),
            _response(_noul_payload()),
        )
        decide("s", [_noul_question()])
        self.assertEqual(fake.call_count, 2)
        wait = self.sleep.call_args[0][0]
        self.assertTrue(25.0 <= wait <= 30.0, wait)

    def test_5xx_retries_are_bounded(self) -> None:
        errors = [_http_error(500, {"detail": "boom"}) for _ in range(10)]
        fake = self.urlopen(*errors)
        with self.assertRaisesRegex(DecisionModelError, "500"):
            decide("s", [_noul_question()])
        self.assertEqual(fake.call_count, decision_model.MAX_ATTEMPTS)
        self.assertEqual(self.sleep.call_count, decision_model.MAX_ATTEMPTS - 1)

    def test_529_is_retried(self) -> None:
        fake = self.urlopen(
            _http_error(529, {"detail": {"error_type": "overloaded_error"}}),
            _response(_noul_payload()),
        )
        decide("s", [_noul_question()])
        self.assertEqual(fake.call_count, 2)

    def test_retry_backoff_is_bounded_by_timeout(self) -> None:
        fake = self.urlopen(_http_error(503, {"detail": "busy"}))
        with self.assertRaisesRegex(DecisionModelError, "503"):
            decide("s", [_noul_question()], timeout=0.5)
        self.assertEqual(fake.call_count, 1)
        self.sleep.assert_not_called()

    def test_network_error_retries_are_bounded(self) -> None:
        errors = [urllib.error.URLError("connection refused") for _ in range(10)]
        fake = self.urlopen(*errors)
        with self.assertRaisesRegex(DecisionModelError, "unavailable"):
            decide("s", [_noul_question()])
        self.assertEqual(fake.call_count, decision_model.MAX_ATTEMPTS)


class SecretLeakTest(DecisionTestCase):
    def test_key_never_appears_in_http_error(self) -> None:
        body = {
            "detail": {
                "error_type": "authentication_error",
                "message": f"invalid api key {API_KEY}",
            }
        }
        self.urlopen(_http_error(401, body))
        with self.assertRaises(DecisionModelError) as caught:
            decide("s", [_noul_question()])
        self.assertNotIn(API_KEY, str(caught.exception))
        self.assertIn("***", str(caught.exception))

    def test_key_never_appears_in_retried_error(self) -> None:
        body = {"detail": {"error_type": "server_error", "message": f"echo {API_KEY}"}}
        errors = [_http_error(500, body) for _ in range(10)]
        self.urlopen(*errors)
        with self.assertRaises(DecisionModelError) as caught:
            decide("s", [_noul_question()])
        self.assertNotIn(API_KEY, str(caught.exception))


class BoundedReadTest(DecisionTestCase):
    """fah.config.yml и ответ провайдера ограничены по размеру."""

    def _write_config(self, text: str) -> Path:
        directory = tempfile.mkdtemp(prefix="fah-config-")
        path = Path(directory) / "fah.config.yml"
        path.write_text(text, encoding="utf-8")
        self.addCleanup(lambda: path.unlink(missing_ok=True))
        return path

    def test_oversized_config_fails_closed(self) -> None:
        path = self._write_config(
            "models: {}\nx: " + "a" * (decision_model.hc.MAX_FILE_BYTES + 1)
        )
        with mock.patch.object(decision_model, "CONFIG_PATH", path):
            with self.assertRaisesRegex(DecisionModelError, "cannot read fah.config.yml"):
                decision_model.resolve_config()

    def test_at_limit_config_is_identical(self) -> None:
        body = "models:\n  snap:\n    model: at-limit\n# "
        pad = decision_model.hc.MAX_FILE_BYTES - len(body.encode()) - 1
        text = body + "x" * pad + "\n"
        self.assertEqual(len(text.encode()), decision_model.hc.MAX_FILE_BYTES)
        path = self._write_config(text)
        with mock.patch.object(decision_model, "CONFIG_PATH", path):
            self.assertEqual(decision_model.resolve_config()["model"], "at-limit")

    def test_oversized_response_fails_closed(self) -> None:
        fake = self.urlopen(
            _raw_response(b"{" + b" " * decision_model.MAX_RESPONSE_BYTES)
        )
        with self.assertRaisesRegex(DecisionModelError, "too large"):
            decide("s", [_noul_question()])
        self.assertEqual(fake.call_count, 1)

    def test_error_body_read_is_capped(self) -> None:
        raw = b"x" * (decision_model.MAX_RESPONSE_BYTES + 10)
        error = urllib.error.HTTPError(
            "https://example.test", 400, "bad", {}, io.BytesIO(raw)
        )
        self.urlopen(error)
        with self.assertRaises(DecisionModelError) as caught:
            decide("s", [_noul_question()])
        self.assertLessEqual(
            len(str(caught.exception)), decision_model.MAX_RESPONSE_BYTES + 300
        )


if __name__ == "__main__":
    unittest.main()
