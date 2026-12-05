import base64
import io
import json
import tempfile
import threading
import unittest
import urllib.error
from pathlib import Path
from unittest.mock import patch

import quiz_helper


ONE_PIXEL_PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+/lXcAAAAASUVORK5CYII="
)


class FakeResponse:
    def __init__(self, data):
        self.data = data

    def __enter__(self):
        return self

    def __exit__(self, *_):
        return None

    def read(self):
        return json.dumps(self.data, ensure_ascii=False).encode()


def model_response(text):
    return FakeResponse({"output": [{"type": "message", "content": [
        {"type": "output_text", "text": text}
    ]}]})


class QuizHelperTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory(dir=Path.cwd())
        self.addCleanup(self.directory.cleanup)
        self.screenshot = Path(self.directory.name) / "question.png"
        self.screenshot.write_bytes(ONE_PIXEL_PNG)

    def test_deepseek_vision_search_and_quick_answer(self):
        calls = []

        def fake_urlopen(request, timeout):
            calls.append(request.full_url)
            self.assertEqual(request.get_header("Authorization"), "Bearer test-key")
            self.assertGreater(timeout, 0)
            payload = json.loads(request.data)
            if len(calls) == 1:
                self.assertEqual(request.full_url, quiz_helper.API_URL)
                self.assertEqual(payload["model"], "deepseek-flash")
                self.assertEqual(payload["reasoning"]["effort"], "none")
                self.assertEqual(payload["text"]["format"]["type"], "json_object")
                image = payload["input"][0]["content"][1]
                self.assertTrue(image["image_url"].startswith("data:image/png;base64,"))
                return model_response(json.dumps({
                    "question": "功亏___篑", "options": ["二", "一", "三"],
                    "search_query": "功亏 篑 成语 填空",
                }, ensure_ascii=False))
            if len(calls) == 2:
                self.assertEqual(request.full_url, quiz_helper.SEARCH_URL)
                self.assertEqual(payload["query"], "功亏 篑 成语 填空")
                return FakeResponse({"results": [{"title": "成语解释", "snippet": "功亏一篑", "url": "https://example.org/idiom"}]})
            self.assertEqual(request.full_url, quiz_helper.API_URL)
            self.assertEqual(payload["text"]["format"]["type"], "json_object")
            self.assertIn("功亏一篑", payload["input"][0]["content"][0]["text"])
            return model_response("2")

        with patch("quiz_helper.urllib.request.urlopen", side_effect=fake_urlopen):
            answer = quiz_helper.analyze_image(self.screenshot, api_key="test-key", quick=True, timeout=7)
        self.assertEqual(answer.answer_text, "一")
        self.assertEqual(answer.answer_index, 2)
        self.assertEqual(answer.question, "功亏___篑")
        self.assertEqual(calls, [quiz_helper.API_URL, quiz_helper.SEARCH_URL, quiz_helper.API_URL])

    def test_rejects_missing_key_before_network(self):
        with self.assertRaisesRegex(ValueError, "DeepSeek API 密钥"):
            quiz_helper.analyze_image(self.screenshot, api_key="")

    def test_no_search_results_returns_no_answer(self):
        responses = [
            model_response('{"question":"功亏___篑","options":["二","一","三"],"search_query":"功亏篑"}'),
            FakeResponse({"results": []}),
        ]
        with patch("quiz_helper.urllib.request.urlopen", side_effect=responses) as urlopen:
            answer = quiz_helper.analyze_image(self.screenshot, api_key="test-key", quick=True)
        self.assertEqual(answer.answer_text, "未搜到有效结果")
        self.assertEqual(answer.failure_reason, "no_search_results")
        self.assertEqual(urlopen.call_count, 2)

    def test_unreadable_question_skips_search(self):
        with patch("quiz_helper.urllib.request.urlopen", return_value=model_response(
            '{"question":"","options":[],"search_query":""}'
        )) as urlopen:
            answer = quiz_helper.analyze_image(self.screenshot, api_key="test-key", quick=True)
        self.assertEqual(answer.answer_text, "题目未识清")
        self.assertEqual(answer.failure_reason, "unreadable_question")
        self.assertEqual(urlopen.call_count, 1)

    def test_duplicate_question_does_not_search_again(self):
        responses = [
            model_response('{"question":"功亏___篑","options":["二","一","三"],"search_query":"功亏篑"}'),
            FakeResponse({"results": [{"title": "成语", "snippet": "功亏一篑"}]}),
            model_response("2"),
            model_response('{"question":"功亏 ___ 篑","options":["二","一","三"],"search_query":"功亏篑"}'),
        ]
        seen = set()
        with patch("quiz_helper.urllib.request.urlopen", side_effect=responses) as urlopen:
            first = quiz_helper.analyze_image(self.screenshot, api_key="test-key", quick=True,
                                              seen_questions=seen)
            second = quiz_helper.analyze_image(self.screenshot, api_key="test-key", quick=True,
                                               seen_questions=seen)
        self.assertEqual(first.answer_text, "一")
        self.assertTrue(second.duplicate)
        self.assertEqual(urlopen.call_count, 4)

    def test_timed_out_decision_leaves_question_retryable(self):
        question = '{"question":"功亏___篑","options":["二","一","三"],"search_query":"功亏篑"}'
        evidence = {"results": [{"title": "成语", "snippet": "功亏一篑"}]}
        responses = [model_response(question), FakeResponse(evidence),
                     urllib.error.URLError(TimeoutError("test network timeout")),
                     model_response(question), FakeResponse(evidence), model_response("2")]
        seen = set()
        with patch("quiz_helper.urllib.request.urlopen", side_effect=responses) as urlopen:
            with self.assertRaises(quiz_helper.ApiTimeoutError) as raised:
                quiz_helper.analyze_image(self.screenshot, api_key="test-key", quick=True,
                                          seen_questions=seen)
            self.assertEqual(raised.exception.stage, "decision")
            self.assertEqual(seen, set())
            retry = quiz_helper.analyze_image(self.screenshot, api_key="test-key", quick=True,
                                              seen_questions=seen)
        self.assertEqual(retry.answer_text, "一")
        self.assertFalse(retry.duplicate)
        self.assertEqual(len(seen), 1)
        self.assertEqual(urlopen.call_count, 6)

    def test_forced_retry_bypasses_completed_question(self):
        seen = {quiz_helper.question_key("功亏___篑", ("二", "一", "三"))}
        responses = [
            model_response('{"question":"功亏___篑","options":["二","一","三"]}'),
            FakeResponse({"results": [{"title": "成语", "snippet": "功亏一篑"}]}),
            model_response("2"),
        ]
        with patch("quiz_helper.urllib.request.urlopen", side_effect=responses) as urlopen:
            answer = quiz_helper.analyze_image(self.screenshot, api_key="test-key", quick=True,
                                               seen_questions=seen, bypass_duplicate=True)
        self.assertEqual(answer.answer_text, "一")
        self.assertEqual(urlopen.call_count, 3)

    def test_late_vision_response_does_not_start_search(self):
        clock = [0.0]

        def late_question(*_args):
            clock[0] = 9.0
            return {"question": "功亏___篑", "options": ["二", "一", "三"]}

        seen = set()
        with patch("quiz_helper.time.monotonic", side_effect=lambda: clock[0]), \
             patch("quiz_helper._read_question", side_effect=late_question), \
             patch("quiz_helper._search_evidence") as search:
            with self.assertRaises(quiz_helper.ApiTimeoutError) as raised:
                quiz_helper.analyze_image(self.screenshot, api_key="test-key", quick=True,
                                          timeout=8, seen_questions=seen)
        self.assertEqual(raised.exception.stage, "vision")
        search.assert_not_called()
        self.assertEqual(seen, set())

    def test_cancelled_vision_does_not_start_search(self):
        cancelled = threading.Event()

        def cancelled_question(*_args):
            cancelled.set()
            return {"question": "功亏___篑", "options": ["二", "一", "三"]}

        seen = set()
        with patch("quiz_helper._read_question", side_effect=cancelled_question), \
             patch("quiz_helper._search_evidence") as search:
            with self.assertRaises(quiz_helper.AnalysisCancelled):
                quiz_helper.analyze_image(self.screenshot, api_key="test-key", quick=True,
                                          seen_questions=seen, cancel_event=cancelled)
        search.assert_not_called()
        self.assertEqual(seen, set())

    def test_cancel_before_analysis_skips_network(self):
        cancelled = threading.Event()
        cancelled.set()
        with patch("quiz_helper.urllib.request.urlopen") as urlopen:
            with self.assertRaises(quiz_helper.AnalysisCancelled):
                quiz_helper.analyze_image(self.screenshot, api_key="test-key", cancel_event=cancelled)
        urlopen.assert_not_called()

    def test_http_failure_log_has_stage_status_but_no_secret(self):
        responses = [
            model_response('{"question":"功亏___篑","options":["二","一","三"]}'),
            urllib.error.HTTPError(quiz_helper.SEARCH_URL, 429, "secret-response-body", {},
                                   io.BytesIO(b'{"error":{"message":"secret-response-body"}}')),
        ]
        seen = set()
        with patch("quiz_helper.urllib.request.urlopen", side_effect=responses), \
             self.assertLogs("weread_quiz", level="INFO") as logs:
            with self.assertRaises(quiz_helper.ApiRequestError) as raised:
                quiz_helper.analyze_image(self.screenshot, api_key="test-key", quick=True,
                                          seen_questions=seen, request_id="session-7")
        self.assertEqual(raised.exception.stage, "search")
        self.assertEqual(raised.exception.status, 429)
        self.assertEqual(seen, set())
        logged = "\n".join(logs.output)
        self.assertIn("stage=search", logged)
        self.assertIn("http_status=429", logged)
        self.assertIn("job=session-7", logged)
        self.assertNotIn("secret-response-body", logged)
        self.assertNotIn("test-key", logged)

    def test_insufficient_budget_after_search_skips_decision(self):
        clock = [0.0]

        def slow_search(*_args):
            clock[0] = 7.8
            return [{"title": "成语", "snippet": "功亏一篑"}]

        seen = set()
        with patch("quiz_helper.time.monotonic", side_effect=lambda: clock[0]), \
             patch("quiz_helper._read_question", return_value={
                 "question": "功亏___篑", "options": ["二", "一", "三"]}), \
             patch("quiz_helper._search_evidence", side_effect=slow_search), \
             patch("quiz_helper._post_json") as post:
            with self.assertRaises(quiz_helper.ApiTimeoutError) as raised:
                quiz_helper.analyze_image(self.screenshot, api_key="test-key", quick=True,
                                          timeout=8, seen_questions=seen)
        self.assertEqual(raised.exception.stage, "decision")
        self.assertEqual(seen, set())
        post.assert_not_called()

    def test_rejects_empty_model_response(self):
        with self.assertRaisesRegex(RuntimeError, "没有返回"):
            quiz_helper.extract_text({"output": []})

    def test_rejects_non_flash_model_with_image(self):
        with self.assertRaisesRegex(ValueError, "deepseek-flash"):
            quiz_helper.analyze_image(self.screenshot, api_key="test-key", model="deepseek-v4-pro")

    def test_parses_only_unambiguous_answer_formats(self):
        for output in ['{"answer_index":2}', '2', '第2项', '答案：2', '建议：第2个选项',
                       '２', '```json\n{"answer_index":2}\n```', '2。']:
            with self.subTest(output=output):
                index, reason, _ = quiz_helper._parse_quick_answer(output, 3)
                self.assertEqual((index, reason), (2, ""))
        for output in ['0', '{"answer_index":0}', '证据不足']:
            with self.subTest(output=output):
                self.assertEqual(quiz_helper._parse_quick_answer(output, 3)[1], "model_abstained")
        for output in ['4', '{"answer_index":9}', '-1']:
            with self.subTest(output=output):
                self.assertEqual(quiz_helper._parse_quick_answer(output, 3)[1], "out_of_range")
        for output in ['第2项或第3项', '不是2，应该是3', '2.0', 'true', '{"answer_index":true}',
                       '{"answer_index":"2"}', '{"answer_index":2,"alternative":3}', '答案是2026年', '']:
            with self.subTest(output=output):
                self.assertEqual(quiz_helper._parse_quick_answer(output, 3)[1], "invalid_format")

    def test_distinguishes_decision_failures_without_logging_raw_response(self):
        for output, label, reason in [
            ('{"answer_index":0}', '证据不足', 'model_abstained'),
            ('secret-response test-key', '答案解析失败', 'invalid_format'),
            ('{"answer_index":4}', '答案序号越界', 'out_of_range'),
        ]:
            with self.subTest(reason=reason):
                responses = [model_response('{"question":"题目","options":["甲","乙","丙"]}'),
                             FakeResponse({"results":[{"snippet":"相关摘要"}]}), model_response(output)]
                seen = set()
                with patch('quiz_helper.urllib.request.urlopen', side_effect=responses), \
                     self.assertLogs('weread_quiz', level='INFO') as logs:
                    result = quiz_helper.analyze_image(self.screenshot, api_key='test-key', quick=True,
                                                       seen_questions=seen, request_id='case-1')
                self.assertEqual((result.answer_text, result.failure_reason), (label, reason))
                self.assertIsNone(result.answer_index)
                self.assertEqual(bool(seen), reason == 'model_abstained')
                logged = '\n'.join(logs.output)
                self.assertIn('job=case-1', logged)
                self.assertIn('reason=' + reason, logged)
                self.assertNotIn('secret-response', logged)
                self.assertNotIn('test-key', logged)

    def test_labelled_answer_maps_to_actual_option_text(self):
        responses = [model_response('{"question":"水果","options":["苹果","橘子"]}'),
                     FakeResponse({"results":[{"snippet":"相关摘要"}]}), model_response('第2项')]
        with patch('quiz_helper.urllib.request.urlopen', side_effect=responses):
            result = quiz_helper.analyze_image(self.screenshot, api_key='test-key', quick=True)
        self.assertEqual((result.answer_index, result.answer_text, result.failure_reason), (2, '橘子', ''))


if __name__ == "__main__":
    unittest.main()
