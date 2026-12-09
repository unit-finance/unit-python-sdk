import json
import random
from types import SimpleNamespace
from typing import Any, Callable, List, Optional, Tuple

import pytest
import requests
import responses
import tenacity
import tenacity.nap
from requests.exceptions import (
    ConnectTimeout,
    ConnectionError as RequestsConnectionError,
    HTTPError,
    ReadTimeout,
    RequestException,
    SSLError,
    Timeout,
)

from unit.api.base_resource import (
    BaseResource,
    backoff_handler,
    backoff_idempotency_key_handler,
    giveup_unless_idempotent,
)
from unit.utils.configuration import Configuration

BASE_URL = "https://api.s.unit.sh"
ITEMS_URL = f"{BASE_URL}/items"
IDEMPOTENT_PAYLOAD = {
    "data": {"type": "payment", "attributes": {"idempotencyKey": "key-123"}}
}
NON_IDEMPOTENT_PAYLOAD = {
    "data": {"type": "payment", "attributes": {"amount": 100}}
}


@pytest.fixture
def fake_retry_clock(monkeypatch) -> Tuple[List[float], List[float]]:
    """Patch tenacity's monotonic clock and sleep so retries run deterministically."""
    clock = [1000.0]
    sleeps: List[float] = []

    def fake_monotonic() -> float:
        return clock[0]

    def fake_sleep(seconds: float) -> None:
        sleeps.append(seconds)
        clock[0] += seconds

    monkeypatch.setattr(tenacity, "time", SimpleNamespace(monotonic=fake_monotonic))
    monkeypatch.setattr(tenacity.nap, "time", SimpleNamespace(sleep=fake_sleep))
    return sleeps, clock


def _expected_jittered_waits(seed: int, count: int) -> List[float]:
    rng = random.Random(seed)
    return [(2 ** i) + rng.random() for i in range(count)]


def _make_exc_callback(
    exc_cls: type, message: str = "network failure", attach_request: bool = True
) -> Callable[[requests.PreparedRequest], Any]:
    def callback(request: requests.PreparedRequest) -> Any:
        if attach_request:
            raise exc_cls(message, request=request)
        raise exc_cls(message)

    return callback


def _make_resource(
    retries: int = 3, timeout: int = 120, request_timeout: int = 10
) -> BaseResource:
    config = Configuration(
        BASE_URL,
        "test-token",
        retries=retries,
        timeout=timeout,
        request_timeout=request_timeout,
    )
    return BaseResource("items", config)


def _add_sequence(
    rsps: responses.RequestsMock,
    http_method: str,
    url: str,
    sequence: List[Any],
    attach_request: bool = True,
) -> None:
    for item in sequence:
        if isinstance(item, int):
            body = "" if item == 204 else json.dumps({"status": item})
            rsps.add(http_method, url, body=body, status=item)
        else:
            rsps.add_callback(
                http_method,
                url,
                callback=_make_exc_callback(
                    item, f"{item.__name__} err", attach_request=attach_request
                ),
            )


@pytest.mark.parametrize("status_code", [200, 201, 204, 400, 401, 403, 404, 422])
def test_non_retryable_status_codes_stop_after_one_attempt(
    fake_retry_clock, status_code: int
):
    sleeps, _ = fake_retry_clock
    resource = _make_resource(retries=3)

    with responses.RequestsMock(assert_all_requests_are_fired=False) as rsps:
        _add_sequence(rsps, responses.GET, ITEMS_URL, [status_code, 200])
        response = resource.get("items")

        assert response.status_code == status_code
        assert len(rsps.calls) == 1
        assert sleeps == []


@pytest.mark.parametrize("status_code", [408, 429, 500, 502, 503, 504, 599])
def test_retryable_status_codes_recover_with_exponential_jitter(
    fake_retry_clock, status_code: int
):
    sleeps, _ = fake_retry_clock
    random.seed(42)
    resource = _make_resource(retries=3)

    with responses.RequestsMock() as rsps:
        _add_sequence(rsps, responses.GET, ITEMS_URL, [status_code, 200])
        response = resource.get("items")

        assert response.status_code == 200
        assert len(rsps.calls) == 2
        assert sleeps == pytest.approx(_expected_jittered_waits(42, 1))


def test_retryable_status_codes_exhausted_returns_last_response(fake_retry_clock):
    sleeps, _ = fake_retry_clock
    random.seed(42)
    resource = _make_resource(retries=3)

    with responses.RequestsMock() as rsps:
        _add_sequence(rsps, responses.GET, ITEMS_URL, [408, 429, 503, 504])
        response = resource.get("items")

        assert response.status_code == 504
        assert len(rsps.calls) == 4
        assert sleeps == pytest.approx(_expected_jittered_waits(42, 3))


