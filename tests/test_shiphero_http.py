"""ShipHero failures must not look like valid inventory observations."""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest
import requests

from based_inventory.jobs.quantity_alerts import _fetch_candidate_depletion
from based_inventory.shiphero import OrdersPaginationUnstableError, ShipHeroClient


def _response(status: int, body: str, content_type: str | None = "application/json"):
    response = requests.Response()
    response.status_code = status
    response._content = body.encode()
    if content_type is not None:
        response.headers["Content-Type"] = content_type
    return response


def _scripted_post(monkeypatch, responses):
    calls = []
    answers = iter(responses)

    def post(*args, **kwargs):
        calls.append((args, kwargs))
        return next(answers)

    monkeypatch.setattr("based_inventory.shiphero.requests.post", post)
    return calls


def test_retries_non_json_503_then_accepts_valid_json(monkeypatch) -> None:
    calls = _scripted_post(
        monkeypatch,
        [
            _response(503, "<html>temporary outage</html>", "text/html"),
            _response(200, '{"data":{"ok":true}}'),
        ],
    )
    waits = []
    monkeypatch.setattr("based_inventory.shiphero.time.sleep", waits.append)

    result = ShipHeroClient(token="secret")._execute("query", retries=1)

    assert result == {"data": {"ok": True}}
    assert len(calls) == 2
    assert waits == [2]


@pytest.mark.parametrize(
    ("responses", "expected_type"),
    [
        (
            [_response(200, "<html>private response</html>", "text/html") for _ in range(2)],
            "non-json",
        ),
        ([_response(200, "not JSON") for _ in range(2)], "json"),
        ([_response(200, "[]") for _ in range(2)], "json"),
        ([_response(200, "") for _ in range(2)], "json"),
    ],
)
def test_bad_success_response_fails_closed_without_body_or_token(
    monkeypatch, responses, expected_type
) -> None:
    calls = _scripted_post(monkeypatch, responses)
    monkeypatch.setattr("based_inventory.shiphero.time.sleep", lambda _: None)

    with pytest.raises(
        RuntimeError, match=f"ShipHero HTTP 200 invalid {expected_type} response"
    ) as caught:
        ShipHeroClient(token="secret")._execute("query", retries=1)

    assert len(calls) == 2
    assert "private response" not in str(caught.value)
    assert "secret" not in str(caught.value)


def test_non_retryable_http_error_does_not_parse_or_reveal_body(monkeypatch) -> None:
    calls = _scripted_post(monkeypatch, [_response(401, "token secret denied", "text/html")])

    with pytest.raises(RuntimeError, match="ShipHero HTTP 401 \\(non-json response\\)") as caught:
        ShipHeroClient(token="secret")._execute("query")

    assert len(calls) == 1
    assert "token secret denied" not in str(caught.value)


def test_persistent_503_fails_with_status_and_type_only(monkeypatch) -> None:
    calls = _scripted_post(
        monkeypatch,
        [_response(503, "<html>token secret</html>", "text/html") for _ in range(2)],
    )
    monkeypatch.setattr("based_inventory.shiphero.time.sleep", lambda _: None)

    with pytest.raises(RuntimeError, match="ShipHero HTTP 503 \\(non-json response\\)") as caught:
        ShipHeroClient(token="secret")._execute("query", retries=1)

    assert len(calls) == 2
    assert "token secret" not in str(caught.value)


def test_json_without_content_type_remains_compatible(monkeypatch) -> None:
    _scripted_post(monkeypatch, [_response(200, '{"data":{"ok":true}}', None)])

    assert ShipHeroClient(token="secret")._execute("query", retries=0) == {"data": {"ok": True}}


def test_429_throttle_hint_remains_bounded(monkeypatch) -> None:
    throttle = json.dumps({"errors": [{"code": 30, "time_remaining": "2"}]})
    _scripted_post(monkeypatch, [_response(429, throttle), _response(200, '{"data":{}}')])
    waits = []
    monkeypatch.setattr("based_inventory.shiphero.time.sleep", waits.append)

    assert ShipHeroClient(token="secret")._execute("query", retries=1) == {"data": {}}
    assert waits == [15]


def test_repeated_credit_contention_can_recover_after_six_shortages(monkeypatch) -> None:
    shortage = json.dumps(
        {
            "errors": [
                {
                    "code": 30,
                    "required_credits": 401,
                    "remaining_credits": 43,
                    "time_remaining": "5 seconds",
                }
            ],
            "extensions": {"throttling": {"user_quota": {"max_available": 4004}}},
        }
    )
    responses = [_response(200, shortage) for _ in range(7)]
    responses.append(_response(200, '{"data":{"ok":true}}'))
    calls = _scripted_post(monkeypatch, responses)
    waits = []
    monkeypatch.setattr("based_inventory.shiphero.time.sleep", waits.append)

    assert ShipHeroClient(token="secret")._execute("query")["data"] == {"ok": True}
    assert len(calls) == 8
    assert waits == [15] * 7


def test_credit_wait_uses_deficit_when_provider_hint_is_too_short(monkeypatch) -> None:
    shortage = json.dumps(
        {
            "errors": [
                {
                    "code": 30,
                    "required_credits": 1601,
                    "remaining_credits": 100,
                    "time_remaining": "1 second",
                }
            ],
            "extensions": {
                "throttling": {"user_quota": {"max_available": 4004, "increment_rate": 60}}
            },
        }
    )
    _scripted_post(monkeypatch, [_response(200, shortage), _response(200, '{"data":{}}')])
    waits = []
    monkeypatch.setattr("based_inventory.shiphero.time.sleep", waits.append)

    assert ShipHeroClient(token="secret")._execute("query", retries=1) == {"data": {}}
    assert waits == [27]


@pytest.mark.parametrize(
    "error_type",
    [requests.exceptions.ChunkedEncodingError, requests.exceptions.ContentDecodingError],
)
def test_truncated_response_retries_same_read(monkeypatch, error_type) -> None:
    calls = []

    def post(*_args, **_kwargs):
        calls.append(1)
        if len(calls) == 1:
            raise error_type("private response detail")
        return _response(200, '{"data":{"ok":true}}')

    monkeypatch.setattr("based_inventory.shiphero.requests.post", post)
    waits = []
    monkeypatch.setattr("based_inventory.shiphero.time.sleep", waits.append)

    assert ShipHeroClient(token="secret")._execute("query", retries=1) == {"data": {"ok": True}}
    assert len(calls) == 2
    assert waits == [2]


