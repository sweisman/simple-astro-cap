"""The capture harness against cameras and settings that misbehave."""

from __future__ import annotations

import time

from simple_astro_cap.pipeline.simple import SimpleHarness

from .test_pipeline import Collect, FakeCamera


def wait_until(predicate, timeout: float = 2.0) -> bool:
    deadline = time.monotonic() + timeout
    while not predicate() and time.monotonic() < deadline:
        time.sleep(0.005)
    return predicate()


def test_a_queue_budget_below_one_frame_still_records_when_the_writer_is_idle():
    cam = FakeCamera(total=50)
    harness = SimpleHarness(cam, queue_bytes=1)  # e.g. record_queue_mb edited too low
    rec = Collect()
    harness.add_consumer(rec, queued=True)
    harness.start()
    assert cam.polls_done.wait(1.0)
    harness.stop()
    assert rec.seqs, "an empty queue must always take the next frame"
    assert len(rec.seqs) + harness.queue_overflows == 50


def test_stop_survives_a_camera_that_cannot_stop_streaming():
    class Unplugged(FakeCamera):
        def stop_live(self):
            raise RuntimeError("usb gone")

    harness = SimpleHarness(Unplugged(total=3))
    harness.start()
    # The threads are down, so the caller must be able to go on and disconnect.
    assert harness.stop() is True
    assert "usb gone" in str(harness.error)
    assert harness.stop() is True


def test_capture_restarts_after_the_camera_call_crashed_once():
    class FlakyOnce(FakeCamera):
        crashed = False

        def get_live_frame(self, timeout_ms=500):
            if not self.crashed:
                self.crashed = True
                raise RuntimeError("transient usb error")
            return super().get_live_frame(timeout_ms)

    cam = FlakyOnce(total=5)
    harness = SimpleHarness(cam)
    rec = Collect()
    harness.add_consumer(rec, queued=True)
    harness.start()
    assert wait_until(lambda: not harness.is_running())
    assert harness.stop()
    harness.start()
    assert harness.error is None
    assert cam.polls_done.wait(1.0)
    assert harness.drain(timeout=2.0) == 0
    assert harness.stop()
    assert rec.seqs == [1, 2, 3, 4, 5]


def test_repeated_start_stop_leaves_no_threads_and_loses_nothing():
    import threading

    before = threading.active_count()
    cam = FakeCamera(total=10**9)
    harness = SimpleHarness(cam)
    rec = Collect()
    harness.add_consumer(rec, queued=True)
    for _ in range(50):
        harness.start()
        time.sleep(0.002)
        assert harness.stop()
    assert threading.active_count() == before
    assert harness.queue_overflows == 0
    assert rec.seqs == list(range(1, cam.seq + 1))  # every polled frame was written