@pytest.mark.parametrize(
    "exc_cls",
    [Timeout, ReadTimeout, ConnectTimeout, RequestsConnectionError, SSLError],
)
def test_retryable_network_exceptions_recover(fake_retry_clock, exc_cls: type):
    sleeps, _ = fake_retry_clock
    random.seed(7)
    resource = _make_resource(retries=3)

    with responses.RequestsMock() as rsps:
        _add_sequence(rsps, responses.GET, ITEMS_URL, [exc_cls, 200])
        response = resource.get("items")

        assert response.status_code == 200
        assert len(rsps.calls) == 2
        assert sleeps == pytest.approx(_expected_jittered_waits(7, 1))


def test_retryable_network_exceptions_exhausted_reraises_last_exception(
    fake_retry_clock,
):
    sleeps, _ = fake_retry_clock
    random.seed(42)
    resource = _make_resource(retries=3)

    with responses.RequestsMock() as rsps:
        _add_sequence(
            rsps,
            responses.GET,
            ITEMS_URL,
            [RequestsConnectionError, ConnectTimeout, SSLError, ReadTimeout],
        )
        with pytest.raises(ReadTimeout, match="ReadTimeout err"):
            resource.get("items")

        assert len(rsps.calls) == 4
        assert sleeps == pytest.approx(_expected_jittered_waits(42, 3))


@pytest.mark.parametrize("exc_cls", [HTTPError, RequestException, ValueError])
def test_non_retryable_exceptions_propagate_immediately(
    fake_retry_clock, exc_cls: type
):
    sleeps, _ = fake_retry_clock
    resource = _make_resource(retries=3)

    with responses.RequestsMock(assert_all_requests_are_fired=False) as rsps:
        _add_sequence(
            rsps,
            responses.GET,
            ITEMS_URL,
            [exc_cls, 200],
            attach_request=issubclass(exc_cls, RequestException),
        )
        with pytest.raises(exc_cls):
            resource.get("items")

        assert len(rsps.calls) == 1
        assert sleeps == []


def test_post_create_retries_status_and_exceptions_when_idempotency_key_present(
    fake_retry_clock,
):
    sleeps, _ = fake_retry_clock
    random.seed(42)
    resource = _make_resource(retries=3)

    with responses.RequestsMock() as rsps:
        _add_sequence(rsps, responses.POST, ITEMS_URL, [500, 503, 201])
        response = resource.post_create("items", IDEMPOTENT_PAYLOAD)

        assert response.status_code == 201
        assert len(rsps.calls) == 3
        assert sleeps == pytest.approx(_expected_jittered_waits(42, 2))

    sleeps.clear()
    random.seed(42)
    with responses.RequestsMock() as rsps:
        _add_sequence(
            rsps,
            responses.POST,
            ITEMS_URL,
            [Timeout, RequestsConnectionError, 201],
        )
        response = resource.post_create("items", IDEMPOTENT_PAYLOAD)

        assert response.status_code == 201
        assert len(rsps.calls) == 3
        assert sleeps == pytest.approx(_expected_jittered_waits(42, 2))


def test_post_create_exhausted_returns_response_or_reraises_exception(fake_retry_clock):
    sleeps, _ = fake_retry_clock
    random.seed(42)
    resource = _make_resource(retries=2)

    with responses.RequestsMock() as rsps:
        _add_sequence(rsps, responses.POST, ITEMS_URL, [500, 502, 503])
        response = resource.post_create("items", IDEMPOTENT_PAYLOAD)

        assert response.status_code == 503
        assert len(rsps.calls) == 3
        assert sleeps == pytest.approx(_expected_jittered_waits(42, 2))

    sleeps.clear()
    random.seed(42)
    with responses.RequestsMock() as rsps:
        _add_sequence(rsps, responses.POST, ITEMS_URL, [Timeout, Timeout, ReadTimeout])
        with pytest.raises(ReadTimeout):
            resource.post_create("items", IDEMPOTENT_PAYLOAD)

        assert len(rsps.calls) == 3
        assert sleeps == pytest.approx(_expected_jittered_waits(42, 2))