def test_credit_refill_waits_and_retries_only_the_current_request(monkeypatch, caplog) -> None:
    shortage = {
        "request_id": "req-123",
        "errors": [
            {
                "message": "There are not enough credits: private-provider-detail",
                "code": 30,
                "required_credits": 1601,
                "remaining_credits": 594,
                "time_remaining": "17 seconds",
            }
        ],
        "extensions": {
            "throttling": {
                "estimated_complexity": 1601,
                "cost": 0,
                "user_quota": {"max_available": 4004, "credits_remaining": 594},
            }
        },
    }
    calls = _scripted_post(
        monkeypatch,
        [_response(200, json.dumps(shortage)), _response(200, '{"data":{"ok":true}}')],
    )
    waits = []
    monkeypatch.setattr("based_inventory.shiphero.time.sleep", waits.append)

    assert ShipHeroClient(token="secret")._execute("query", retries=1)["data"] == {"ok": True}
    assert len(calls) == 2
    assert waits == [18]
    assert "required=1601" in caplog.text
    assert "remaining=594" in caplog.text
    assert "request_id=req-123" in caplog.text
    assert "estimated=1601 cost=0" in caplog.text
    assert "quota_remaining=594" in caplog.text
    assert "private-provider-detail" not in caplog.text
    assert "secret" not in caplog.text


def test_credit_log_rejects_unbounded_request_id(monkeypatch, caplog) -> None:
    shortage = {
        "request_id": "private token secret / unsafe",
        "errors": [{"code": 30, "time_remaining": "1 second"}],
    }
    _scripted_post(
        monkeypatch,
        [_response(200, json.dumps(shortage)), _response(200, '{"data":{}}')],
    )
    monkeypatch.setattr("based_inventory.shiphero.time.sleep", lambda _: None)

    assert ShipHeroClient(token="secret")._execute("query", retries=1) == {"data": {}}
    assert "request_id=unknown" in caplog.text
    assert "private token secret" not in caplog.text


@pytest.mark.parametrize("include_quota", [True, False])
def test_credit_request_above_account_cap_fails_without_wait(monkeypatch, include_quota) -> None:
    oversized = {
        "errors": [
            {
                "message": "There are not enough credits: private-provider-detail",
                "code": 30,
                "required_credits": 5000,
                "remaining_credits": 594,
                "time_remaining": "17 seconds",
            }
        ],
    }
    if include_quota:
        oversized["extensions"] = {"throttling": {"user_quota": {"max_available": 4004}}}
    else:
        oversized["errors"][0]["message"] = "operation requires too many credits"
    calls = _scripted_post(monkeypatch, [_response(200, json.dumps(oversized))])
    waits = []
    monkeypatch.setattr("based_inventory.shiphero.time.sleep", waits.append)

    with pytest.raises(RuntimeError, match="^ShipHero GraphQL credits limit$"):
        ShipHeroClient(token="secret")._execute("query")
    assert len(calls) == 1
    assert waits == []


def test_credit_error_without_live_cap_retries_when_provider_does_not_say_oversized(
    monkeypatch,
) -> None:
    shortage = {
        "errors": [
            {
                "message": "There are not enough credits",
                "code": 30,
                "required_credits": 5000,
                "remaining_credits": 100,
                "time_remaining": "17 seconds",
            }
        ]
    }
    calls = _scripted_post(
        monkeypatch,
        [_response(200, json.dumps(shortage)), _response(200, '{"data":{"ok":true}}')],
    )
    waits = []
    monkeypatch.setattr("based_inventory.shiphero.time.sleep", waits.append)

    assert ShipHeroClient(token="secret")._execute("query", retries=1)["data"] == {"ok": True}
    assert len(calls) == 2
    assert waits == [18]


def test_429_credit_error_at_retry_limit_keeps_credit_signal(monkeypatch) -> None:
    body = json.dumps(
        {"errors": [{"code": 30, "message": "not enough credits", "time_remaining": "2 seconds"}]}
    )
    _scripted_post(monkeypatch, [_response(429, body)])

    with pytest.raises(RuntimeError, match="^ShipHero GraphQL not enough credits$"):
        ShipHeroClient(token="secret")._execute("query", retries=0)


def test_graphql_error_does_not_reveal_provider_message(monkeypatch) -> None:
    body = json.dumps({"errors": [{"message": "private query and token secret"}]})
    _scripted_post(monkeypatch, [_response(200, body)])

    with pytest.raises(RuntimeError, match="ShipHero GraphQL error") as caught:
        ShipHeroClient(token="secret")._execute("query", retries=0)
    assert "private query" not in str(caught.value)
    assert "secret" not in str(caught.value)


def test_credit_cap_error_keeps_a_fixed_bisection_signal(monkeypatch) -> None:
    body = json.dumps({"errors": [{"message": "Exceeded available credits: private details"}]})
    _scripted_post(monkeypatch, [_response(200, body)])

    with pytest.raises(RuntimeError, match="ShipHero GraphQL credits limit") as caught:
        ShipHeroClient(token="secret")._execute("query", retries=0)
    assert "private details" not in str(caught.value)


def test_channel_mix_bisects_on_sanitized_credit_error(monkeypatch) -> None:
    client = ShipHeroClient(token="secret")
    calls = []

    def execute(query, variables=None, retries=6):
        calls.append(variables)
        if len(calls) == 1:
            raise RuntimeError("ShipHero GraphQL credits limit")
        order = {"order_number": str(len(calls)), "shop_name": "BASED"}
        return {
            "data": {
                "orders": {"data": {"edges": [{"node": order}], "pageInfo": {"hasNextPage": False}}}
            }
        }

    monkeypatch.setattr(client, "_execute", execute)
    assert client.fetch_channel_mix("2026-10-01T00:00:00") == {"BASED": 2}
    assert len(calls) == 3
    assert calls[1]["until"] == calls[2]["since"]


def test_inbound_bisects_on_sanitized_credit_error(monkeypatch) -> None:
    client = ShipHeroClient(token="secret")
    calls = []

    def execute(query, variables=None, retries=6):
        calls.append(variables)
        if len(calls) == 1:
            raise RuntimeError("ShipHero GraphQL credits limit")
        po = {
            "po_number": str(len(calls)),
            "po_date": "2026-10-01T00:00:00",
            "ship_date": None,
            "line_items": {
                "edges": [{"node": {"sku": "SKU1", "quantity": 10, "quantity_received": 2}}]
            },
        }
        return {
            "data": {
                "purchase_orders": {
                    "data": {"edges": [{"node": po}], "pageInfo": {"hasNextPage": False}}
                }
            }
        }

    monkeypatch.setattr(client, "_execute", execute)
    result = client.fetch_inbound_outstanding_by_sku("2026-10-01T00:00:00")
    assert len(calls) == 3
    assert calls[1]["until"] == calls[2]["since"]
    assert result["SKU1"]["outstanding"] == 16
    assert result["SKU1"]["po_count"] == 2


def test_network_error_is_sanitized(monkeypatch) -> None:
    def failed_post(*args, **kwargs):
        raise requests.ConnectionError("private URL and token secret")

    monkeypatch.setattr("based_inventory.shiphero.requests.post", failed_post)
    with pytest.raises(RuntimeError, match="ShipHero network error after 0 retries") as caught:
        ShipHeroClient(token="secret")._execute("query", retries=0)
    assert "private URL" not in str(caught.value)
    assert "secret" not in str(caught.value)


