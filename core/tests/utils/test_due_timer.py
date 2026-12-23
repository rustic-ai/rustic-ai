import threading
import time

from rustic_ai.core.utils.due_timer import DueTimer


def test_it_calls_once_at_the_earliest_time():
    calls: list[float] = []
    called = threading.Event()

    def on_due():
        calls.append(time.time())
        called.set()

    timer = DueTimer(on_due)
    start = time.time()
    timer.set(start + 5)
    timer.set(start + 0.1)
    timer.set(start + 5)
    assert called.wait(2)
    time.sleep(0.1)
    assert len(calls) == 1 and calls[0] >= start + 0.1


def test_a_time_in_the_past_is_due_at_once():
    called = threading.Event()
    DueTimer(called.set).set(time.time() - 100)
    assert called.wait(2)


def test_it_can_be_set_again_when_it_fires():
    calls: list[int] = []
    done = threading.Event()

    def on_due():
        calls.append(1)
        if len(calls) == 3:
            done.set()
        else:
            timer.set(time.time())

    timer = DueTimer(on_due)
    timer.set(time.time())
    assert done.wait(2)


def test_none_and_stop_cancel_it():
    calls: list[int] = []
    timer = DueTimer(lambda: calls.append(1))
    timer.set(time.time() + 0.1)
    timer.set(None)
    time.sleep(0.2)
    timer.set(time.time() + 0.1)
    timer.stop()
    timer.set(time.time())
    time.sleep(0.2)
    assert calls == [] and timer.stopped