@pytest.mark.parametrize(
    "payload",
    [
        NON_IDEMPOTENT_PAYLOAD,
        {"data": {"type": "payment", "attributes": {"idempotencyKey": None}}},
    ],
)
def test_post_create_does_not_retry_without_idempotency_key(
    fake_retry_clock, payload: dict
):
    sleeps, _ = fake_retry_clock
    resource = _make_resource(retries=3)

    with responses.RequestsMock(assert_all_requests_are_fired=False) as rsps:
        _add_sequence(rsps, responses.POST, ITEMS_URL, [500, 201])
        response = resource.post_create("items", payload)

        assert response.status_code == 500
        assert len(rsps.calls) == 1
        assert sleeps == []

    with responses.RequestsMock(assert_all_requests_are_fired=False) as rsps:
        _add_sequence(rsps, responses.POST, ITEMS_URL, [Timeout, 201])
        with pytest.raises(Timeout):
            resource.post_create("items", payload)

        assert len(rsps.calls) == 1
        assert sleeps == []


def test_post_create_does_not_retry_exception_without_request_or_body(fake_retry_clock):
    sleeps, _ = fake_retry_clock
    resource = _make_resource(retries=3)

    with responses.RequestsMock(assert_all_requests_are_fired=False) as rsps:
        _add_sequence(
            rsps,
            responses.POST,
            ITEMS_URL,
            [ConnectTimeout, 201],
            attach_request=False,
        )
        with pytest.raises(ConnectTimeout):
            resource.post_create("items", IDEMPOTENT_PAYLOAD)

        assert len(rsps.calls) == 1
        assert sleeps == []

    with responses.RequestsMock(assert_all_requests_are_fired=False) as rsps:
        _add_sequence(rsps, responses.POST, ITEMS_URL, [Timeout, 201])
        with pytest.raises(Timeout):
            resource.post_create("items", None)

        assert len(rsps.calls) == 1
        assert sleeps == []


def test_retries_zero_makes_single_attempt(fake_retry_clock):
    sleeps, _ = fake_retry_clock
    resource = _make_resource(retries=0)

    with responses.RequestsMock(assert_all_requests_are_fired=False) as rsps:
        _add_sequence(rsps, responses.GET, ITEMS_URL, [500, 200])
        response = resource.get("items")
        assert response.status_code == 500
        assert len(rsps.calls) == 1
        assert sleeps == []

    with responses.RequestsMock(assert_all_requests_are_fired=False) as rsps:
        _add_sequence(rsps, responses.GET, ITEMS_URL, [Timeout, 200])
        with pytest.raises(Timeout):
            resource.get("items")
        assert len(rsps.calls) == 1
        assert sleeps == []


def test_timeout_zero_makes_single_attempt(fake_retry_clock):
    sleeps, _ = fake_retry_clock
    resource = _make_resource(retries=3, timeout=0)

    with responses.RequestsMock(assert_all_requests_are_fired=False) as rsps:
        _add_sequence(rsps, responses.GET, ITEMS_URL, [500, 200])
        response = resource.get("items")
        assert response.status_code == 500
        assert len(rsps.calls) == 1
        assert sleeps == []

    with responses.RequestsMock(assert_all_requests_are_fired=False) as rsps:
        _add_sequence(rsps, responses.GET, ITEMS_URL, [Timeout, 200])
        with pytest.raises(Timeout):
            resource.get("items")
        assert len(rsps.calls) == 1
        assert sleeps == []


def test_timeout_budget_clamps_sleep_and_stops_when_exhausted(fake_retry_clock):
    sleeps, _ = fake_retry_clock
    random.seed(42)
    resource = _make_resource(retries=5, timeout=5)

    with responses.RequestsMock(assert_all_requests_are_fired=False) as rsps:
        _add_sequence(rsps, responses.GET, ITEMS_URL, [500] * 6)
        response = resource.get("items")

        assert response.status_code == 500
        assert len(rsps.calls) == 4
        expected_first_two = _expected_jittered_waits(42, 2)
        expected_clamped = 5.0 - sum(expected_first_two)
        assert sleeps == pytest.approx(expected_first_two + [expected_clamped])
        assert sum(sleeps) == pytest.approx(5.0)


def test_mixed_status_and_exception_failures_share_single_retry_budget(
    fake_retry_clock,
):
    sleeps, _ = fake_retry_clock
    random.seed(42)
    resource = _make_resource(retries=3)

    with responses.RequestsMock(assert_all_requests_are_fired=False) as rsps:
        _add_sequence(rsps, responses.GET, ITEMS_URL, [500, Timeout, 502, 503, 200])
        response = resource.get("items")

        assert response.status_code == 503
        assert len(rsps.calls) == 4
        assert sleeps == pytest.approx(_expected_jittered_waits(42, 3))