def test_quantity_depletion_source_failure_stops_alert_calculation() -> None:
    class BrokenClient:
        def fetch_sku_depletion(self, **kwargs):
            raise RuntimeError("ShipHero HTTP 503 (non-json response)")

    with pytest.raises(RuntimeError, match="ShipHero HTTP 503"):
        _fetch_candidate_depletion(BrokenClient(), [SimpleNamespace(sku="SKU1")], "2026-10-16")


def test_quantity_depletion_observed_zero_remains_zero() -> None:
    class ZeroClient:
        def fetch_sku_depletion(self, **kwargs):
            return 0, 7.0

    assert _fetch_candidate_depletion(
        ZeroClient(), [SimpleNamespace(sku="SKU1")], "2026-10-16"
    ) == ({"SKU1": 0}, {"SKU1": 7.0})


def _line_page(items=(), *, more=False, cursor=None):
    def line(item):
        if len(item) == 2:
            sku, quantity = item
            line_id = sku
        else:
            line_id, sku, quantity = item
        return {"node": {"id": line_id, "sku": sku, "quantity": quantity}}

    return {
        "edges": [line(item) for item in items],
        "pageInfo": {"hasNextPage": more, "endCursor": cursor},
    }


def _order_node(order_id, *, date="2026-11-11T00:40:00", number=None, lines=None):
    return {
        "id": order_id,
        "order_number": number or order_id,
        "order_date": date,
        "shop_name": "BASED",
        "line_items": lines if lines is not None else _line_page(),
    }


def _orders_page(nodes, *, more=False, cursor=None, count=None):
    return {
        "data": {
            "orders": {
                "data": {
                    "edges": [{"node": node} for node in nodes],
                    "total_count": len(nodes) if count is None else count,
                    "pageInfo": {"hasNextPage": more, "endCursor": cursor},
                }
            }
        }
    }


def _order_lines_page(order_id, lines):
    return {"data": {"order": {"data": {"id": order_id, "line_items": lines}}}}


def _script_client_pages(monkeypatch, client, pages, *, final_count=None):
    calls = []
    answers = iter(pages)
    initial_count = pages[0]["data"]["orders"]["data"]["total_count"]
    count_calls = 0

    def execute(query, variables=None, retries=6):
        nonlocal count_calls
        calls.append((query, variables))
        if "total_count" in query:
            count_calls += 1
            count = initial_count if count_calls == 1 or final_count is None else final_count
            return {"data": {"orders": {"data": {"total_count": count}}}}
        return next(answers)

    monkeypatch.setattr(client, "_execute", execute)
    return calls


def test_fetch_orders_for_day_uses_complete_cursor_fetch(monkeypatch) -> None:
    client = ShipHeroClient(token="secret")
    arguments = []

    def fetch_orders_window(*args, **kwargs):
        arguments.append((args, kwargs))
        return [_order_node("A")]

    monkeypatch.setattr(client, "fetch_orders_window", fetch_orders_window)

    assert [order["id"] for order in client.fetch_orders_for_day("2026-11-11", max_pages=20)] == [
        "A"
    ]
    assert arguments == [
        (
            ("2026-11-11T00:00:00",),
            {
                "until_iso": "2026-11-12T00:00:00",
                "warehouse_id": "V2FyZWhvdXNlOjExNzY2MQ==",
                "max_pages": 20,
            },
        )
    ]


def test_order_cursor_paging_keeps_orders_with_earlier_and_equal_order_dates(monkeypatch) -> None:
    client = ShipHeroClient(token="secret")
    calls = _script_client_pages(
        monkeypatch,
        client,
        [
            _orders_page(
                [_order_node("A", lines=_line_page([("COMB", 1)]))],
                more=True,
                cursor="a",
                count=3,
            ),
            _orders_page(
                [
                    _order_node("B", date="2026-11-11T00:00:00", lines=_line_page([("COMB", 2)])),
                    _order_node("C", lines=_line_page([("COMB", 3)])),
                ],
                count=3,
            ),
        ],
    )

    result = client.fetch_orders_window("2026-11-11T00:00:00", until_iso="2026-11-12T00:00:00")

    assert [order["id"] for order in result] == ["A", "B", "C"]
    page_calls = [call for call in calls if "data(first: 25" in call[0]]
    assert [call[1]["after"] for call in page_calls] == [None, "a"]
    assert [call[1]["since"] for call in page_calls] == ["2026-11-11T00:00:00"] * 2
    assert [call[1]["until"] for call in page_calls] == ["2026-11-12T00:00:00"] * 2
    assert "data(first: 25, after: $after)" in page_calls[0][0]
    assert "line_items(first: 5)" in page_calls[0][0]
    assert 1 + client._ORDERS_PAGE_SIZE * (1 + client._ORDERS_EMBEDDED_LINE_ITEMS_CAP) == 151


@pytest.mark.parametrize(
    ("pages", "limit", "error"),
    [
        ([_orders_page([_order_node("A")], more=True)], 2, "cursor missing"),
        (
            [
                _orders_page([_order_node("A")], more=True, cursor="same"),
                _orders_page([_order_node("B")], more=True, cursor="same"),
            ],
            3,
            "cursor did not advance",
        ),
        ([_orders_page([_order_node("A")], more=True, cursor="next")], 1, "exceeded 1 pages"),
        ([_orders_page([], more=True, cursor="next")], 1, "empty page"),
        ([_orders_page([{"order_number": "A"}])], 1, "order id missing"),
    ],
)
def test_order_pagination_failures_never_return_partial_day(
    monkeypatch, pages, limit, error
) -> None:
    client = ShipHeroClient(token="secret")
    _script_client_pages(monkeypatch, client, pages)

    with pytest.raises(RuntimeError, match=error):
        client.fetch_orders_window("2026-11-11T00:00:00", max_pages=limit)


def test_order_cursor_overlap_passes_when_all_unique_orders_arrive(monkeypatch) -> None:
    client = ShipHeroClient(token="secret")
    calls = _script_client_pages(
        monkeypatch,
        client,
        [
            _orders_page([_order_node("A"), _order_node("B")], more=True, cursor="next", count=3),
            _orders_page([_order_node("B"), _order_node("C")], count=3),
        ],
    )

    result = client.fetch_orders_window("2026-11-11T00:00:00")

    assert [order["id"] for order in result] == ["A", "B", "C"]
    assert len([query for query, _ in calls if "total_count" in query]) == 2
    assert len([query for query, _ in calls if "data(first: 25" in query]) == 2


def test_order_cursor_overlap_cannot_hide_a_missing_order(monkeypatch) -> None:
    client = ShipHeroClient(token="secret")
    _script_client_pages(
        monkeypatch,
        client,
        [
            _orders_page([_order_node("A"), _order_node("B")], more=True, cursor="next", count=3),
            _orders_page([_order_node("B")], count=3),
        ],
    )

    with pytest.raises(OrdersPaginationUnstableError, match="total_count mismatch"):
        client.fetch_orders_window("2026-11-11T00:00:00")


