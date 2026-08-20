"""Tests for the payload parsing in api.py.

api.py deliberately has no Home Assistant imports, so it is loaded by path here and
these tests run under a plain interpreter:

    python3 tests/test_parsing.py
"""

from __future__ import annotations

import asyncio
import importlib.util
import sys
import types
from datetime import date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

COMPONENT = Path(__file__).resolve().parents[1] / "custom_components" / "rwater"
EASTERN = ZoneInfo("America/New_York")


def _load():
    """Load const+api as a synthetic package so relative imports resolve."""
    package = types.ModuleType("rwater_under_test")
    package.__path__ = [str(COMPONENT)]
    sys.modules["rwater_under_test"] = package
    loaded = {}
    for name in ("const", "api"):
        spec = importlib.util.spec_from_file_location(
            f"rwater_under_test.{name}", COMPONENT / f"{name}.py"
        )
        module = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = module
        spec.loader.exec_module(module)
        loaded[name] = module
    return loaded["api"]


api = _load()

FAILURES: list[str] = []


def check(name: str, condition: bool, detail: str = "") -> None:
    if condition:
        print(f"  ok   {name}")
    else:
        print(f"  FAIL {name} {detail}")
        FAILURES.append(name)


def bucket(label: str, value: float, day: str = "2026/08/19", **extra):
    payload = {
        "label": label,
        "value": value,
        "timePeriod": day,
        "isNoRead": False,
        "isEstimate": False,
    }
    payload.update(extra)
    return payload


class FakeClient(api.RWaterClient):
    """Client with the network replaced by a canned payload."""

    def __init__(self, payload):
        super().__init__(session=None, username="u", password="p")
        self._payload = payload
        self.calls: list[dict] = []

    async def _async_api_get(self, path, **params):
        self.calls.append({"path": path, **params})
        return self._payload


REGISTER = api.Register(
    account_id="ACC1",
    account_name="Test Account",
    service_id="SVC1",
    service_type="WATER",
    meter_id="MET1",
    meter_serial="SER1",
    meter_description="Test meter",
    register_id="REG1",
    unit="CF",
    min_date=date(2022, 1, 1),
)


def test_label_hours():
    print("\nlabel -> hour")
    cases = {
        "12:00 AM-12:59 AM": 0,
        "1:00 AM-1:59 AM": 1,
        "11:00 AM-11:59 AM": 11,
        "12:00 PM-12:59 PM": 12,
        "1:00 PM-1:59 PM": 13,
        "11:00 PM-11:59 PM": 23,
    }
    for label, expected in cases.items():
        got = api._parse_label_hour(label)
        check(f"{label!r} -> {expected}", got == expected, f"got {got}")
    check("garbage -> None", api._parse_label_hour("not a time") is None)


def test_extract_settings():
    print("\nSETTINGS extraction")
    page = (
        '<script>var x=1; SETTINGS = {"csrf":"abc","hosts":{"policy":"P1",'
        '"tenant":"/t"},"api":"CombinedSigninAndSignup","transId":'
        '"StateProperties=eyJ9","nested":{"deep":{"k":"}"}}}; more()</script>'
    )
    cfg = api._extract_settings(page)
    check("csrf", cfg.get("csrf") == "abc", str(cfg))
    check("policy", cfg.get("hosts", {}).get("policy") == "P1")
    check("transId keeps '='", cfg.get("transId") == "StateProperties=eyJ9")
    check("brace inside string handled", cfg.get("nested", {}).get("deep") == {"k": "}"})
    check("absent -> empty", api._extract_settings("<html></html>") == {})


def test_full_day():
    print("\nfull 24-hour day")
    hours = [
        "12:00 AM-12:59 AM",
        "1:00 AM-1:59 AM",
        "2:00 AM-2:59 AM",
        "3:00 AM-3:59 AM",
        "4:00 AM-4:59 AM",
        "5:00 AM-5:59 AM",
        "6:00 AM-6:59 AM",
        "7:00 AM-7:59 AM",
        "8:00 AM-8:59 AM",
        "9:00 AM-9:59 AM",
        "10:00 AM-10:59 AM",
        "11:00 AM-11:59 AM",
        "12:00 PM-12:59 PM",
        "1:00 PM-1:59 PM",
        "2:00 PM-2:59 PM",
        "3:00 PM-3:59 PM",
        "4:00 PM-4:59 PM",
        "5:00 PM-5:59 PM",
        "6:00 PM-6:59 PM",
        "7:00 PM-7:59 PM",
        "8:00 PM-8:59 PM",
        "9:00 PM-9:59 PM",
        "10:00 PM-10:59 PM",
        "11:00 PM-11:59 PM",
    ]
    values = [0, 0, 0, 0, 2, 0, 12, 6, 3, 0, 1, 0, 0, 4, 0, 0, 2, 0, 0, 5, 0, 0, 1, 0]
    payload = {"consumption": [bucket(h, v) for h, v in zip(hours, values, strict=True)]}

    client = FakeClient(payload)
    got = asyncio.run(client.async_hourly_usage(REGISTER, date(2026, 8, 19), EASTERN))
    check("24 buckets", len(got) == 24, f"got {len(got)}")
    check("total 36", sum(b.value for b in got) == 36.0)
    check("starts unique", len({b.start for b in got}) == 24)
    check("sorted", got == sorted(got, key=lambda b: b.start))
    check(
        "first is local midnight",
        got[0].start == datetime(2026, 8, 19, 0, tzinfo=EASTERN),
        str(got[0].start),
    )
    check(
        "6 AM bucket is 12",
        next(b.value for b in got if b.start.hour == 6) == 12.0,
    )
    check(
        "periodFromDate is toDateString format",
        client.calls[0]["periodFromDate"] == "Wed Aug 19 2026",
        client.calls[0]["periodFromDate"],
    )
    check("graph type", client.calls[0]["graphTypeId"] == "HourlyDay")


