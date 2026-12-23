"""Retry and dead-letter decisions, without a broker."""

from uuid import UUID, uuid4

import pytest
from celery.exceptions import Reject, Retry

from app.domain.errors import NotFoundError
from app.observability.context import correlation_id
from app.workers import tasks

ID = str(uuid4())


class FakeUseCase:
    def __init__(self, error=None):
        self.error, self.calls, self.given_up, self.seen_correlation = error, [], [], None

    async def __call__(self, *args):
        self.calls.append(args)
        self.seen_correlation = correlation_id.get()
        if self.error:
            raise self.error
        return True

    async def give_up(self, *args):
        self.given_up.append(args)


class FakeContainer:
    def __init__(self, use_case):
        self.generate_alert = self.process_chunk = use_case


@pytest.fixture
def run(monkeypatch):
    def execute(task, use_case, retries=0, **kwargs):
        monkeypatch.setattr(tasks.runtime, "_container", FakeContainer(use_case))
        task.push_request(retries=retries, called_directly=False, id="t", args=[], kwargs=kwargs, delivery_info={})
        monkeypatch.setattr(task, "apply_async", lambda *a, **k: None, raising=False)
        monkeypatch.setattr(type(task), "signature_from_request", lambda *a, **k: FakeSignature(), raising=False)
        try:
            return task(**kwargs)
        finally:
            task.pop_request()

    yield execute
    if tasks.runtime._runner:
        tasks.runtime._runner.close()
        tasks.runtime._runner = None


class FakeSignature:
    def apply_async(self):
        return None


def test_success_runs_the_use_case_with_the_correlation_id(run):
    use_case = FakeUseCase()
    run(tasks.generate_alert, use_case, transaction_id=ID, correlation_id="request-1")
    assert use_case.calls == [(UUID(ID),)]
    assert use_case.seen_correlation == "request-1"
    assert correlation_id.get() == "-"


def test_unexpected_errors_are_retried(run):
    with pytest.raises(Retry) as info:
        run(tasks.generate_alert, FakeUseCase(ConnectionError("db down")), transaction_id=ID)
    assert 1 <= info.value.when <= 2


def test_after_the_last_retry_the_message_is_dead_lettered(run):
    use_case = FakeUseCase(ConnectionError("db down"))
    with pytest.raises(Reject) as info:
        run(tasks.process_chunk, use_case, retries=5, batch_id=ID, start=0, end=10)
    assert info.value.requeue is False
    assert use_case.given_up == [(UUID(ID), 0, 10, "retries_exhausted")]


def test_domain_errors_skip_the_retries(run):
    with pytest.raises(Reject):
        run(tasks.generate_alert, FakeUseCase(NotFoundError("gone")), transaction_id=ID)


def test_a_failing_give_up_still_dead_letters(run):
    class NeverRecovers(FakeUseCase):
        async def give_up(self, *args):
            raise ConnectionError("still down")

    use_case = NeverRecovers(ConnectionError("db down"))
    with pytest.raises(Reject):
        run(tasks.process_chunk, use_case, retries=5, batch_id=ID, start=0, end=10)


def test_backoff_grows_has_jitter_and_is_bounded():
    assert all(1 <= tasks.backoff(0, 300) <= 2 for _ in range(50))
    assert all(1 <= tasks.backoff(30, 300) <= 300 for _ in range(50))
    assert len({tasks.backoff(10, 300) for _ in range(50)}) > 5


@pytest.mark.parametrize("task", [tasks.generate_alert, tasks.process_chunk])
def test_a_retry_may_carry_the_correlation_id(task):
    """Celery's argument check would refuse the extra argument and send the retry straight to the dead letters."""
    assert task.typing is False