@pytest.mark.parametrize(
    "changed_fields",
    [
        {"order_date": "2026-11-11T00:41:00"},
        {"shop_name": "Based Bodyworks Amazon"},
    ],
)
def test_order_cursor_overlap_rejects_changed_order_metadata(monkeypatch, changed_fields) -> None:
    client = ShipHeroClient(token="secret")
    changed_order = {**_order_node("A"), **changed_fields}
    _script_client_pages(
        monkeypatch,
        client,
        [
            _orders_page([_order_node("A")], more=True, cursor="next", count=1),
            _orders_page([changed_order], count=1),
        ],
    )

    with pytest.raises(OrdersPaginationUnstableError, match="repeated order changed"):
        client.fetch_orders_window("2026-11-11T00:00:00")


def test_order_cursor_overlap_rejects_changed_line_quantity(monkeypatch) -> None:
    client = ShipHeroClient(token="secret")
    _script_client_pages(
        monkeypatch,
        client,
        [
            _orders_page(
                [_order_node("A", lines=_line_page([("line-1", "COMB", 1)]))],
                more=True,
                cursor="next",
                count=1,
            ),
            _orders_page(
                [_order_node("A", lines=_line_page([("line-1", "COMB", 2)]))],
                count=1,
            ),
        ],
    )

    with pytest.raises(OrdersPaginationUnstableError, match="repeated order lines changed"):
        client.fetch_orders_window("2026-11-11T00:00:00")


def test_order_cursor_overlap_checks_line_quantity_beyond_first_page(monkeypatch) -> None:
    client = ShipHeroClient(token="secret")
    first_five = [(f"line-{i}", f"SKU-{i}", 1) for i in range(5)]
    _script_client_pages(
        monkeypatch,
        client,
        [
            _orders_page(
                [_order_node("A", lines=_line_page(first_five, more=True, cursor="tail"))],
                more=True,
                cursor="next",
                count=1,
            ),
            _order_lines_page("A", _line_page([("line-5", "COMB", 1)])),
            _orders_page(
                [_order_node("A", lines=_line_page(first_five, more=True, cursor="tail"))],
                count=1,
            ),
            _order_lines_page("A", _line_page([("line-5", "COMB", 2)])),
        ],
    )

    with pytest.raises(OrdersPaginationUnstableError, match="repeated order lines changed"):
        client.fetch_orders_window("2026-11-11T00:00:00")


def test_orders_with_same_store_number_but_distinct_ids_are_not_dropped(monkeypatch) -> None:
    client = ShipHeroClient(token="secret")
    _script_client_pages(
        monkeypatch,
        client,
        [_orders_page([_order_node("tiktok", number="123"), _order_node("shopify", number="123")])],
    )

    assert [order["id"] for order in client.fetch_orders_window("2026-11-11T00:00:00")] == [
        "tiktok",
        "shopify",
    ]


def test_orders_total_count_mismatch_never_returns_partial_day(monkeypatch) -> None:
    client = ShipHeroClient(token="secret")
    calls = _script_client_pages(monkeypatch, client, [_orders_page([_order_node("A")], count=2)])

    with pytest.raises(RuntimeError, match="orders total_count mismatch"):
        client.fetch_orders_window("2026-11-11T00:00:00")
    assert "total_count" in calls[0][0]


def test_orders_total_count_change_never_returns_partial_day(monkeypatch) -> None:
    client = ShipHeroClient(token="secret")
    _script_client_pages(monkeypatch, client, [_orders_page([_order_node("A")])], final_count=2)

    with pytest.raises(RuntimeError, match="orders total_count changed"):
        client.fetch_orders_window("2026-11-11T00:00:00")


def test_order_count_is_checked_before_and_after_without_recounting_each_page(monkeypatch) -> None:
    client = ShipHeroClient(token="secret")
    count_calls = 0
    page_calls = 0

    def execute(query, variables=None, retries=6):
        nonlocal count_calls, page_calls
        if "total_count" in query:
            count_calls += 1
            return {"data": {"orders": {"data": {"total_count": 2}}}}
        page_calls += 1
        if page_calls == 1:
            return _orders_page([_order_node("A")], more=True, cursor="next")
        return _orders_page([_order_node("B")])

    monkeypatch.setattr(client, "_execute", execute)
    assert [order["id"] for order in client.fetch_orders_window("2026-11-11T00:00:00")] == [
        "A",
        "B",
    ]
    assert count_calls == 2
    assert page_calls == 2


def test_credit_refill_retries_same_order_cursor_page(monkeypatch) -> None:
    count = {"data": {"orders": {"data": {"total_count": 2}}}}
    first = _orders_page([_order_node("A")], more=True, cursor="cursor-a")
    shortage = {
        "errors": [
            {
                "code": 30,
                "message": "There are not enough credits",
                "required_credits": 401,
                "remaining_credits": 100,
                "time_remaining": "1 second",
            }
        ]
    }
    second = _orders_page([_order_node("B")])
    calls = _scripted_post(
        monkeypatch,
        [_response(200, json.dumps(value)) for value in (count, first, shortage, second, count)],
    )
    waits = []
    monkeypatch.setattr("based_inventory.shiphero.time.sleep", waits.append)

    result = ShipHeroClient(token="secret").fetch_orders_window("2026-11-11T00:00:00")

    assert [order["id"] for order in result] == ["A", "B"]
    variables = [call[1]["json"]["variables"] for call in calls]
    assert [value.get("after") for value in variables] == [None, None, "cursor-a", "cursor-a", None]
    assert waits == [0.2, 15]


def _credit_shortage(remaining: int = 56, required: int = 151) -> dict:
    return {
        "request_id": f"req-{remaining}",
        "errors": [
            {
                "code": 30,
                "message": "There are not enough credits",
                "required_credits": required,
                "remaining_credits": remaining,
                "time_remaining": "1 second",
            }
        ],
        "extensions": {
            "throttling": {
                "estimated_complexity": required,
                "cost": 0,
                "user_quota": {
                    "max_available": 4004,
                    "increment_rate": 60,
                    "credits_remaining": remaining,
                },
            }
        },
    }


def _with_quota(payload: dict, remaining: int, rate: int = 60) -> dict:
    return {
        **payload,
        "extensions": {
            "throttling": {"user_quota": {"credits_remaining": remaining, "increment_rate": rate}}
        },
    }


def _script_credit_fallback(
    monkeypatch, pages, *, initial_count: int, final_count: int | None = None
):
    def count(value):
        return {"data": {"orders": {"data": {"total_count": value}}}}

    responses = [count(initial_count), *[_credit_shortage(n) for n in (56, 110, 63)]]
    responses.extend(pages)
    responses.append(count(initial_count if final_count is None else final_count))
    calls = _scripted_post(
        monkeypatch,
        [_response(200, json.dumps(value)) for value in responses],
    )
    waits = []
    monkeypatch.setattr("based_inventory.shiphero.time.sleep", waits.append)
    return calls, waits


def _order_page_calls(calls):
    return [
        call[1]["json"]
        for call in calls
        if "edges" in call[1]["json"]["query"] and "orders(" in call[1]["json"]["query"]
    ]


