import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from desktop_capture import WindowFrame
from quiz_helper import QuizResult, question_key
from quiz_monitor import QuizMonitor


def frame(value):
    return WindowFrame(b"", 200, 200, bytes([0, value]) * 64)


class MonitorTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory(dir=Path.cwd())
        self.addCleanup(self.directory.cleanup)
        self.events = []

    def save(self, _frame):
        with tempfile.NamedTemporaryFile(dir=self.directory.name, delete=False) as image:
            image.write(b"test")
            return Path(image.name)

    def engine(self, analyze, **kwargs):
        monitor = QuizMonitor("test-key", "deepseek-flash",
                              lambda *event: self.events.append(event),
                              analyze=analyze, save=self.save, **kwargs)
        self.addCleanup(monitor.close)
        return monitor

    def pump(self, monitor, current_frame, predicate):
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline:
            monitor.tick(current_frame)
            if predicate():
                return
            threading.Event().wait(0.005)
        self.fail("Background job did not finish")

    def test_small_animation_is_ignored_before_first_question(self):
        calls = []

        def analyze(_path, **_kwargs):
            calls.append(1)
            return QuizResult("题目", ("甲", "乙"), "乙", 2)

        monitor = self.engine(analyze)
        start = frame(100)
        changed = bytearray(start.signature)
        for index in range(3):
            changed[index] = 100 - changed[index]
        animation = WindowFrame(b"", 200, 200, bytes(changed))
        for image in [start, start, animation, animation, frame(200), frame(200)]:
            monitor.tick(image)
        self.pump(monitor, frame(200), lambda: bool([e for e in self.events if e[1] == "answer"]))
        self.assertEqual(len(calls), 1)
        self.assertEqual([event[1] for event in self.events], ["analyzing", "answer"])

    def test_new_question_runs_while_old_api_is_blocked_and_old_answer_is_discarded(self):
        first_started, release_first = threading.Event(), threading.Event()
        second_started = threading.Event()

        def analyze(_path, **kwargs):
            if not first_started.is_set():
                first_started.set()
                release_first.wait(2)
                # Simulate a transport returning a stale answer despite cancellation.
                kwargs["seen_questions"].add("old-key")
                return QuizResult("旧题", ("甲", "乙"), "甲", 1)
            second_started.set()
            return QuizResult("新题", ("丙", "丁"), "丁", 2)

        monitor = self.engine(analyze)
        self.addCleanup(release_first.set)
        monitor.tick(frame(100), forced=True)
        self.assertTrue(first_started.wait(1))
        monitor.tick(frame(200))
        monitor.tick(frame(200))
        self.assertTrue(second_started.wait(1), "New question waited for the old API")
        self.pump(monitor, frame(200), lambda: any(e[1] == "answer" for e in self.events))
        release_first.set()
        self.pump(monitor, frame(200), lambda: not monitor.jobs)
        answers = [e[2][0].question for e in self.events if e[1] == "answer"]
        self.assertEqual(answers, ["新题"])
        self.assertEqual(monitor.seen, {question_key("新题", ("丙", "丁"))})
        self.assertEqual(list(Path(self.directory.name).iterdir()), [])

    def test_deadline_notifies_without_waiting_for_blocked_api_and_manual_retry_runs(self):
        started, release = threading.Event(), threading.Event()
        clock = [0.0]
        calls = []

        def analyze(_path, **kwargs):
            calls.append(kwargs["bypass_duplicate"])
            if len(calls) == 1:
                started.set()
                release.wait(2)
            return QuizResult("题目", ("甲", "乙"), "甲", 1)

        monitor = self.engine(analyze, clock=lambda: clock[0])
        self.addCleanup(release.set)
        monitor.tick(frame(100), forced=True)
        self.assertTrue(started.wait(1))
        clock[0] = 8.6
        monitor.tick(frame(100))
        self.assertEqual(self.events[-1][1], "timeout")
        monitor.tick(frame(100), forced=True)
        self.pump(monitor, frame(100), lambda: any(e[1] == "answer" for e in self.events))
        release.set()
        self.pump(monitor, frame(100), lambda: not monitor.jobs)
        self.assertEqual(calls, [True, True])
        self.assertEqual(len([e for e in self.events if e[1] == "answer"]), 1)

    def test_only_latest_pending_frame_is_kept_when_two_requests_are_blocked(self):
        started = [threading.Event(), threading.Event()]
        releases = [threading.Event(), threading.Event()]
        calls = []
        lock = threading.Lock()

        def analyze(_path, **_kwargs):
            with lock:
                index = len(calls)
                calls.append(1)
            if index < 2:
                started[index].set()
                releases[index].wait(2)
            return QuizResult("最新题", ("甲", "乙"), "甲", 1)

        monitor = self.engine(analyze)
        for event in releases:
            self.addCleanup(event.set)
        monitor.tick(frame(100), forced=True)
        self.assertTrue(started[0].wait(1))
        monitor.tick(frame(150), forced=True)
        self.assertTrue(started[1].wait(1))
        monitor.tick(frame(200), forced=True)
        monitor.tick(frame(250), forced=True)
        self.assertEqual(len(calls), 2)
        self.assertEqual(monitor.pending.number, 4)
        releases[0].set()
        self.pump(monitor, frame(250), lambda: any(e[1] == "answer" for e in self.events))
        releases[1].set()
        self.pump(monitor, frame(250), lambda: not monitor.jobs)
        self.assertEqual(len(calls), 3)
        self.assertEqual([e[0] for e in self.events if e[1] == "answer"], [4])

    def test_duplicate_event_restores_cached_answer(self):
        result = QuizResult("题目", ("甲", "乙"), "乙", 2)
        calls = []

        def analyze(_path, **_kwargs):
            calls.append(1)
            return result if len(calls) == 1 else QuizResult("题目", ("甲", "乙"), "", duplicate=True)

        monitor = self.engine(analyze)
        monitor.tick(frame(100), forced=True)
        self.pump(monitor, frame(100), lambda: any(e[1] == "answer" for e in self.events))
        monitor.tick(frame(200))
        monitor.tick(frame(200))
        self.pump(monitor, frame(200), lambda: any(e[1] == "duplicate" for e in self.events))
        self.assertEqual(self.events[-1][2], result)

    def test_completed_old_answer_is_held_when_new_frame_is_not_yet_stable(self):
        calls = []

        def analyze(_path, **_kwargs):
            calls.append(1)
            return QuizResult(f"题目{len(calls)}", ("甲", "乙"), "乙", 2)

        monitor = self.engine(analyze)
        monitor.tick(frame(100), forced=True)
        deadline = time.monotonic() + 2
        while monitor.completed.empty() and time.monotonic() < deadline:
            threading.Event().wait(0.005)
        self.assertFalse(monitor.completed.empty())
        monitor.tick(WindowFrame(b"", 200, 200, bytes(128)))
        self.assertFalse(any(e[1] == "answer" for e in self.events))
        monitor.tick(frame(200))
        self.assertFalse(any(e[1] == "answer" for e in self.events))
        monitor.tick(frame(200))
        self.pump(monitor, frame(200), lambda: any(e[1] == "answer" for e in self.events))
        self.assertEqual([e[2][0].question for e in self.events if e[1] == "answer"], ["题目2"])

    def test_capture_cleanup_failure_does_not_block_job_completion(self):
        monitor = self.engine(lambda _path, **_kwargs: QuizResult("题目", ("甲", "乙"), "甲", 1))
        with patch("quiz_monitor.Path.unlink", side_effect=PermissionError("test")):
            monitor.tick(frame(100), forced=True)
            self.pump(monitor, frame(100), lambda: any(e[1] == "answer" for e in self.events))
        self.assertFalse(monitor.jobs)

    def test_parse_failure_does_not_mark_question_as_completed(self):
        snapshots = []

        def analyze(_path, **kwargs):
            snapshots.append(set(kwargs['seen_questions']))
            if len(snapshots) == 1:
                return QuizResult('题目', ('甲', '乙'), '答案解析失败', failure_reason='invalid_format')
            return QuizResult('题目', ('甲', '乙'), '乙', 2)

        monitor = self.engine(analyze)
        monitor.tick(frame(100), forced=True)
        self.pump(monitor, frame(100), lambda: len([e for e in self.events if e[1] == 'answer']) == 1)
        self.assertFalse(monitor.seen)
        monitor.tick(frame(200))
        monitor.tick(frame(200))
        self.pump(monitor, frame(200), lambda: len([e for e in self.events if e[1] == 'answer']) == 2)
        self.assertEqual(snapshots, [set(), set()])
        self.assertEqual(self.events[-1][2][0].answer_text, '乙')


if __name__ == "__main__":
    unittest.main()