def test_all_http_methods_retry_and_preserve_request_format(fake_retry_clock):
    sleeps, _ = fake_retry_clock
    resource = _make_resource(retries=2, request_timeout=15)

    with responses.RequestsMock() as rsps:
        _add_sequence(rsps, responses.POST, ITEMS_URL, [500, 201])
        r = resource.post("items", NON_IDEMPOTENT_PAYLOAD, headers={"X-Custom": "1"})
        assert r.status_code == 201
        assert len(rsps.calls) == 2
        assert rsps.calls[0].request.headers["X-Custom"] == "1"
        assert json.loads(rsps.calls[0].request.body) == NON_IDEMPOTENT_PAYLOAD

    with responses.RequestsMock() as rsps:
        full_url = "https://other.unit.sh/custom"
        _add_sequence(rsps, responses.POST, full_url, [429, 200])
        r = resource.post_full_path(full_url, NON_IDEMPOTENT_PAYLOAD)
        assert r.status_code == 200
        assert len(rsps.calls) == 2

    with responses.RequestsMock() as rsps:
        _add_sequence(rsps, responses.PATCH, ITEMS_URL, [502, 200])
        r = resource.patch("items", NON_IDEMPOTENT_PAYLOAD)
        assert r.status_code == 200
        assert len(rsps.calls) == 2

    with responses.RequestsMock() as rsps:
        _add_sequence(rsps, responses.DELETE, ITEMS_URL, [503, 204])
        r = resource.delete("items", NON_IDEMPOTENT_PAYLOAD)
        assert r.status_code == 204
        assert len(rsps.calls) == 2

    with responses.RequestsMock() as rsps:
        _add_sequence(rsps, responses.PUT, ITEMS_URL, [408, 200])
        r = resource.put("items", b"raw-file-bytes")
        assert r.status_code == 200
        assert len(rsps.calls) == 2
        assert rsps.calls[0].request.body == b"raw-file-bytes"


def test_runtime_configuration_mutations_apply_to_next_request(fake_retry_clock):
    sleeps, _ = fake_retry_clock
    resource = _make_resource(retries=0, timeout=120)

    with responses.RequestsMock(assert_all_requests_are_fired=False) as rsps:
        _add_sequence(rsps, responses.GET, ITEMS_URL, [500, 200])
        assert resource.get("items").status_code == 500
        assert len(rsps.calls) == 1

    resource.configuration.set_retries(2)
    with responses.RequestsMock() as rsps:
        _add_sequence(rsps, responses.GET, ITEMS_URL, [500, 502, 200])
        assert resource.get("items").status_code == 200
        assert len(rsps.calls) == 3

    resource.configuration.set_timeout(0)
    with responses.RequestsMock(assert_all_requests_are_fired=False) as rsps:
        _add_sequence(rsps, responses.GET, ITEMS_URL, [500, 200])
        assert resource.get("items").status_code == 500
        assert len(rsps.calls) == 1


def test_request_timeout_passed_to_requests(monkeypatch, fake_retry_clock):
    captured_timeouts: List[Optional[int]] = []

    def fake_get(url, params=None, headers=None, timeout=None):
        captured_timeouts.append(timeout)
        resp = requests.Response()
        resp.status_code = 200
        return resp

    monkeypatch.setattr("unit.api.base_resource.requests.get", fake_get)
    resource = _make_resource(request_timeout=27)
    resource.get("items")
    assert captured_timeouts == [27]


def test_exported_helpers_remain_compatible():
    ok_resp = SimpleNamespace(
        status_code=500,
        request=SimpleNamespace(body=json.dumps(IDEMPOTENT_PAYLOAD)),
    )
    no_key_resp = SimpleNamespace(
        status_code=500,
        request=SimpleNamespace(body=json.dumps(NON_IDEMPOTENT_PAYLOAD)),
    )

    assert backoff_handler(ok_resp) is True
    assert backoff_idempotency_key_handler(ok_resp) is True
    assert backoff_idempotency_key_handler(no_key_resp) is False

    assert giveup_unless_idempotent(Timeout("err")) is True
    assert (
        giveup_unless_idempotent(
            Timeout("err", request=SimpleNamespace(body="not-json"))
        )
        is True
    )
    assert (
        giveup_unless_idempotent(
            Timeout("err", request=SimpleNamespace(body=json.dumps(IDEMPOTENT_PAYLOAD)))
        )
        is False
    )
    assert BaseResource.is_20x(200) is True
    assert BaseResource.is_20x(201) is True
    assert BaseResource.is_20x(204) is True
    assert BaseResource.is_20x(500) is False