def test_credit_fallback_retries_same_order_cursor_with_smaller_pages(monkeypatch) -> None:
    count = {"data": {"orders": {"data": {"total_count": 2}}}}
    first = _orders_page([_order_node("A")], more=True, cursor="cursor-a", count=2)
    second = _orders_page([_order_node("B")], count=2)
    responses = [count, first, *[_credit_shortage(n) for n in (56, 110, 63)], second, count]
    calls = _scripted_post(
        monkeypatch,
        [_response(200, json.dumps(value)) for value in responses],
    )
    waits = []
    monkeypatch.setattr("based_inventory.shiphero.time.sleep", waits.append)

    client = ShipHeroClient(token="secret")
    result = client.fetch_orders_window("2026-11-11T00:00:00")

    assert [order["id"] for order in result] == ["A", "B"]
    page_calls = _order_page_calls(calls)
    assert [call["variables"]["after"] for call in page_calls] == [
        None,
        "cursor-a",
        "cursor-a",
        "cursor-a",
        "cursor-a",
    ]
    assert all("data(first: 25, after: $after)" in call["query"] for call in page_calls[:4])
    assert all("line_items(first: 5)" in call["query"] for call in page_calls[:4])
    assert "data(first: 10, after: $after)" in page_calls[-1]["query"]
    assert "line_items(first: 5)" in page_calls[-1]["query"]
    assert 1 + client._ORDERS_PAGE_SIZE * (1 + client._ORDERS_EMBEDDED_LINE_ITEMS_CAP) == 151
    assert (
        1
        + client._ORDERS_LOW_CREDIT_PAGE_SIZE
        * (1 + client._ORDERS_LOW_CREDIT_EMBEDDED_LINE_ITEMS_CAP)
        == 61
    )
    assert waits == [0.2, 15, 15]


def test_credit_fallback_finishes_nested_line_pagination(monkeypatch) -> None:
    first_three = [(f"line-{i}", "COMB", 1) for i in range(3)]
    calls, _ = _script_credit_fallback(
        monkeypatch,
        [
            _orders_page(
                [_order_node("A", lines=_line_page(first_three, more=True, cursor="line-2"))],
                count=1,
            ),
            _order_lines_page("A", _line_page([("line-3", "GEL", 2), ("line-4", "OIL", 3)])),
        ],
        initial_count=1,
    )

    result = ShipHeroClient(token="secret").fetch_orders_window("2026-11-11T00:00:00")

    assert [edge["node"]["id"] for edge in result[0]["line_items"]["edges"]] == [
        f"line-{i}" for i in range(5)
    ]
    line_calls = [call[1]["json"] for call in calls if "order(id:" in call[1]["json"]["query"]]
    assert len(line_calls) == 1
    assert line_calls[0]["variables"] == {"order_id": "A", "line_after": "line-2"}
    assert "line_items(first: 15, after: $line_after)" in line_calls[0]["query"]


def test_low_credit_pages_and_lines_use_small_pacing_floor_only_during_scan(
    monkeypatch,
) -> None:
    count = {"data": {"orders": {"data": {"total_count": 2}}}}
    first_three = [(f"line-{i}", "COMB", 1) for i in range(3)]
    low_page_one = _orders_page(
        [_order_node("A", lines=_line_page(first_three, more=True, cursor="line-2"))],
        more=True,
        cursor="order-a",
        count=2,
    )
    low_page_two = _orders_page([_order_node("B")], count=2)
    responses = [
        _with_quota(count, 2000),
        *[_credit_shortage(n) for n in (56, 110, 63)],
        _with_quota(low_page_one, 0),
        _with_quota(_order_lines_page("A", _line_page([("line-3", "GEL", 2)])), 0),
        _with_quota(low_page_two, 110),
        _with_quota(count, 0),
    ]
    calls = _scripted_post(
        monkeypatch,
        [_response(200, json.dumps(value)) for value in responses],
    )
    waits = []
    monkeypatch.setattr("based_inventory.shiphero.time.sleep", waits.append)

    client = ShipHeroClient(token="secret", min_credits_floor=2000)
    result = client.fetch_orders_window("2026-11-11T00:00:00")

    assert [order["id"] for order in result] == ["A", "B"]
    assert len(result[0]["line_items"]["edges"]) == 4
    assert client.min_credits_floor == 2000
    assert waits == pytest.approx([15, 15, 100 / 60, 100 / 60, 0.2, 2000 / 60])
    page_calls = _order_page_calls(calls)
    assert [call["variables"]["after"] for call in page_calls] == [
        None,
        None,
        None,
        None,
        "order-a",
    ]
    assert len([call for call in calls if "total_count" in call[1]["json"]["query"]]) == 2


def test_low_credit_pacing_obeys_client_sleep_cap(monkeypatch) -> None:
    calls, waits = _script_credit_fallback(
        monkeypatch,
        [_with_quota(_orders_page([_order_node("A")], count=1), 0, rate=1)],
        initial_count=1,
    )

    client = ShipHeroClient(token="secret", min_credits_floor=2000, max_pacing_sleep=0.5)
    assert [order["id"] for order in client.fetch_orders_window("2026-11-11T00:00:00")] == ["A"]
    assert waits == [15, 15, 0.5]
    assert len(_order_page_calls(calls)) == 4


def test_low_credit_line_query_keeps_reactive_credit_wait(monkeypatch) -> None:
    count = {"data": {"orders": {"data": {"total_count": 1}}}}
    first_three = [(f"line-{i}", "COMB", 1) for i in range(3)]
    page = _orders_page(
        [_order_node("A", lines=_line_page(first_three, more=True, cursor="line-2"))],
        count=1,
    )
    responses = [
        count,
        *[_credit_shortage(n) for n in (56, 110, 63)],
        _with_quota(page, 0),
        _credit_shortage(0, required=16),
        _with_quota(_order_lines_page("A", _line_page([("line-3", "GEL", 2)])), 0),
        count,
    ]
    calls = _scripted_post(
        monkeypatch,
        [_response(200, json.dumps(value)) for value in responses],
    )
    waits = []
    monkeypatch.setattr("based_inventory.shiphero.time.sleep", waits.append)

    result = ShipHeroClient(token="secret", min_credits_floor=2000).fetch_orders_window(
        "2026-11-11T00:00:00"
    )

    assert len(result[0]["line_items"]["edges"]) == 4
    assert waits == pytest.approx([15, 15, 100 / 60, 15, 100 / 60])
    line_calls = [call[1]["json"] for call in calls if "order(id:" in call[1]["json"]["query"]]
    assert [call["variables"]["line_after"] for call in line_calls] == ["line-2", "line-2"]


def test_low_credit_pacing_does_not_enable_disabled_client_pacing(monkeypatch) -> None:
    _, waits = _script_credit_fallback(
        monkeypatch,
        [_with_quota(_orders_page([_order_node("A")], count=1), 0)],
        initial_count=1,
    )

    client = ShipHeroClient(token="secret", min_credits_floor=0)
    assert [order["id"] for order in client.fetch_orders_window("2026-11-11T00:00:00")] == ["A"]
    assert waits == [15, 15]


