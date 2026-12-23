import httpx
import pytest

from pipeline.retry import with_retries


def run(*answers, **kw):
    """The answer with_retries returns for these answers in turn, how many requests it made and how long it waited."""
    left, slept = list(answers), []

    def send():
        a = left.pop(0)
        if isinstance(a, Exception):
            raise a
        return a

    r = with_retries(send, sleep=slept.append, **kw)
    return r.status_code, len(answers) - len(left), slept


def test_a_503_then_a_200():
    assert run(httpx.Response(503), httpx.Response(200)) == (200, 2, [2.0])


def test_a_429_waits_as_long_as_retry_after_says():
    assert run(httpx.Response(429, headers={"Retry-After": "7"}), httpx.Response(200)) == (200, 2, [7.0])
    assert run(httpx.Response(429, headers={"Retry-After": "9999"}), httpx.Response(200))[2] == [120.0]


def test_a_404_is_not_retried():
    assert run(httpx.Response(404)) == (404, 1, [])


def test_the_last_answer_is_returned():
    assert run(*[httpx.Response(500)] * 4) == (500, 4, [2.0, 4.0, 8.0])


def test_a_connection_error_is_retried_then_raised():
    down = httpx.ConnectError("down")
    assert run(down, httpx.Response(200)) == (200, 2, [2.0])
    with pytest.raises(httpx.ConnectError):
        run(down, down, tries=2)
