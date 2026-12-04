from unittest.mock import Mock

import pytest

from based_inventory.pipeline.google_api import GoogleAPI, GoogleAPIError


def response(status, payload):
    result = Mock(status_code=status)
    result.json.return_value = payload
    return result


def test_token_refresh_and_429_retry_do_not_log_provider_secrets():
    session = Mock()
    session.post.return_value = response(200, {"access_token": "private-token", "expires_in": 3600})
    session.request.side_effect = [response(429, {}), response(200, {"values": [[4]]})]
    api = GoogleAPI("id", "secret", "refresh", session=session, sleep=Mock())
    assert api.values(
        "1vI9dM06MtptojGSxBAfNqOu0l0ZPyAGj0-D88ZF82eY", "'Verified Sales History'!A1"
    ) == [[4]]
    assert session.request.call_count == 2


def test_tracked_google_write_records_attempts_and_does_not_retry_an_ambiguous_response():
    session = Mock()
    session.post.return_value = response(200, {"access_token": "synthetic"})
    attempts = []

    def write(*args, **kwargs):
        assert len(attempts) == session.request.call_count
        return response(429 if len(attempts) == 1 else 504, {})

    session.request.side_effect = write
    api = GoogleAPI("id", "secret", "refresh", session=session, sleep=Mock())
    with pytest.raises(GoogleAPIError, match="HTTP 504"):
        api.request(
            "POST",
            "https://sheets.googleapis.com/v4/spreadsheets/test:batchUpdate",
            before_send=lambda: attempts.append("saved"),
        )
    assert attempts == ["saved", "saved"]


def test_protected_files_and_canonical_formula_cells_cannot_be_written():
    api = GoogleAPI("id", "secret", "refresh", session=Mock())
    with pytest.raises(ValueError, match="write allowlist"):
        api.batch("1lbWCa0FxTxk4tFFrre3oiBi8QKVifP4mSsVVRF3B2P8", [])
    with pytest.raises(ValueError, match="formula-derived"):
        api.batch(
            "1vI9dM06MtptojGSxBAfNqOu0l0ZPyAGj0-D88ZF82eY",
            [{"updateCells": {"start": {"sheetId": 2106291003}}}],
        )


def test_failed_refresh_error_does_not_echo_secret_response():
    session = Mock()
    session.post.return_value = response(400, {"error_description": "refresh-secret"})
    with pytest.raises(GoogleAPIError) as error:
        GoogleAPI("id", "secret", "refresh", session=session).values("file", "A1")
    assert "secret" not in str(error.value)


def test_existing_formulas_are_not_replaced_by_source_values():
    api = GoogleAPI("id", "secret", "refresh", session=Mock())
    api.metadata = Mock(
        return_value={
            "sheets": [{"properties": {"sheetId": 1740410291, "title": "Rolling7Demand"}}]
        }
    )
    api.cells = Mock(
        return_value={
            "sheets": [
                {
                    "properties": {"sheetId": 1740410291},
                    "data": [
                        {
                            "startRow": 7,
                            "startColumn": 19,
                            "rowData": [
                                {"values": [{"userEnteredValue": {"formulaValue": "=SUM(A1:A7)"}}]}
                            ],
                        }
                    ],
                }
            ]
        }
    )
    api.json = Mock()
    with pytest.raises(ValueError, match="formula"):
        api.batch(
            "1vI9dM06MtptojGSxBAfNqOu0l0ZPyAGj0-D88ZF82eY",
            [
                {
                    "updateCells": {
                        "start": {"sheetId": 1740410291, "rowIndex": 7, "columnIndex": 19},
                        "rows": [{"values": [{"userEnteredValue": {"numberValue": 0}}]}],
                        "fields": "userEnteredValue",
                    }
                }
            ],
        )
    api.json.assert_not_called()


def test_range_tail_clear_cannot_bypass_formula_preflight():
    api = GoogleAPI("id", "secret", "refresh", session=Mock())
    api.metadata = Mock(
        return_value={"sheets": [{"properties": {"sheetId": 1740410293, "title": "Amazon Sales"}}]}
    )
    api.cells = Mock(
        return_value={
            "sheets": [
                {
                    "properties": {"sheetId": 1740410293},
                    "data": [
                        {
                            "startRow": 2,
                            "startColumn": 0,
                            "rowData": [
                                {"values": [{"userEnteredValue": {"formulaValue": "=A1"}}]}
                            ],
                        }
                    ],
                }
            ]
        }
    )
    api.json = Mock()
    with pytest.raises(ValueError, match="formula"):
        api.batch(
            "1vI9dM06MtptojGSxBAfNqOu0l0ZPyAGj0-D88ZF82eY",
            [
                {
                    "updateCells": {
                        "range": {
                            "sheetId": 1740410293,
                            "startRowIndex": 1,
                            "endRowIndex": 3,
                            "startColumnIndex": 0,
                            "endColumnIndex": 5,
                        },
                        "rows": [{"values": [{"userEnteredValue": {"numberValue": 1}}]}],
                        "fields": "userEnteredValue",
                    }
                }
            ],
        )
    api.json.assert_not_called()