def test_partial_day():
    print("\npartial day (the API truncates rather than padding)")
    payload = {
        "consumption": [
            bucket("12:00 AM-12:59 AM", 0.0, "2026/08/20"),
            bucket("1:00 AM-1:59 AM", 0.0, "2026/08/20"),
        ]
    }
    got = asyncio.run(FakeClient(payload).async_hourly_usage(REGISTER, date(2026, 8, 20), EASTERN))
    check("2 buckets kept", len(got) == 2, f"got {len(got)}")
    check("real zeros preserved", [b.value for b in got] == [0.0, 0.0])


def test_noread_and_estimate():
    print("\nno-read vs estimate")
    payload = {
        "consumption": [
            bucket("12:00 AM-12:59 AM", 0.0),
            bucket("1:00 AM-1:59 AM", 0.0, isNoRead=True),
            bucket("2:00 AM-2:59 AM", 7.0, isEstimate=True),
        ]
    }
    got = asyncio.run(FakeClient(payload).async_hourly_usage(REGISTER, date(2026, 8, 19), EASTERN))
    check("no-read dropped", len(got) == 2, f"got {len(got)}")
    check("no 1 AM", all(b.start.hour != 1 for b in got))
    check("estimate kept and flagged", got[-1].is_estimate is True)
    check("estimate value", got[-1].value == 7.0)


def test_dst_days():
    print("\nDST transitions")
    # Spring forward: the API omits the hour that does not exist locally.
    spring = ["12:00 AM-12:59 AM", "1:00 AM-1:59 AM"] + [
        f"{h}:00 AM-{h}:59 AM" for h in range(3, 12)
    ]
    payload = {"consumption": [bucket(h, 1.0, "2026/03/08") for h in spring]}
    got = asyncio.run(FakeClient(payload).async_hourly_usage(REGISTER, date(2026, 3, 8), EASTERN))
    check("no 2 AM invented", all(b.start.hour != 2 for b in got))
    check("all distinct instants", len({b.start.timestamp() for b in got}) == len(got))

    # Position in the array is not the hour, so a short day must not shift.
    check(
        "3 AM stays 3 AM",
        any(b.start.hour == 3 for b in got),
        str([b.start.hour for b in got]),
    )


def test_meter_reading():
    print("\nlatest meter reading")
    payload = {
        "readings": [
            {"meter": "MET1", "date": "2026-05-01T12:00:00", "read": 1000.0},
            {"meter": "MET1", "date": "2026-07-01T12:00:00", "read": 3000.0},
            {"meter": "MET1", "date": "2026-06-01T12:00:00", "read": 2000.0},
            {"meter": "OTHER", "date": "2026-08-15T12:00:00", "read": 999999.0},
        ]
    }
    got = asyncio.run(FakeClient(payload).async_latest_meter_reading(REGISTER))
    check("picks newest", got is not None and got[0] == 3000.0, str(got))
    check("ignores other meters", got is not None and got[0] != 999999.0)
    check("date parsed", got is not None and got[1].month == 7)

    empty = asyncio.run(FakeClient({"readings": []}).async_latest_meter_reading(REGISTER))
    check("no readings -> None", empty is None)


def test_jwt_decode():
    print("\nJWT payload decode")
    import base64
    import json

    body = {"exp": 1700000900, "iat": 1700000000, "UserId": "abc-123"}
    raw = base64.urlsafe_b64encode(json.dumps(body).encode()).decode().rstrip("=")
    token = f"header.{raw}.signature"
    got = api._decode_jwt_payload(token)
    check("exp", got["exp"] == 1700000900)
    check("900s lifetime", got["exp"] - got["iat"] == 900)
    try:
        api._decode_jwt_payload("not-a-token")
        check("malformed raises", False, "no exception")
    except api.RWaterAuthError:
        check("malformed raises", True)


if __name__ == "__main__":
    for test in (
        test_label_hours,
        test_extract_settings,
        test_full_day,
        test_partial_day,
        test_noread_and_estimate,
        test_dst_days,
        test_meter_reading,
        test_jwt_decode,
    ):
        test()
    print()
    if FAILURES:
        print(f"{len(FAILURES)} failure(s): {', '.join(FAILURES)}")
        sys.exit(1)
    print("all parsing tests passed")
