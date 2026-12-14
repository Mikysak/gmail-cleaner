from __future__ import annotations

from types import SimpleNamespace
from pathlib import Path

from googleapiclient.errors import HttpError

from mail_cleaner.gmail_client import (
    GmailClient,
    QuotaThrottle,
    is_rate_limit_error,
    is_retryable_error,
)


class FakeClock:
    def __init__(self) -> None:
        self.now = 0.0
        self.slept: list[float] = []

    def time(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.slept.append(seconds)
        self.now += seconds


def _http_error(status: int, reason: str = "") -> HttpError:
    resp = SimpleNamespace(status=status, reason="Forbidden")
    body = f'{{"error": {{"errors": [{{"reason": "{reason}"}}], "message": "x"}}}}'.encode()
    return HttpError(resp, body)


def test_rate_limit_detection():
    assert is_rate_limit_error(_http_error(403, "rateLimitExceeded"))
    assert is_rate_limit_error(_http_error(403, "userRateLimitExceeded"))
    assert is_rate_limit_error(_http_error(429))
    assert not is_rate_limit_error(_http_error(403, "insufficientPermissions"))
    assert not is_rate_limit_error(_http_error(404))
    assert is_retryable_error(_http_error(503))
    assert not is_retryable_error(_http_error(403, "insufficientPermissions"))


def test_throttle_paces_evenly():
    clock = FakeClock()
    throttle = QuotaThrottle(6000, clock=clock.time, sleep=clock.sleep, burst=600)  # 100 units/s
    assert throttle.acquire(600) == 0.0  # burst allowance
    # 1000-unit batch with an empty bucket waits ~10 s, not a whole minute
    assert abs(throttle.acquire(1000) - 10.0) < 0.01


def test_throttle_long_run_stays_under_limit():
    clock = FakeClock()
    throttle = QuotaThrottle(5400, clock=clock.time, sleep=clock.sleep)
    for _ in range(60):
        throttle.acquire(1000)  # one batch of 50 messages.get
    # 60 000 units at 5 400/min must take at least ~10.9 minutes, minus the initial burst
    assert clock.now >= (60_000 - throttle.capacity) / 90.0 - 0.01
    # ...and every 60 s window stays under Google's 6 000 limit
    assert throttle.units_per_minute + throttle.capacity <= 6000


def test_throttle_penalize_delays_next_call_only_briefly():
    clock = FakeClock()
    throttle = QuotaThrottle(6000, clock=clock.time, sleep=clock.sleep, burst=600)
    throttle.acquire(600)
    throttle.penalize(5.0)
    waited = throttle.acquire(20)
    assert 5.0 <= waited <= 5.3


class _FakeBatch:
    def __init__(self, service: "_FakeService", callback) -> None:
        self.service = service
        self.callback = callback
        self.ids: list[str] = []

    def add(self, request, request_id: str) -> None:
        self.ids.append(request_id)

    def execute(self) -> None:
        self.service.batch_calls.append(list(self.ids))
        for mid in self.ids:
            if self.service.fail_first.get(mid, 0) > 0:
                self.service.fail_first[mid] -= 1
                self.callback(mid, None, _http_error(403, "rateLimitExceeded"))
            else:
                self.callback(
                    mid,
                    {
                        "id": mid,
                        "threadId": mid,
                        "internalDate": "0",
                        "sizeEstimate": 10,
                        "labelIds": ["INBOX"],
                        "payload": {"headers": [{"name": "From", "value": "a@b.cz"}]},
                    },
                    None,
                )


class _FakeService:
    def __init__(self, fail_first: dict[str, int]) -> None:
        self.fail_first = fail_first
        self.batch_calls: list[list[str]] = []

    def new_batch_http_request(self, callback):
        return _FakeBatch(self, callback)

    def users(self):
        return self

    def messages(self):
        return self

    def get(self, **kwargs):
        return kwargs


def test_fetch_retries_rate_limited_items(tmp_path: Path):
    clock = FakeClock()
    throttle = QuotaThrottle(10_000, clock=clock.time, sleep=clock.sleep)
    client = GmailClient(tmp_path / "c.json", tmp_path / "t.json", throttle=throttle)
    client._service = _FakeService(fail_first={"m2": 1, "m3": 2})

    out = client.fetch_messages_metadata_batch(["m1", "m2", "m3"], batch_size=50)

    assert sorted(m["id"] for m in out) == ["m1", "m2", "m3"]
    assert client._service.batch_calls == [["m1", "m2", "m3"], ["m2", "m3"], ["m3"]]
    # Rate-limit responses must cause a real pause (via throttle), not a hammering retry
    assert sum(clock.slept) >= 5.0


class _FilterService:
    def __init__(self, reject: set[str]) -> None:
        self.reject = reject
        self.bodies: list[dict] = []

    def users(self):
        return self

    def settings(self):
        return self

    def filters(self):
        return self

    def create(self, userId, body):
        self.bodies.append(body)
        target = body["action"]["addLabelIds"][0]
        svc = self

        class _Req:
            def execute(self_inner):
                if target in svc.reject:
                    raise _http_error(400, "invalidArgument")
                return {"id": f"f-{target}"}

        return _Req()


def test_create_sender_filter_prefers_spam(tmp_path: Path):
    client = GmailClient(tmp_path / "c.json", tmp_path / "t.json", throttle=QuotaThrottle(10**6))
    client._service = _FilterService(reject=set())
    assert client.create_sender_filter("spam@shop.cz") == ("f-SPAM", "SPAM")
    assert client._service.bodies[0]["criteria"] == {"from": "spam@shop.cz"}


def test_create_sender_filter_falls_back_to_trash(tmp_path: Path):
    client = GmailClient(tmp_path / "c.json", tmp_path / "t.json", throttle=QuotaThrottle(10**6))
    client._service = _FilterService(reject={"SPAM"})
    assert client.create_sender_filter("spam@shop.cz") == ("f-TRASH", "TRASH")


def test_filter_scope_read_from_token(tmp_path: Path):
    import json as _json

    token = tmp_path / "t.json"
    token.write_text(_json.dumps({"scopes": ["https://www.googleapis.com/auth/gmail.modify"]}))
    client = GmailClient(tmp_path / "c.json", token, throttle=QuotaThrottle(10**6))
    assert not client.has_filter_scope()
    token.write_text(_json.dumps({"scopes": ["https://www.googleapis.com/auth/gmail.modify", "https://www.googleapis.com/auth/gmail.settings.basic"]}))
    assert client.has_filter_scope()