def test_platform_tab_creation_cannot_touch_owner_files_or_reuse_owner_title():
    from based_inventory.pipeline.platform_trackers import TABS

    api = GoogleAPI("id", "secret", "refresh", session=Mock())
    api.json = Mock()
    with pytest.raises(ValueError, match="allowlist"):
        api.platform_write(
            "1lbWCa0FxTxk4tFFrre3oiBi8QKVifP4mSsVVRF3B2P8",
            1740410295,
            "Daily SKU Sales",
            [["data"]],
        )
    file, tab_id, title, _ = TABS[0]
    api.metadata = Mock(return_value={"sheets": [{"properties": {"sheetId": 999, "title": title}}]})
    with pytest.raises(ValueError, match="identity"):
        api.platform_write(file, tab_id, title, [["data"]])
    api.json.assert_not_called()


def test_real_platform_adapter_creates_only_owned_tab_and_clears_old_tail():
    from based_inventory.pipeline.platform_trackers import TABS

    api = GoogleAPI("id", "secret", "refresh", session=Mock())
    file, tab_id, title, _ = TABS[0]
    tabs = {}
    rows = []

    def metadata(spreadsheet):
        assert spreadsheet == file
        return {"sheets": [{"properties": props} for props in tabs.values()]}

    def apply(method, url, *, json):
        nonlocal rows
        for request in json["requests"]:
            if "addSheet" in request:
                props = request["addSheet"]["properties"]
                assert props["sheetId"] == tab_id and props["title"] == title
                tabs[tab_id] = props
            elif "updateCells" in request:
                update = request["updateCells"]
                assert update["range"]["sheetId"] == tab_id
                assert update["range"]["endRowIndex"] == 5000
                rows = [
                    [
                        next(iter(c["userEnteredValue"].values()))
                        if "userEnteredValue" in c
                        else ""
                        for c in row["values"]
                    ]
                    for row in update["rows"]
                ]
        return {}

    api.metadata = metadata
    api.json = apply
    api.values = lambda spreadsheet, a1: rows
    api.cells = lambda spreadsheet, ranges: {
        "sheets": [{"properties": {"sheetId": tab_id}, "data": []}]
    }
    api.platform_write(file, tab_id, title, [["Exact text", 42], ["n/a", 0]])
    assert api.platform_read(file, tab_id, title) == [["Exact text", 42], ["n/a", 0]]
    api.platform_write(file, tab_id, title, [["shorter", 3]])
    assert api.platform_read(file, tab_id, title) == [["shorter", 3]]
    assert len(tabs) == 1


def test_sheets_calls_are_paced_below_per_minute_allowance():
    class Clock:
        now = 0.0

        def sleep(self, seconds):
            self.now += seconds

    clock = Clock()
    timestamps = []
    session = Mock()
    session.post.return_value = response(200, {"access_token": "synthetic"})

    def request(*args, **kwargs):
        timestamps.append(clock.now)
        return response(200, {})

    session.request.side_effect = request
    api = GoogleAPI(
        "id", "secret", "refresh", session=session, sleep=clock.sleep, clock=lambda: clock.now
    )
    for _ in range(80):
        api.json("GET", "https://sheets.googleapis.com/v4/spreadsheets/synthetic")
    assert (
        max(
            sum(start <= timestamp < start + 60 for timestamp in timestamps) for start in timestamps
        )
        <= 55
    )


def test_429_waits_through_a_full_quota_reset_and_stops_retrying():
    class Clock:
        now = 0.0

        def sleep(self, seconds):
            self.now += seconds

    clock = Clock()
    session = Mock()
    session.post.return_value = response(200, {"access_token": "synthetic"})

    def request(*args, **kwargs):
        return response(429, {}) if clock.now < 60 else response(200, {"ready": True})

    session.request.side_effect = request
    api = GoogleAPI(
        "id",
        "secret",
        "refresh",
        session=session,
        sleep=clock.sleep,
        clock=lambda: clock.now,
        jitter=lambda: 0,
    )
    assert api.json("GET", "https://sheets.googleapis.com/v4/spreadsheets/synthetic") == {
        "ready": True
    }
    assert 60 <= clock.now < 70
    session.request.side_effect = None
    session.request.return_value = response(429, {})
    with pytest.raises(GoogleAPIError):
        api.json("GET", "https://sheets.googleapis.com/v4/spreadsheets/synthetic")