def test_order_scan_uses_scoped_pacing_before_small_page_switch(monkeypatch) -> None:
    count = {"data": {"orders": {"data": {"total_count": 1}}}}
    first_five = [(f"line-{i}", "COMB", 1) for i in range(5)]
    responses = [
        _with_quota(count, 2000),
        _with_quota(
            _orders_page(
                [_order_node("A", lines=_line_page(first_five, more=True, cursor="line-4"))],
                count=1,
            ),
            500,
        ),
        _with_quota(_order_lines_page("A", _line_page([("line-5", "GEL", 2)])), 0),
        _with_quota(count, 0),
    ]
    calls = _scripted_post(
        monkeypatch,
        [_response(200, json.dumps(value)) for value in responses],
    )
    waits = []
    monkeypatch.setattr("based_inventory.shiphero.time.sleep", waits.append)

    client = ShipHeroClient(token="secret", min_credits_floor=2000)
    result = client.fetch_orders_window("2026-11-11T00:00:00")

    assert len(result[0]["line_items"]["edges"]) == 6
    assert waits == pytest.approx([100 / 60, 2000 / 60])
    assert client.min_credits_floor == 2000
    assert len(_order_page_calls(calls)) == 1


@pytest.mark.parametrize("remaining", [0, 110, 151])
def test_successful_full_page_low_quota_switches_next_cursor_without_code_30(
    monkeypatch, remaining
) -> None:
    count = {"data": {"orders": {"data": {"total_count": 26}}}}
    first_page = _orders_page(
        [_order_node(f"A-{i}") for i in range(25)], more=True, cursor="after-25", count=26
    )
    responses = [
        count,
        _with_quota(first_page, remaining),
        _with_quota(_orders_page([_order_node("B")], count=26), 110),
        count,
    ]
    calls = _scripted_post(
        monkeypatch,
        [_response(200, json.dumps(value)) for value in responses],
    )
    waits = []
    monkeypatch.setattr("based_inventory.shiphero.time.sleep", waits.append)

    result = ShipHeroClient(token="secret", min_credits_floor=2000).fetch_orders_window(
        "2026-11-11T00:00:00"
    )

    assert len(result) == 26
    page_calls = _order_page_calls(calls)
    assert [call["variables"]["after"] for call in page_calls] == [None, "after-25"]
    assert "data(first: 25, after: $after)" in page_calls[0]["query"]
    assert "data(first: 10, after: $after)" in page_calls[1]["query"]
    assert waits == pytest.approx(([100 / 60] if remaining == 0 else []) + [0.2])


def test_successful_full_pages_do_not_wait_for_2000_before_quota_switch(monkeypatch) -> None:
    count = {"data": {"orders": {"data": {"total_count": 76}}}}
    third_page_nodes = [_order_node(f"C-{i}") for i in range(24)]
    first_five = [(f"line-{i}", "COMB", 1) for i in range(5)]
    third_page_nodes.append(
        _order_node("C-24", lines=_line_page(first_five, more=True, cursor="line-4"))
    )
    responses = [
        _with_quota(count, 2000),
        _with_quota(
            _orders_page(
                [_order_node(f"A-{i}") for i in range(25)],
                more=True,
                cursor="after-a",
                count=76,
            ),
            1500,
        ),
        _with_quota(
            _orders_page(
                [_order_node(f"B-{i}") for i in range(25)],
                more=True,
                cursor="after-b",
                count=76,
            ),
            500,
        ),
        _with_quota(
            _orders_page(third_page_nodes, more=True, cursor="after-c", count=76),
            110,
        ),
        _with_quota(_order_lines_page("C-24", _line_page([("line-5", "GEL", 2)])), 0),
        _with_quota(_orders_page([_order_node("D")], count=76), 0),
        _with_quota(count, 0),
    ]
    calls = _scripted_post(
        monkeypatch,
        [_response(200, json.dumps(value)) for value in responses],
    )
    waits = []
    monkeypatch.setattr("based_inventory.shiphero.time.sleep", waits.append)

    result = ShipHeroClient(token="secret", min_credits_floor=2000).fetch_orders_window(
        "2026-11-11T00:00:00"
    )

    assert len(result) == 76
    assert len(result[74]["line_items"]["edges"]) == 6
    page_calls = _order_page_calls(calls)
    assert [call["variables"]["after"] for call in page_calls] == [
        None,
        "after-a",
        "after-b",
        "after-c",
    ]
    assert all("data(first: 25, after: $after)" in call["query"] for call in page_calls[:3])
    assert "data(first: 10, after: $after)" in page_calls[3]["query"]
    assert waits == pytest.approx([0.2, 0.2, 100 / 60, 0.2, 100 / 60, 2000 / 60])


def test_proactive_small_page_switch_still_rejects_missing_unique_order(monkeypatch) -> None:
    count = {"data": {"orders": {"data": {"total_count": 2}}}}
    responses = [
        count,
        _with_quota(_orders_page([_order_node("A")], more=True, cursor="next", count=2), 0),
        _with_quota(_orders_page([_order_node("A")], count=2), 0),
        count,
    ]
    calls = _scripted_post(
        monkeypatch,
        [_response(200, json.dumps(value)) for value in responses],
    )
    monkeypatch.setattr("based_inventory.shiphero.time.sleep", lambda _: None)

    with pytest.raises(OrdersPaginationUnstableError, match="total_count mismatch"):
        ShipHeroClient(token="secret", min_credits_floor=2000).fetch_orders_window(
            "2026-11-11T00:00:00"
        )

    page_calls = _order_page_calls(calls)
    assert "data(first: 10, after: $after)" in page_calls[1]["query"]
    assert page_calls[1]["variables"]["after"] == "next"


def test_low_credit_line_failure_still_stops_before_final_count(monkeypatch) -> None:
    first_three = [(f"line-{i}", "COMB", 1) for i in range(3)]
    calls, waits = _script_credit_fallback(
        monkeypatch,
        [
            _with_quota(
                _orders_page(
                    [_order_node("A", lines=_line_page(first_three, more=True, cursor="line-2"))],
                    count=1,
                ),
                0,
            ),
            _with_quota(
                _order_lines_page("A", _line_page([("line-2", "COMB", 1)])),
                0,
            ),
        ],
        initial_count=1,
    )

    with pytest.raises(RuntimeError, match="repeated line id"):
        ShipHeroClient(token="secret", min_credits_floor=2000).fetch_orders_window(
            "2026-11-11T00:00:00"
        )
    assert waits == pytest.approx([15, 15, 100 / 60, 100 / 60])
    assert len([call for call in calls if "total_count" in call[1]["json"]["query"]]) == 1


