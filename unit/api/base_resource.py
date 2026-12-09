import json
import requests
from typing import Dict, Optional
from requests.exceptions import Timeout, ConnectionError as RequestsConnectionError
from tenacity import (
    RetryCallState,
    Retrying,
    retry_if_exception,
    retry_if_result,
    stop_after_attempt,
    stop_after_delay,
    wait_exponential,
    wait_random,
)
from tenacity.wait import wait_base

from unit.utils.configuration import Configuration
from unit.models.codecs import UnitEncoder


RETRYABLE_NETWORK_EXCEPTIONS = (Timeout, RequestsConnectionError)


def backoff_idempotency_key_handler(e):
    return backoff_handler(e) and idempotency_key_is_present(e)


def backoff_handler(e):
    code = e.status_code
    return is_timeout(code) or is_rate_limit(code) or is_server_error(code)


def is_timeout(code):
    return code == 408


def is_rate_limit(code):
    return code == 429


def is_server_error(code):
    return 500 <= code <= 599


def idempotency_key_is_present(e):
    body = json.loads(e.request.body)
    if body is None:
        return False

    return body["data"]["attributes"].get("idempotencyKey") is not None


def giveup_unless_idempotent(e):
    """Return True to STOP retrying a raised `requests` exception.

    Mirrors `idempotency_key_is_present` but operates on the raised
    `requests` exception, defensively handling missing/unparseable bodies
    (e.g. a `ConnectTimeout` that occurred before any body was sent)."""
    request = getattr(e, "request", None)
    body_raw = getattr(request, "body", None) if request is not None else None
    if not body_raw:
        return True

    try:
        body = json.loads(body_raw)
    except (ValueError, TypeError):
        return True

    if not body:
        return True

    try:
        return body["data"]["attributes"].get("idempotencyKey") is None
    except (KeyError, TypeError, AttributeError):
        return True


def _is_retryable_network_exception(exc: BaseException) -> bool:
    return isinstance(exc, RETRYABLE_NETWORK_EXCEPTIONS)


def _is_retryable_idempotent_network_exception(exc: BaseException) -> bool:
    return isinstance(exc, RETRYABLE_NETWORK_EXCEPTIONS) and not giveup_unless_idempotent(exc)


class _WaitExponentialWithRemainingCap(wait_base):
    """Match backoff.expo + backoff.random_jitter (2**(n-1) + U(0, 1)),
    clamped to the remaining retry timeout budget."""

    def __init__(self, max_time: float) -> None:
        self._base_wait = wait_exponential(multiplier=1, exp_base=2) + wait_random(0, 1)
        self._max_time = max_time

    def __call__(self, retry_state: RetryCallState) -> float:
        seconds = self._base_wait(retry_state)
        elapsed = retry_state.seconds_since_start or 0.0
        remaining = max(0.0, self._max_time - elapsed)
        return min(seconds, remaining)


def _return_last_outcome(retry_state: RetryCallState):
    """Return the last HTTP Response or re-raise the last exception on retry exhaustion."""
    return retry_state.outcome.result()


class BaseResource(object):
    def __init__(self, resource: str, configuration: Configuration):
        self.resource = resource
        self.configuration = configuration

    def _execute_with_retry(self, fn, require_idempotency_key: bool = False):
        result_predicate = (
            backoff_idempotency_key_handler
            if require_idempotency_key
            else backoff_handler
        )
        exception_predicate = (
            _is_retryable_idempotent_network_exception
            if require_idempotency_key
            else _is_retryable_network_exception
        )
        max_tries = self.configuration.get_tries()
        max_time = self.configuration.get_timeout()

        retrying = Retrying(
            retry=(
                retry_if_result(result_predicate)
                | retry_if_exception(exception_predicate)
            ),
            stop=stop_after_attempt(max_tries) | stop_after_delay(max_time),
            wait=_WaitExponentialWithRemainingCap(max_time),
            retry_error_callback=_return_last_outcome,
        )
        return retrying(fn)

    def get(self, resource: str, params: Dict = None, headers: Optional[Dict[str, str]] = None):
        path = f"{self.configuration.api_url}/{resource}"
        merged_headers = self.__merge_headers(headers)
        return self._execute_with_retry(
            lambda: requests.get(
                path,
                params=params,
                headers=merged_headers,
                timeout=self.configuration.get_request_timeout(),
            )
        )

    def post(self, resource: str, data: Optional[Dict] = None, headers: Optional[Dict[str, str]] = None):
        payload = json.dumps(data, cls=UnitEncoder) if data is not None else None
        path = f"{self.configuration.api_url}/{resource}"
        merged_headers = self.__merge_headers(headers)
        return self._execute_with_retry(
            lambda: requests.post(
                path,
                data=payload,
                headers=merged_headers,
                timeout=self.configuration.get_request_timeout(),
            )
        )

    def post_create(self, resource: str, data: Optional[Dict] = None, headers: Optional[Dict[str, str]] = None):
        payload = json.dumps(data, cls=UnitEncoder) if data is not None else None
        path = f"{self.configuration.api_url}/{resource}"
        merged_headers = self.__merge_headers(headers)
        return self._execute_with_retry(
            lambda: requests.post(
                path,
                data=payload,
                headers=merged_headers,
                timeout=self.configuration.get_request_timeout(),
            ),
            require_idempotency_key=True,
        )

    def post_full_path(self, path: str, data: Optional[Dict] = None, headers: Optional[Dict[str, str]] = None):
        payload = json.dumps(data, cls=UnitEncoder) if data is not None else None
        merged_headers = self.__merge_headers(headers)
        return self._execute_with_retry(
            lambda: requests.post(
                path,
                data=payload,
                headers=merged_headers,
                timeout=self.configuration.get_request_timeout(),
            )
        )

    def patch(self, resource: str, data: Optional[Dict] = None, headers: Optional[Dict[str, str]] = None):
        payload = json.dumps(data, cls=UnitEncoder) if data is not None else None
        path = f"{self.configuration.api_url}/{resource}"
        merged_headers = self.__merge_headers(headers)
        return self._execute_with_retry(
            lambda: requests.patch(
                path,
                data=payload,
                headers=merged_headers,
                timeout=self.configuration.get_request_timeout(),
            )
        )

    def delete(self, resource: str, data: Dict = None, headers: Optional[Dict[str, str]] = None):
        payload = json.dumps(data, cls=UnitEncoder) if data is not None else None
        path = f"{self.configuration.api_url}/{resource}"
        merged_headers = self.__merge_headers(headers)
        return self._execute_with_retry(
            lambda: requests.delete(
                path,
                data=payload,
                headers=merged_headers,
                timeout=self.configuration.get_request_timeout(),
            )
        )

    def put(self, resource: str, data: Optional[Dict] = None, headers: Optional[Dict[str, str]] = None):
        path = f"{self.configuration.api_url}/{resource}"
        merged_headers = self.__merge_headers(headers)
        return self._execute_with_retry(
            lambda: requests.put(
                path,
                data=data,
                headers=merged_headers,
                timeout=self.configuration.get_request_timeout(),
            )
        )

    def __merge_headers(self, headers: Optional[Dict[str, str]] = None):
        if not headers:
            return self.configuration.get_headers()
        else:
            merged = self.configuration.get_headers().copy()
            merged.update(**headers)
            return merged

    @staticmethod
    def is_20x(status: int):
        return status == 200 or status == 201 or status == 204
