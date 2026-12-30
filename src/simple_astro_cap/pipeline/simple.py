"""Frame harness — capture thread, bounded record queue, writer thread."""

from __future__ import annotations

import collections
import logging
import threading
import time

from simple_astro_cap.camera.abc import CameraBase, Frame

from .abc import FrameConsumer, FrameProducer

log = logging.getLogger(__name__)

DEFAULT_QUEUE_BYTES = 1024 * 1024 * 1024  # 1 GiB of frames in flight to disk

_JOIN_WARN_S = 3.0
_JOIN_GIVE_UP_S = 10.0
# Longest the capture thread waits inside the SDK (and holds the camera lock)
# for one frame. Short, so a GUI camera call during a long exposure waits a
# moment rather than half a second; a long exposure is simply several polls.
_POLL_TIMEOUT_MS = 100


class SimpleHarness(FrameProducer):
    """Polls the camera on a capture thread and fans frames out.

    The capture thread does as little as possible: get a frame from the
    SDK (the backend copies it out and stamps capture time), run the
    *inline* consumers, and append it to the record queue. Inline
    consumers must be cheap and non-blocking (the display mailbox, the
    throttled soft auto-exposure).

    *Queued* consumers (recorders) are fed from a bounded queue by a
    separate writer thread, so disk stalls never stop camera polling. The
    queue is bounded by bytes; when full, the newest frame is discarded
    and counted in ``queue_overflows`` — loss is explicit, never silent.
    Backends already copy every frame out of the SDK buffer, so the queue
    simply holds references; no preallocated ring is needed.
    """

    def __init__(self, camera: CameraBase, queue_bytes: int = DEFAULT_QUEUE_BYTES):
        self._camera = camera
        self._inline: list[FrameConsumer] = []
        self._queued: list[FrameConsumer] = []
        self._lock = threading.Lock()
        self._running = threading.Event()
        # Set whenever no capture thread can still enqueue a frame.
        self._capture_done = threading.Event()
        self._capture_done.set()
        self._capture: threading.Thread | None = None
        self._writer: threading.Thread | None = None

        self._queue: collections.deque[tuple[Frame, tuple[FrameConsumer, ...]]] = collections.deque()
        self._queue_cv = threading.Condition()
        self._queue_bytes = 0
        self._queue_limit = queue_bytes
        self._enqueued_total = 0    # frames ever queued (for drain())
        self._dispatched_total = 0  # frames the writer has finished with
        self.queue_overflows = 0
        self.queue_peak_bytes = 0
        self.error: BaseException | None = None
        self._last_frame_mono = 0.0
        self._stop_gave_up = False  # a stop() already waited out a stuck capture thread
        self._stage = None

    def set_stage(self, stage) -> None:
        """Put ``stage.process(frame)`` between the camera and every consumer.

        It runs on the capture thread for each frame and returns the frame to
        pass on (it may be a new one) or None to pass on nothing. Software
        HDR is the one user: it takes several camera frames per frame it
        makes. None removes it.
        """
        with self._lock:
            self._stage = stage

    @property
    def camera(self) -> CameraBase:
        return self._camera

    def add_consumer(self, consumer: FrameConsumer, *, queued: bool = False) -> None:
        """Register a consumer. ``queued=True`` for anything that does I/O."""
        with self._lock:
            target = self._queued if queued else self._inline
            if consumer not in target:
                target.append(consumer)

    def remove_consumer(self, consumer: FrameConsumer) -> None:
        with self._lock:
            for lst in (self._inline, self._queued):
                if consumer in lst:
                    lst.remove(consumer)

    def start(self) -> None:
        if self._running.is_set():
            return
        if any(t is not None and t.is_alive() for t in (self._capture, self._writer)):
            raise RuntimeError("Previous capture/writer thread is still stopping")
        self.error = None
        self._stop_gave_up = False
        self._camera.start_live()
        self._last_frame_mono = time.monotonic()
        self._capture_done.clear()
        self._running.set()
        self._capture = threading.Thread(target=self._run_capture, name="frame-capture", daemon=True)
        self._writer = threading.Thread(target=self._run_writer, name="frame-writer", daemon=True)
        self._writer.start()
        self._capture.start()
        log.info("Harness started")

    def stop(self) -> bool:
        if self._capture is None and self._writer is None:
            return True
        self._running.clear()
        with self._queue_cv:
            self._queue_cv.notify_all()
        # A capture thread that already outlasted the full budget gets only a
        # glance from later calls: the GUI thread calls this, and must not
        # freeze for the whole budget again each time the user tries to quit.
        capture_alive = self._join(self._capture, quick=self._stop_gave_up)
        # Writer finishes the queue before exiting; give it the same budget.
        # It only exits once capture has, so don't wait out a second timeout
        # behind a capture thread that is stuck.
        if capture_alive:
            writer_alive = self._writer is not None and self._writer.is_alive()
        else:
            writer_alive = self._join(self._writer)
        if not capture_alive:
            self._capture = None
        if not writer_alive:
            self._writer = None
        if capture_alive:
            # Stopping the SDK under a thread still inside an SDK call can
            # crash the vendor library; leave it live and report instead.
            self.error = self.error or RuntimeError(
                "Capture thread did not exit; camera left running — reconnect required")
            if not self._stop_gave_up:
                log.error("Capture thread still alive after %.0fs; not calling stop_live()",
                          _JOIN_GIVE_UP_S)
            self._stop_gave_up = True
            return False
        self._stop_gave_up = False
        try:
            self._camera.stop_live()
        except Exception as exc:
            # An unplugged camera cannot stop streaming. The threads are down,
            # so report it and let the caller go on to disconnect.
            log.exception("stop_live() failed")
            self.error = self.error or exc
        if writer_alive:
            self.error = self.error or RuntimeError("Writer thread is still stopping")
            return False
        log.info("Harness stopped")
        return True

    @staticmethod
    def _join(thread: threading.Thread | None, quick: bool = False) -> bool:
        """Join, warning after a few seconds; return True if it is still alive."""
        if thread is None:
            return False
        if quick:
            thread.join(timeout=0.05)
            return thread.is_alive()
        thread.join(timeout=_JOIN_WARN_S)
        if thread.is_alive():
            log.warning("%s still running after %.0fs; waiting", thread.name, _JOIN_WARN_S)
            thread.join(timeout=_JOIN_GIVE_UP_S - _JOIN_WARN_S)
        return thread.is_alive()

    def is_running(self) -> bool:
        return self._running.is_set()

    def queue_fill_bytes(self) -> int:
        return self._queue_bytes

    def seconds_since_frame(self) -> float | None:
        """How long the running camera has delivered nothing; None if stopped.

        A camera that is unplugged or wedged mid-stream raises no error on
        most SDKs — the polls just come back empty (or never come back).
        """
        if not self._running.is_set():
            return None
        return time.monotonic() - self._last_frame_mono

    def pending_frames(self) -> int:
        """Frames queued for the writer and not yet finished with."""
        return self._enqueued_total - self._dispatched_total

    def drain(self, timeout: float = 30.0) -> int:
        """Block until every frame queued *before this call* is dispatched.

        Call before stopping a recorder so frames captured before the stop
        request still reach it. Frames captured afterwards are not waited
        for, so this terminates even while the queue is overflowing.

        ``timeout`` is how long the writer may go without finishing a frame,
        not a budget for the whole backlog: a slow encoder working through a
        full queue is doing its job, and cutting it off discards frames that
        were captured in good order. Returns how many of the earlier frames
        were still undelivered when it gave up (0 on success).
        """
        with self._queue_cv:
            target = self._enqueued_total
            seen = self._dispatched_total
            deadline = time.monotonic() + timeout
            while self._dispatched_total < target:
                if self._dispatched_total != seen:
                    seen = self._dispatched_total
                    deadline = time.monotonic() + timeout
                remaining = deadline - time.monotonic()
                if remaining <= 0 or self._writer is None or not self._writer.is_alive():
                    break
                self._queue_cv.wait(remaining)
            return max(0, target - self._dispatched_total)

    def _run_capture(self) -> None:
        try:
            while self._running.is_set():
                frame = self._camera.get_live_frame(timeout_ms=_POLL_TIMEOUT_MS)
                if frame is None:
                    # Some SDKs (QHY) return at once when nothing is ready.
                    # Pause here, outside the camera lock: an idle poll must
                    # not spin a core and the GIL, nor starve GUI camera calls.
                    time.sleep(0.001)
                    continue
                self._last_frame_mono = time.monotonic()
                stage = self._stage
                if stage is not None:
                    try:
                        frame = stage.process(frame)
                    except Exception:
                        log.exception("Frame stage %s failed; frame dropped", stage)
                        continue
                    if frame is None:
                        continue
                with self._lock:
                    if stage is not self._stage:
                        continue  # this frame belongs to the previous mode
                    inline = list(self._inline)
                    queued = tuple(self._queued)
                for consumer in inline:
                    try:
                        consumer.on_frame(frame)
                    except Exception:
                        log.exception("Consumer %s failed on frame %d", consumer, frame.sequence)
                if queued:
                    self._enqueue(frame, queued)
        except Exception as exc:
            log.exception("Frame capture thread crashed")
            self.error = exc
        finally:
            self._running.clear()
            with self._queue_cv:
                self._capture_done.set()
                self._queue_cv.notify_all()

    def _enqueue(self, frame: Frame, consumers: tuple[FrameConsumer, ...] | None = None) -> None:
        if consumers is None:
            with self._lock:
                consumers = tuple(self._queued)
        nbytes = frame.data.nbytes
        with self._queue_cv:
            # The budget bounds the backlog. An empty queue always takes the
            # frame, or a budget below one frame would record nothing at all.
            if self._queue and self._queue_bytes + nbytes > self._queue_limit:
                self.queue_overflows += 1
                if self.queue_overflows == 1 or self.queue_overflows % 100 == 0:
                    log.warning("Record queue full (%d MB); dropped frame %d (%d total)",
                                self._queue_bytes // (1024 * 1024), frame.sequence,
                                self.queue_overflows)
                return
            # Keep ownership with the original recording, even if another
            # recording starts before the writer has emptied its backlog.
            self._queue.append((frame, consumers))
            self._queue_bytes += nbytes
            self._enqueued_total += 1
            self.queue_peak_bytes = max(self.queue_peak_bytes, self._queue_bytes)
            self._queue_cv.notify_all()

    def _run_writer(self) -> None:
        while True:
            with self._queue_cv:
                # Wait for the capture thread itself, not just the stop flag:
                # it enqueues the frame it was fetching after the flag clears,
                # and that frame would otherwise be left for nobody.
                while not self._queue and not self._capture_done.is_set():
                    self._queue_cv.wait()
                if not self._queue:
                    self._queue_cv.notify_all()
                    return  # capture finished and queue drained
                frame, queued = self._queue.popleft()
                self._queue_bytes -= frame.data.nbytes
            try:
                for consumer in queued:
                    try:
                        consumer.on_frame(frame)
                    except Exception:
                        log.exception("Consumer %s failed on frame %d", consumer, frame.sequence)
            finally:
                with self._queue_cv:
                    self._dispatched_total += 1
                    self._queue_cv.notify_all()