def test_credit_fallback_accepts_short_pages_and_dedupes_order_overlap(monkeypatch) -> None:
    calls, _ = _script_credit_fallback(
        monkeypatch,
        [
            _orders_page([_order_node("A")], more=True, cursor="one", count=3),
            _orders_page([_order_node("A"), _order_node("B")], more=True, cursor="two", count=3),
            _orders_page([_order_node("C")], count=3),
        ],
        initial_count=3,
    )

    result = ShipHeroClient(token="secret").fetch_orders_window("2026-11-11T00:00:00")

    assert [order["id"] for order in result] == ["A", "B", "C"]
    small_calls = _order_page_calls(calls)[3:]
    assert len(small_calls) == 3
    assert [call["variables"]["after"] for call in small_calls] == [None, "one", "two"]
    assert all("data(first: 10, after: $after)" in call["query"] for call in small_calls)


def test_credit_fallback_rejects_missing_unique_order_after_overlap(monkeypatch) -> None:
    _script_credit_fallback(
        monkeypatch,
        [
            _orders_page([_order_node("A")], more=True, cursor="one", count=2),
            _orders_page([_order_node("A")], count=2),
        ],
        initial_count=2,
    )

    with pytest.raises(OrdersPaginationUnstableError, match="total_count mismatch"):
        ShipHeroClient(token="secret").fetch_orders_window("2026-11-11T00:00:00")


def test_credit_fallback_preserves_max_pages_guard(monkeypatch) -> None:
    calls, _ = _script_credit_fallback(
        monkeypatch,
        [_orders_page([_order_node("A")], more=True, cursor="next", count=2)],
        initial_count=2,
    )

    with pytest.raises(RuntimeError, match="exceeded 1 pages"):
        ShipHeroClient(token="secret").fetch_orders_window("2026-11-11T00:00:00", max_pages=1)
    assert len([call for call in calls if "total_count" in call[1]["json"]["query"]]) == 1


def test_credit_fallback_keeps_count_change_signal(monkeypatch) -> None:
    _script_credit_fallback(
        monkeypatch,
        [_orders_page([_order_node("A")], count=1)],
        initial_count=1,
        final_count=2,
    )

    with pytest.raises(RuntimeError, match="orders total_count changed"):
        ShipHeroClient(token="secret").fetch_orders_window("2026-11-11T00:00:00")


def test_credit_fallback_still_fails_if_small_pages_cannot_get_credits(monkeypatch) -> None:
    calls, _ = _script_credit_fallback(
        monkeypatch,
        [_credit_shortage(5) for _ in range(13)],
        initial_count=1,
    )

    with pytest.raises(RuntimeError, match="^ShipHero GraphQL not enough credits$"):
        ShipHeroClient(token="secret").fetch_orders_window("2026-11-11T00:00:00")
    assert len(_order_page_calls(calls)) == 16
    assert len([call for call in calls if "total_count" in call[1]["json"]["query"]]) == 1


@pytest.mark.parametrize(
    ("failure", "error"),
    [
        ({"errors": [{"message": "unrelated GraphQL failure"}]}, "GraphQL error"),
        ({"errors": [{"message": "There are not enough credits"}]}, "not enough credits"),
        (
            {
                "errors": [
                    {
                        "code": 30,
                        "message": "operation requires too many credits",
                        "required_credits": 5000,
                    }
                ]
            },
            "credits limit",
        ),
    ],
)
def test_credit_fallback_does_not_switch_on_other_errors(monkeypatch, failure, error) -> None:
    count = {"data": {"orders": {"data": {"total_count": 1}}}}
    calls = _scripted_post(
        monkeypatch,
        [_response(200, json.dumps(value)) for value in (count, failure)],
    )

    with pytest.raises(RuntimeError, match=error):
        ShipHeroClient(token="secret").fetch_orders_window("2026-11-11T00:00:00")

    page_calls = _order_page_calls(calls)
    assert len(page_calls) == 1
    assert "data(first: 25, after: $after)" in page_calls[0]["query"]


def test_credit_fallback_keeps_http_retries_on_large_page(monkeypatch) -> None:
    count = {"data": {"orders": {"data": {"total_count": 1}}}}
    calls = _scripted_post(
        monkeypatch,
        [
            _response(200, json.dumps(count)),
            _response(503, "temporary outage", "text/html"),
            _response(200, json.dumps(_orders_page([_order_node("A")], count=1))),
            _response(200, json.dumps(count)),
        ],
    )
    waits = []
    monkeypatch.setattr("based_inventory.shiphero.time.sleep", waits.append)

    assert [
        order["id"]
        for order in ShipHeroClient(token="secret").fetch_orders_window("2026-11-11T00:00:00")
    ] == ["A"]
    page_calls = _order_page_calls(calls)
    assert len(page_calls) == 2
    assert all("data(first: 25, after: $after)" in call["query"] for call in page_calls)
    assert waits == [2]


def test_long_order_fetches_remaining_line_items_by_order_cursor(monkeypatch) -> None:
    client = ShipHeroClient(token="secret")
    calls = _script_client_pages(
        monkeypatch,
        client,
        [
            _orders_page(
                [_order_node("A", lines=_line_page([("COMB", 1)], more=True, cursor="line-1"))]
            ),
            _order_lines_page("A", _line_page([("GEL", 2)], cursor="line-2")),
        ],
    )

    result = client.fetch_orders_window("2026-11-11T00:00:00")

    assert [edge["node"]["sku"] for edge in result[0]["line_items"]["edges"]] == ["COMB", "GEL"]
    line_calls = [call for call in calls if "order(id:" in call[0]]
    assert len(line_calls) == 1
    assert line_calls[0][1] == {"order_id": "A", "line_after": "line-1"}
    assert "line_items(first: 15, after: $line_after)" in line_calls[0][0]


@pytest.mark.parametrize("total_lines", [6, 100, 300])
def test_long_order_exhausts_all_line_pages_up_to_300(monkeypatch, total_lines) -> None:
    client = ShipHeroClient(token="secret")
    all_lines = [(f"line-{i}", "COMB", 1) for i in range(total_lines)]
    tail = all_lines[5:]
    answers = [
        _orders_page(
            [_order_node("A", lines=_line_page(all_lines[:5], more=True, cursor="line-4"))],
            count=1,
        )
    ]
    tail_chunks = [tail[i : i + 15] for i in range(0, len(tail), 15)]
    for index, chunk in enumerate(tail_chunks):
        answers.append(
            _order_lines_page(
                "A",
                _line_page(
                    chunk,
                    more=index < len(tail_chunks) - 1,
                    cursor=chunk[-1][0],
                ),
            )
        )
    calls = _script_client_pages(monkeypatch, client, answers)

    result = client.fetch_orders_window("2026-11-11T00:00:00")

    assert [edge["node"]["id"] for edge in result[0]["line_items"]["edges"]] == [
        line[0] for line in all_lines
    ]
    line_calls = [call for call in calls if "order(id:" in call[0]]
    assert len(line_calls) == len(tail_chunks)
    assert all("line_items(first: 15, after: $line_after)" in query for query, _ in line_calls)
    assert client._ORDERS_LINE_ITEMS_MAX_PAGES == 300


