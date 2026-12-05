"""Watch frames independently of bounded, cancellable quiz API jobs."""

from __future__ import annotations

import logging
import queue
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable
from uuid import uuid4

from desktop_capture import WindowFrame, save_frame, signature_difference
from quiz_helper import AnalysisCancelled, QuizResult, analyze_image, question_key


LOGGER = logging.getLogger("weread_quiz")
STABLE_DIFFERENCE = 0.003
NEW_QUESTION_DIFFERENCE = 0.03
MAX_API_JOBS = 2


@dataclass
class _Job:
    number: int
    frame: WindowFrame
    forced: bool
    detected: float
    deadline: float
    request_id: str
    cancel: threading.Event = field(default_factory=threading.Event)


class QuizMonitor:
    """Only tick() changes scheduler state; workers return through a queue."""

    def __init__(self, api_key: str, model: str, emit: Callable, *, budget: float = 8.5,
                 analyze: Callable = analyze_image, save: Callable = save_frame,
                 clock: Callable = time.monotonic) -> None:
        self.api_key, self.model, self.emit = api_key, model, emit
        self.budget, self.analyze, self.save, self.clock = budget, analyze, save, clock
        self.session_id = uuid4().hex[:8]
        self.current_id = 0
        self.previous: bytes | None = None
        self.submitted: bytes | None = None
        self.change_started: float | None = None
        self.stable_frames = 0
        self.blank_frames = 0
        self.current: _Job | None = None
        self.jobs: dict[int, _Job] = {}
        self.pending: _Job | None = None
        self.completed: queue.Queue = queue.Queue()
        self.seen: set[str] = set()
        self.answers: dict[str, QuizResult] = {}
        self.display_result: QuizResult | None = None
        self.closed = threading.Event()

    def tick(self, frame: WindowFrame, *, forced: bool = False) -> None:
        if self.closed.is_set():
            return
        now = self.clock()
        signature = frame.signature
        if self.submitted is None:
            self.submitted = signature
        if max(signature) - min(signature) < 20:
            self.blank_frames += 1
            self.stable_frames = 0
            self.change_started = None
            if self.blank_frames == 8:
                self.emit(self.current_id, "blank", None)
        else:
            self.blank_frames = 0
            if self.previous is not None and signature_difference(self.previous, signature) <= STABLE_DIFFERENCE:
                self.stable_frames += 1
            else:
                self.stable_frames = 0
            change = signature_difference(self.submitted, signature)
            if change >= NEW_QUESTION_DIFFERENCE:
                if self.change_started is None:
                    self.change_started = now
                    if self.current is not None:
                        self.emit(self.current_id, "changing", None)
            else:
                if self.change_started is not None and self.display_result is not None:
                    self.emit(self.current_id, "duplicate", self.display_result)
                self.change_started = None
            if forced or (self.stable_frames >= 1 and change >= NEW_QUESTION_DIFFERENCE):
                delay = now - self.change_started if self.change_started is not None else 0.0
                self._replace(frame, forced, now, change, delay)
                self.submitted = signature
                self.stable_frames = 0
                self.change_started = None
        self.previous = signature
        # Detect a new frame before accepting any answer queued by the old job.
        self._collect()
        if self.current and not self.current.cancel.is_set() and now >= self.current.deadline:
            self.current.cancel.set()
            self.pending = None
            LOGGER.warning("Question budget expired job=%s elapsed=%.2fs", self.current.request_id,
                           now - self.current.detected)
            self.emit(self.current_id, "timeout", None)
        self._start_pending()

    def _replace(self, frame: WindowFrame, forced: bool, now: float,
                 change: float, delay: float) -> None:
        if self.current and not self.current.cancel.is_set():
            self.current.cancel.set()
        self.current_id += 1
        self.display_result = None
        self.current = _Job(self.current_id, frame, forced, now, now + self.budget,
                            f"{self.session_id}-{self.current_id}")
        self.pending = self.current
        LOGGER.info("Question trigger job=%s forced=%s visual_change=%.4f detection_delay=%.2fs",
                    self.current.request_id, forced, change, delay)
        self.emit(self.current_id, "analyzing", None)

    def _start_pending(self) -> None:
        job = self.pending
        if self.closed.is_set() or job is None or job.cancel.is_set() or len(self.jobs) >= MAX_API_JOBS:
            return
        self.pending = None
        self.jobs[job.number] = job
        seen_snapshot = set(self.seen)

        def worker() -> None:
            path: Path | None = None
            result = error = None
            try:
                if job.cancel.is_set() or self.closed.is_set():
                    raise AnalysisCancelled("题目已失效。")
                path = self.save(job.frame)
                remaining = job.deadline - self.clock()
                if remaining <= 0:
                    raise TimeoutError("本题预算已用完。")
                result = self.analyze(path, api_key=self.api_key, model=self.model,
                                      timeout=remaining, quick=True, seen_questions=seen_snapshot,
                                      bypass_duplicate=job.forced, cancel_event=job.cancel,
                                      request_id=job.request_id)
            except Exception as exc:
                error = exc
            finally:
                if path is not None:
                    try:
                        path.unlink(missing_ok=True)
                    except OSError:
                        LOGGER.warning("Temporary capture cleanup failed job=%s", job.request_id)
                self.completed.put((job, result, error, self.clock() - job.detected))

        LOGGER.info("Question API job started job=%s queue_delay=%.2fs", job.request_id,
                    self.clock() - job.detected)
        threading.Thread(target=worker, daemon=True).start()

    def _collect(self) -> None:
        deferred = []
        while True:
            try:
                job, result, error, elapsed = self.completed.get_nowait()
            except queue.Empty:
                break
            if job.number == self.current_id and not job.cancel.is_set() \
                    and (self.change_started is not None or self.blank_frames > 0) \
                    and self.clock() < job.deadline:
                # A transition may be a new question: do not flash the previous answer.
                deferred.append((job, result, error, elapsed))
                continue
            self.jobs.pop(job.number, None)
            if job.number != self.current_id or job.cancel.is_set() or self.closed.is_set():
                LOGGER.info("Expired question result discarded job=%s elapsed=%.2fs", job.request_id, elapsed)
                continue
            if elapsed >= self.budget or self.clock() >= job.deadline:
                job.cancel.set()
                LOGGER.warning("Question budget expired job=%s elapsed=%.2fs", job.request_id, elapsed)
                self.emit(job.number, "timeout", None)
            elif error is not None:
                job.cancel.set()
                LOGGER.warning("Question analysis failed job=%s stage=%s type=%s elapsed=%.2fs",
                               job.request_id, getattr(error, "stage", "unknown"), type(error).__name__, elapsed)
                self.emit(job.number, "timeout" if isinstance(error, TimeoutError) else "request_error", None)
            elif result.duplicate:
                cached = self.answers.get(question_key(result.question, result.options))
                self.display_result = cached
                LOGGER.info("Duplicate question skipped job=%s elapsed=%.2fs", job.request_id, elapsed)
                job.cancel.set()
                self.emit(job.number, "duplicate", cached)
            else:
                self.display_result = result
                if result.question and result.options and result.failure_reason not in ("invalid_format", "out_of_range"):
                    key = question_key(result.question, result.options)
                    self.seen.add(key)
                    self.answers[key] = result
                LOGGER.info("Question analyzed job=%s question=%r answer=%r index=%s elapsed=%.2fs",
                            job.request_id, result.question, result.answer_text, result.answer_index, elapsed)
                job.cancel.set()
                self.emit(job.number, "answer", (result, elapsed))
        for completion in deferred:
            self.completed.put(completion)

    def close(self) -> None:
        self.closed.set()
        self.pending = None
        if self.current:
            self.current.cancel.set()
        for job in tuple(self.jobs.values()):
            job.cancel.set()
