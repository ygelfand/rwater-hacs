"""Client for the Regional Water Authority customer portal.

myaccount.rwater.com is an Itineris UMAX Customer Self-Service instance sitting behind
an Azure AD B2C custom policy. There is no documented API and no password grant (the
policy rejects `grant_type=password`), so authentication replays the interactive
browser journey:

1. GET /session/signin                     -> redirects to B2C, page carries csrf/transId
2. POST {b2c}/{tenant}/SelfAsserted        -> submits signInName + password
3. GET  {b2c}/{tenant}/api/{api}/confirmed -> returns an OIDC form_post
4. POST that form to /signin-oidc          -> sets the portal session cookie
5. GET /Session/GetAuthTokenForCurrentUser -> mints the Itineris bearer (900s)

The session cookie is the durable credential: step 5 can be repeated to mint a fresh
bearer without redoing steps 1-4, so a full re-login only happens once the cookie dies.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import json
import logging
import re
from dataclasses import dataclass
from datetime import UTC, date, datetime
from typing import Any
from urllib.parse import quote

from aiohttp import ClientError, ClientResponseError, ClientSession
from yarl import URL

from .const import API_HOST, PORTAL_HOST, TOKEN_LIFETIME_MARGIN

_LOGGER = logging.getLogger(__name__)

_SETTINGS_RE = re.compile(r"SETTINGS\s*=\s*\{")
_FORM_ACTION_RE = re.compile(r"<form[^>]*action=[\"']([^\"']+)[\"']", re.I)
_HIDDEN_INPUT_RE = re.compile(
    r"<input[^>]*name=[\"']([^\"']+)[\"'][^>]*value=[\"']([^\"']*)[\"']", re.I
)

USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/151.0.0.0 Safari/537.36"
)


class RWaterError(Exception):
    """Base error."""


class RWaterAuthError(RWaterError):
    """Credentials were rejected."""


class RWaterMfaRequired(RWaterError):
    """The B2C policy demanded a step this client cannot satisfy."""


class RWaterConnectionError(RWaterError):
    """The portal or API could not be reached."""


@dataclass(frozen=True, kw_only=True)
class Register:
    """One billable register on one meter -- the thing usage is reported for."""

    account_id: str
    account_name: str
    service_id: str
    service_type: str
    meter_id: str
    meter_serial: str
    meter_description: str
    register_id: str
    unit: str
    min_date: date | None

    @property
    def key(self) -> str:
        """Stable identifier used for entity unique ids and statistic ids."""
        return f"{self.account_id}_{self.service_id}_{self.meter_id}_{self.register_id}"


@dataclass(frozen=True, kw_only=True)
class HourlyBucket:
    """A single hour of consumption."""

    start: datetime
    value: float
    is_estimate: bool


def _decode_jwt_payload(token: str) -> dict[str, Any]:
    try:
        part = token.split(".")[1]
        part += "=" * (-len(part) % 4)
        return json.loads(base64.urlsafe_b64decode(part))
    except (IndexError, ValueError, binascii.Error) as err:
        raise RWaterAuthError(f"malformed bearer token: {err}") from err


def _extract_settings(html: str) -> dict[str, Any]:
    """Pull the balanced ``SETTINGS = {...}`` object out of the B2C login page."""
    match = _SETTINGS_RE.search(html)
    if not match:
        return {}
    try:
        settings, _ = json.JSONDecoder().raw_decode(html, match.end() - 1)
    except ValueError:
        return {}
    return settings if isinstance(settings, dict) else {}


def _parse_label_hour(label: str) -> int | None:
    """Turn ``"1:00 PM-1:59 PM"`` into ``13``.

    The bucket's position in the array is not usable as the hour: a partial day comes
    back short, and DST days are 23 or 25 hours long.
    """
    match = re.match(r"\s*(\d{1,2}):(\d{2})\s*(AM|PM)", label, re.I)
    if not match:
        return None
    hour = int(match.group(1)) % 12
    if match.group(3).upper() == "PM":
        hour += 12
    return hour


class RWaterClient:
    """Authenticated access to the rwater customer portal."""

    def __init__(self, session: ClientSession, username: str, password: str) -> None:
        self._session = session
        self._username = username
        self._password = password
        self._token: str | None = None
        self._token_expires: datetime | None = None
        self._user_id: str | None = None
        self._lock = asyncio.Lock()

    @property
    def user_id(self) -> str | None:
        """The portal's own user id, used as the config entry unique id."""
        return self._user_id

    # ---------------------------------------------------------------- authentication

    async def async_login(self) -> None:
        """Run the full Azure AD B2C journey and establish the portal session."""
        try:
            async with self._session.get(
                f"{PORTAL_HOST}/session/signin", allow_redirects=True
            ) as resp:
                resp.raise_for_status()
                login_url = str(resp.url)
                page = await resp.text()
        except ClientError as err:
            raise RWaterConnectionError(f"could not reach the portal: {err}") from err

        config = _extract_settings(page)
        if not config:
            raise RWaterAuthError(
                "could not read the sign-in page; the portal layout may have changed"
            )

        try:
            csrf = config["csrf"]
            trans_id = config["transId"]
            policy = config["hosts"]["policy"]
            tenant = config["hosts"]["tenant"]
            api_name = config["api"]
        except KeyError as err:
            raise RWaterAuthError(f"sign-in page missing {err}") from err

        b2c = URL(login_url).origin()
        tx = quote(trans_id, safe="=")

        # '=' inside transId/csrf is significant to B2C; pass the query pre-encoded.
        try:
            async with self._session.post(
                URL(f"{b2c}{tenant}/SelfAsserted?tx={tx}&p={policy}", encoded=True),
                data={
                    "request_type": "RESPONSE",
                    "signInName": self._username,
                    "password": self._password,
                },
                headers={
                    "X-CSRF-TOKEN": csrf,
                    "X-Requested-With": "XMLHttpRequest",
                    "Referer": login_url,
                    "Origin": str(b2c),
                },
            ) as resp:
                try:
                    body = await resp.json(content_type=None)
                except ValueError as err:
                    raise RWaterAuthError(
                        "the sign-in endpoint returned a page instead of a result; "
                        f"the portal may have changed (HTTP {resp.status}, "
                        f"{resp.headers.get('Content-Type')})"
                    ) from err
        except ClientError as err:
            raise RWaterConnectionError(f"sign-in request failed: {err}") from err

        if str(body.get("status")) != "200":
            message = body.get("message") or "the portal rejected the credentials"
            raise RWaterAuthError(message)

        confirm_url = URL(
            f"{b2c}{tenant}/api/{api_name}/confirmed"
            f"?rememberMe=false&csrf_token={quote(csrf, safe='')}"
            f"&tx={tx}&p={policy}",
            encoded=True,
        )
        try:
            async with self._session.get(confirm_url, headers={"Referer": login_url}) as resp:
                resp.raise_for_status()
                confirmed = await resp.text()
        except ClientError as err:
            raise RWaterConnectionError(f"sign-in confirmation failed: {err}") from err

        action_match = _FORM_ACTION_RE.search(confirmed)
        fields = dict(_HIDDEN_INPUT_RE.findall(confirmed))
        if not action_match or "id_token" not in fields:
            if "SelfAsserted" in confirmed or "verification" in confirmed.lower():
                raise RWaterMfaRequired(
                    "the account now requires an additional verification step, which "
                    "this integration cannot complete automatically"
                )
            raise RWaterAuthError("unexpected response after sign-in")

        try:
            async with self._session.post(
                action_match.group(1), data=fields, headers={"Referer": login_url}
            ) as resp:
                resp.raise_for_status()
        except ClientError as err:
            raise RWaterConnectionError(f"could not open the portal session: {err}") from err

        await self._async_mint_token()

    async def _async_mint_token(self) -> str:
        """Exchange the portal session cookie for a fresh bearer token."""
        try:
            async with self._session.get(
                f"{PORTAL_HOST}/Session/GetAuthTokenForCurrentUser",
                headers={
                    "Accept": "application/json, text/plain, */*",
                    "Referer": f"{PORTAL_HOST}/",
                },
            ) as resp:
                if resp.status in (401, 403):
                    raise RWaterAuthError("portal session is no longer valid")
                resp.raise_for_status()
                raw = (await resp.text()).strip()
        except ClientResponseError as err:
            raise RWaterConnectionError(f"could not mint a token: {err}") from err
        except ClientError as err:
            raise RWaterConnectionError(f"could not mint a token: {err}") from err

        token = raw[1:-1] if raw.startswith('"') and raw.endswith('"') else raw
        if token.count(".") != 2:
            # An unauthenticated request is answered with the SPA shell, not a 401.
            raise RWaterAuthError("portal session is no longer valid")

        payload = _decode_jwt_payload(token)
        self._token = token
        self._user_id = payload.get("UserId") or payload.get("nameid")
        if exp := payload.get("exp"):
            self._token_expires = datetime.fromtimestamp(exp, UTC)
        _LOGGER.debug("Minted bearer token valid until %s", self._token_expires)
        return token

    async def _async_token(self) -> str:
        """Return a usable bearer token, refreshing or re-authenticating as needed."""
        async with self._lock:
            if self._token and self._token_expires:
                remaining = self._token_expires - datetime.now(UTC)
                if remaining > TOKEN_LIFETIME_MARGIN:
                    return self._token

            if self._token is not None:
                # The cookie usually outlives the token.
                try:
                    return await self._async_mint_token()
                except RWaterAuthError:
                    _LOGGER.debug("Portal session expired; signing in again")

            await self.async_login()
            if not self._token:
                raise RWaterAuthError("sign-in did not produce a token")
            return self._token

    # ------------------------------------------------------------------------- calls

    async def _async_api_get(self, path: str, **params: Any) -> Any:
        token = await self._async_token()
        for attempt in (1, 2):
            try:
                async with self._session.get(
                    f"{API_HOST}{path}",
                    params={k: v for k, v in params.items() if v is not None},
                    headers={
                        "Authorization": f"Bearer {token}",
                        "Accept": "application/json, text/plain, */*",
                        "Origin": PORTAL_HOST,
                        "Referer": f"{PORTAL_HOST}/",
                        "User-Agent": USER_AGENT,
                    },
                ) as resp:
                    if resp.status in (401, 403) and attempt == 1:
                        # Token rejected early; force a re-mint and retry once.
                        self._token = None
                        self._token_expires = None
                        token = await self._async_token()
                        continue
                    resp.raise_for_status()
                    return await resp.json(content_type=None)
            except ClientResponseError as err:
                raise RWaterConnectionError(f"{path} failed: {err.status}") from err
            except ClientError as err:
                raise RWaterConnectionError(f"{path} failed: {err}") from err
        raise RWaterAuthError("token was rejected twice")

    async def async_discover(self) -> list[Register]:
        """Walk entity -> account -> service -> meter -> register.

        Everything is discovered; no identifier is hardcoded, so meters added to the
        account later are picked up on the next refresh.
        """
        registers: list[Register] = []
        summary = await self._async_api_get("/api/registeredentity/getsummarydata")

        for entity in summary or []:
            for account in entity.get("accountsData") or []:
                account_id = account.get("id")
                if not account_id:
                    continue
                services = await self._async_api_get(
                    "/api/account/getSortedServices",
                    accountId=account_id,
                    includeUnmetered="false",
                    includeServicesWithMeteredParent="false",
                    excludeRelatedServicesTypeInterPremises="false",
                    productSwitch="false",
                )
                for service in services or []:
                    service_id = service.get("serviceId")
                    if not service_id:
                        continue
                    filters = await self._async_api_get(
                        "/api/account/GetExtendedDailyUsageFilterData",
                        accountId=account_id,
                        serviceId=service_id,
                    )
                    min_date = None
                    if raw_min := (filters or {}).get("minDate"):
                        try:
                            min_date = datetime.fromisoformat(raw_min).date()
                        except ValueError:
                            min_date = None
                    for meter in (filters or {}).get("meters") or []:
                        if meter.get("isActive") is False:
                            continue
                        for register in meter.get("registers") or []:
                            if register.get("isActive") is False:
                                continue
                            registers.append(
                                Register(
                                    account_id=str(account_id),
                                    account_name=account.get("name") or str(account_id),
                                    service_id=str(service_id),
                                    service_type=service.get("serviceType") or "WATER",
                                    meter_id=str(meter.get("id")),
                                    meter_serial=str(meter.get("serialId") or ""),
                                    meter_description=meter.get("description") or "",
                                    register_id=str(register.get("id")),
                                    unit=register.get("unitOfMeasureId") or "CF",
                                    min_date=min_date,
                                )
                            )
        return registers

    async def async_hourly_usage(
        self, register: Register, day: date, tzinfo: Any
    ) -> list[HourlyBucket]:
        """Fetch one day of hourly consumption.

        ``periodFromDate`` is JavaScript's ``Date.toDateString()`` output, e.g.
        ``"Wed Aug 19 2026"``.
        """
        data = await self._async_api_get(
            "/api/account/GetExtendedDailyUsageGraphData",
            accountId=register.account_id,
            serviceId=register.service_id,
            meterId=register.meter_id,
            graphTypeId="HourlyDay",
            includeWeatherOverlay="false",
            periodFromDate=day.strftime("%a %b %d %Y"),
            registerId=register.register_id,
            compareRange="None",
        )

        buckets: list[HourlyBucket] = []
        for entry in (data or {}).get("consumption") or []:
            if entry.get("isNoRead"):
                # Genuinely missing, as opposed to a real zero.
                continue
            hour = _parse_label_hour(entry.get("label") or "")
            if hour is None:
                continue
            period = entry.get("timePeriod") or day.strftime("%Y/%m/%d")
            try:
                bucket_day = datetime.strptime(period, "%Y/%m/%d").date()
            except ValueError:
                bucket_day = day
            try:
                start = datetime(
                    bucket_day.year,
                    bucket_day.month,
                    bucket_day.day,
                    hour,
                    tzinfo=tzinfo,
                )
            except ValueError:
                continue
            buckets.append(
                HourlyBucket(
                    start=start,
                    value=float(entry.get("value") or 0.0),
                    is_estimate=bool(entry.get("isEstimate")),
                )
            )
        buckets.sort(key=lambda bucket: bucket.start)
        return buckets

    async def async_latest_meter_reading(self, register: Register) -> tuple[float, datetime] | None:
        """Return the most recent billed meter index, which is a true cumulative total."""
        data = await self._async_api_get(
            "/api/account/getMeterReadings",
            accountId=register.account_id,
            serviceId=register.service_id,
        )
        best: tuple[float, datetime] | None = None
        for reading in (data or {}).get("readings") or []:
            if reading.get("meter") != register.meter_id:
                continue
            raw_date, raw_read = reading.get("date"), reading.get("read")
            if raw_date is None or raw_read is None:
                continue
            try:
                when = datetime.fromisoformat(raw_date)
            except ValueError:
                continue
            if best is None or when > best[1]:
                best = (float(raw_read), when)
        return best