@pytest.mark.parametrize("total_lines", [300, 301])
def test_long_order_handles_short_cursor_pages_without_partial_result(
    monkeypatch, total_lines
) -> None:
    client = ShipHeroClient(token="secret")
    all_lines = [(f"line-{i}", "COMB", 1) for i in range(total_lines)]
    answers = [
        _orders_page(
            [_order_node("A", lines=_line_page(all_lines[:1], more=True, cursor="line-0"))],
            count=1,
        )
    ]
    for index, line in enumerate(all_lines[1:], start=1):
        answers.append(
            _order_lines_page(
                "A",
                _line_page([line], more=index < total_lines - 1, cursor=line[0]),
            )
        )
    calls = _script_client_pages(monkeypatch, client, answers)

    if total_lines == 300:
        result = client.fetch_orders_window("2026-11-11T00:00:00")
        assert len(result[0]["line_items"]["edges"]) == 300
        assert len([query for query, _ in calls if "order(id:" in query]) == 299
        assert len([query for query, _ in calls if "total_count" in query]) == 2
    else:
        with pytest.raises(RuntimeError, match="exceeded 300 pages"):
            client.fetch_orders_window("2026-11-11T00:00:00")
        assert len([query for query, _ in calls if "total_count" in query]) == 1


def test_long_order_rejects_empty_first_line_page_with_more_data(monkeypatch) -> None:
    client = ShipHeroClient(token="secret")
    calls = _script_client_pages(
        monkeypatch,
        client,
        [_orders_page([_order_node("A", lines=_line_page(more=True, cursor="next"))])],
    )

    with pytest.raises(RuntimeError, match="line items empty page"):
        client.fetch_orders_window("2026-11-11T00:00:00")
    assert len([query for query, _ in calls if "order(id:" in query]) == 0


def test_long_order_rejects_301_lines_before_count_attestation(monkeypatch) -> None:
    client = ShipHeroClient(token="secret")
    all_lines = [(f"line-{i}", "COMB", 1) for i in range(301)]
    tail = all_lines[5:]
    answers = [
        _orders_page(
            [_order_node("A", lines=_line_page(all_lines[:5], more=True, cursor="line-4"))],
            count=1,
        )
    ]
    tail_chunks = [tail[i : i + 15] for i in range(0, len(tail), 15)]
    for index, chunk in enumerate(tail_chunks):
        answers.append(
            _order_lines_page(
                "A",
                _line_page(chunk, more=index < len(tail_chunks) - 1, cursor=chunk[-1][0]),
            )
        )
    calls = _script_client_pages(monkeypatch, client, answers)

    with pytest.raises(RuntimeError, match="exceeded 300 lines"):
        client.fetch_orders_window("2026-11-11T00:00:00")
    assert len([query for query, _ in calls if "total_count" in query]) == 1


def test_long_order_keeps_distinct_lines_with_same_sku(monkeypatch) -> None:
    client = ShipHeroClient(token="secret")
    _script_client_pages(
        monkeypatch,
        client,
        [
            _orders_page(
                [_order_node("A", lines=_line_page([("line-1", "COMB", 1)], more=True, cursor="a"))]
            ),
            _order_lines_page("A", _line_page([("line-2", "COMB", 2)])),
        ],
    )

    result = client.fetch_orders_window("2026-11-11T00:00:00")
    assert [edge["node"]["quantity"] for edge in result[0]["line_items"]["edges"]] == [1, 2]


def test_long_order_rejects_overlapping_line_id_across_cursor_pages(monkeypatch) -> None:
    client = ShipHeroClient(token="secret")
    _script_client_pages(
        monkeypatch,
        client,
        [
            _orders_page(
                [_order_node("A", lines=_line_page([("line-1", "COMB", 1)], more=True, cursor="a"))]
            ),
            _order_lines_page("A", _line_page([("line-1", "COMB", 1)], cursor="b")),
        ],
    )

    with pytest.raises(RuntimeError, match="repeated line id.*order A"):
        client.fetch_orders_window("2026-11-11T00:00:00")


@pytest.mark.parametrize(
    ("first_cursor", "followup_id", "followup_lines", "line_page_limit", "error"),
    [
        (None, "A", _line_page([("GEL", 1)]), 20, "cursor missing"),
        (
            "line-1",
            "A",
            _line_page([("GEL", 1)], more=True, cursor="line-1"),
            20,
            "cursor did not advance",
        ),
        (
            "line-1",
            "A",
            _line_page([("GEL", 1)], more=True, cursor="line-2"),
            2,
            "exceeded 2 pages",
        ),
        ("line-1", "B", _line_page([("GEL", 1)]), 20, "order id changed"),
        ("line-1", "A", _line_page(), 20, "empty page"),
    ],
)
def test_long_order_pagination_failures_never_return_partial_lines(
    monkeypatch, first_cursor, followup_id, followup_lines, line_page_limit, error
) -> None:
    client = ShipHeroClient(token="secret")
    monkeypatch.setattr(client, "_ORDERS_LINE_ITEMS_MAX_PAGES", line_page_limit)
    _script_client_pages(
        monkeypatch,
        client,
        [
            _orders_page(
                [_order_node("A", lines=_line_page([("COMB", 1)], more=True, cursor=first_cursor))]
            ),
            _order_lines_page(followup_id, followup_lines),
        ],
    )

    with pytest.raises(RuntimeError, match=error):
        client.fetch_orders_window("2026-11-11T00:00:00")


@pytest.mark.parametrize("orders_per_page", [1, 10])
def test_default_order_page_budget_covers_large_low_credit_day(monkeypatch, orders_per_page):
    # 2,001 small pages exceed the daily job's former 2,000-page ceiling.
    total = 2001 * orders_per_page
    client = ShipHeroClient(token="synthetic")
    fetched = 0
    page_calls = 0

    def execute(query, variables=None, **kwargs):
        nonlocal fetched, page_calls
        if "total_count" in query:
            return {"data": {"orders": {"data": {"total_count": total}}}}
        page_calls += 1
        end = min(fetched + orders_per_page, total)
        nodes = [_order_node(str(i)) for i in range(fetched, end)]
        fetched = end
        return _with_quota(_orders_page(nodes, more=fetched < total, cursor=str(fetched)), 0)

    monkeypatch.setattr(client, "_execute", execute)
    monkeypatch.setattr("based_inventory.shiphero.time.sleep", lambda _: None)
    result = client.fetch_orders_window("2026-11-30T00:00:00")
    assert len(result) == total
    assert page_calls == 2001


def test_automatic_page_budget_still_bounds_duplicate_only_pages(monkeypatch):
    client = ShipHeroClient(token="synthetic")
    calls = 0

    def execute(query, variables=None, **kwargs):
        nonlocal calls
        if "total_count" in query:
            return {"data": {"orders": {"data": {"total_count": 1}}}}
        calls += 1
        return _orders_page([_order_node("same")], more=True, cursor=str(calls))

    monkeypatch.setattr(client, "_execute", execute)
    monkeypatch.setattr("based_inventory.shiphero.time.sleep", lambda _: None)
    with pytest.raises(RuntimeError, match="pagination exceeded"):
        client.fetch_orders_window("2026-11-30T00:00:00")
    assert calls <= 501
