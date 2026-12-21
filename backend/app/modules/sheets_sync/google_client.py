"""Google Sheets REST client for the Outly service account (ADR-0024 D1, D6).

google-auth signs the service-account assertion and keeps the token until it
expires; its HTTP transport here is a small adapter over httpx, so neither
`requests` nor the Google API client library is needed. The key never leaves
this module: it is not logged, not put in errors, and only `client_email` is
exposed.
"""

from __future__ import annotations

import base64
import binascii
import json
import logging
import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any, Protocol

import httpx
from google.auth import exceptions as google_exceptions
from google.auth import transport as google_transport
from google.oauth2 import service_account

from app.core.config import Settings

logger = logging.getLogger(__name__)

SCOPES = ("https://www.googleapis.com/auth/spreadsheets",)
_API = "https://sheets.googleapis.com/v4/spreadsheets"
MAX_ATTEMPTS = 4
_TIMEOUT_SECONDS = 30.0
DATE_PATTERN = "dd-mmm-yyyy"  # 17-Dec-2026


class SheetsError(Exception):
    """A classified Sheets failure. `message` is safe to show to users."""

    def __init__(self, code: str, message: str, *, transient: bool = False) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.transient = transient


class SheetsClient(Protocol):
    def sheet_titles(self, spreadsheet_id: str) -> list[str]: ...

    def get_ranges(
        self,
        spreadsheet_id: str,
        ranges: list[str],
        *,
        columns: bool,
        unformatted: bool = False,
    ) -> list[list[list[str]]]: ...

    def update_ranges(
        self, spreadsheet_id: str, data: list[tuple[str, list[list[str | None]]]]
    ) -> None: ...

    def write_dates(
        self, spreadsheet_id: str, sheet_id: int, cells: list[tuple[int, int, int]]
    ) -> None: ...

    def grid(self, spreadsheet_id: str, tab_name: str) -> tuple[int, int, int]: ...

    def grow(
        self, spreadsheet_id: str, sheet_id: int, dimension: str, size: int, count: int
    ) -> None: ...


@dataclass(frozen=True)
class ServiceAccount:
    client_email: str
    info: dict[str, Any] = field(repr=False)


def load_service_account(settings: Settings | None = None) -> ServiceAccount | None:
    """Parse GOOGLE_SHEETS_SERVICE_ACCOUNT_JSON (base64 of the JSON key). None when it
    is unset or unusable; that means "not configured", never a crash."""
    settings = settings or Settings.current()
    raw = settings.google_sheets_service_account_json.get_secret_value().strip()
    if not raw:
        return None
    try:
        info = json.loads(base64.b64decode("".join(raw.split()), validate=True))
        if not isinstance(info, dict) or info.get("type") != "service_account":
            raise ValueError("not a service account key")
        service_account.Credentials.from_service_account_info(  # type: ignore[no-untyped-call]
            info, scopes=SCOPES
        )
    except (binascii.Error, ValueError, KeyError, TypeError):
        # Never log the value or the parser's message (it may quote the key).
        logger.warning(
            "GOOGLE_SHEETS_SERVICE_ACCOUNT_JSON is unusable; sheet sync disabled"
        )
        return None
    return ServiceAccount(client_email=str(info["client_email"]), info=info)


class _HttpxResponse(google_transport.Response):
    def __init__(self, response: httpx.Response) -> None:
        self._response = response

    @property
    def status(self) -> int:
        return self._response.status_code

    @property
    def headers(self) -> Mapping[str, str]:
        return self._response.headers

    @property
    def data(self) -> bytes:
        return self._response.content


class _HttpxRequest(google_transport.Request):
    """google-auth's transport interface, over httpx (used only for the token)."""

    def __init__(self, http: httpx.Client) -> None:
        self._http = http

    def __call__(
        self,
        url: str,
        method: str = "GET",
        body: bytes | None = None,
        headers: Mapping[str, str] | None = None,
        timeout: float | None = None,
        **kwargs: Any,
    ) -> _HttpxResponse:
        try:
            response = self._http.request(
                method,
                url,
                content=body,
                headers=headers,
                timeout=timeout or _TIMEOUT_SECONDS,
            )
        except httpx.HTTPError as exc:
            raise google_exceptions.TransportError(  # type: ignore[no-untyped-call]
                type(exc).__name__
            ) from exc
        return _HttpxResponse(response)


def _error_text(response: httpx.Response) -> str:
    try:
        return str(response.json().get("error", {}).get("message", ""))[:300]
    except ValueError:
        return ""


def _classify(response: httpx.Response, sa_email: str) -> SheetsError:
    status = response.status_code
    if status == 403:
        return SheetsError(
            "sheet_not_shared",
            f"Outly can't open this sheet. Share it with {sa_email} as Editor.",
        )
    if status == 404:
        return SheetsError(
            "sheet_not_found",
            "The spreadsheet was not found. It may have been deleted.",
        )
    if status == 401:
        return SheetsError(
            "auth_failed", "Google rejected Outly's service account credentials."
        )
    return SheetsError(
        "sheets_request_rejected",
        f"Google Sheets rejected the request: {_error_text(response)}",
    )


class HttpSheetsClient:
    def __init__(
        self,
        account: ServiceAccount,
        *,
        http: httpx.Client | None = None,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self._account = account
        self._http = http or httpx.Client(timeout=_TIMEOUT_SECONDS)
        self._sleep = sleep
        self._credentials = service_account.Credentials.from_service_account_info(  # type: ignore[no-untyped-call]
            account.info, scopes=SCOPES
        )
        self._lock = threading.Lock()

    def close(self) -> None:
        self._http.close()

    def _token(self) -> str:
        with self._lock:
            if not self._credentials.valid:
                try:
                    self._credentials.refresh(_HttpxRequest(self._http))
                except google_exceptions.TransportError as exc:
                    raise SheetsError(
                        "sheets_unavailable",
                        "Google could not be reached.",
                        transient=True,
                    ) from exc
                except google_exceptions.RefreshError as exc:
                    raise SheetsError(
                        "auth_failed",
                        "Google rejected Outly's service account credentials.",
                    ) from exc
            return str(self._credentials.token)

    def _call(
        self,
        method: str,
        url: str,
        *,
        params: list[tuple[str, Any]] | None = None,
        body: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        for attempt in range(MAX_ATTEMPTS):
            headers = {"Authorization": f"Bearer {self._token()}"}
            try:
                response = self._http.request(
                    method, url, params=params, json=body, headers=headers
                )
            except httpx.TransportError:
                response = None
            if response is not None and response.status_code < 400:
                return dict(response.json())
            if (
                response is not None
                and response.status_code != 429
                and response.status_code < 500
            ):
                raise _classify(response, self._account.client_email)
            if attempt < MAX_ATTEMPTS - 1:
                self._sleep(float(2**attempt))  # 1, 2, 4 s
        raise SheetsError(
            "sheets_unavailable",
            "Google Sheets is busy or over quota. Outly will retry automatically.",
            transient=True,
        )

    def sheet_titles(self, spreadsheet_id: str) -> list[str]:
        data = self._call(
            "GET",
            f"{_API}/{spreadsheet_id}",
            params=[("fields", "sheets.properties.title")],
        )
        return [str(s["properties"]["title"]) for s in data.get("sheets", [])]

    def get_ranges(
        self,
        spreadsheet_id: str,
        ranges: list[str],
        *,
        columns: bool,
        unformatted: bool = False,
    ) -> list[list[list[str]]]:
        """Cell texts. `unformatted` gives a date as its serial number, whatever the
        sheet's locale or the cell's format."""
        params = [("ranges", r) for r in ranges] + [
            ("majorDimension", "COLUMNS" if columns else "ROWS"),
            (
                "valueRenderOption",
                "UNFORMATTED_VALUE" if unformatted else "FORMATTED_VALUE",
            ),
        ]
        data = self._call(
            "GET", f"{_API}/{spreadsheet_id}/values:batchGet", params=params
        )
        return [
            [[str(v) for v in line] for line in vr.get("values", [])]
            for vr in data.get("valueRanges", [])
        ]

    def update_ranges(
        self, spreadsheet_id: str, data: list[tuple[str, list[list[str | None]]]]
    ) -> None:
        """Values only: formatting is never touched. Google skips a None cell."""
        self._call(
            "POST",
            f"{_API}/{spreadsheet_id}/values:batchUpdate",
            # RAW: lead data like "=HYPERLINK(...)" is stored as text, not a formula.
            body={
                "valueInputOption": "RAW",
                "data": [{"range": r, "values": v} for r, v in data],
            },
        )

    def write_dates(
        self, spreadsheet_id: str, sheet_id: int, cells: list[tuple[int, int, int]]
    ) -> None:
        """Write (sheet row, 0-based column, serial) as real dates. The field mask
        limits the change to the value and its number format."""
        self._call(
            "POST",
            f"{_API}/{spreadsheet_id}:batchUpdate",
            body={
                "requests": [
                    {
                        "updateCells": {
                            "start": {
                                "sheetId": sheet_id,
                                "rowIndex": row - 1,
                                "columnIndex": col,
                            },
                            "rows": [
                                {
                                    "values": [
                                        {
                                            "userEnteredValue": {"numberValue": serial},
                                            "userEnteredFormat": {
                                                "numberFormat": {
                                                    "type": "DATE",
                                                    "pattern": DATE_PATTERN,
                                                }
                                            },
                                        }
                                    ]
                                }
                            ],
                            "fields": "userEnteredValue,userEnteredFormat.numberFormat",
                        }
                    }
                    for row, col, serial in cells
                ]
            },
        )

    def grid(self, spreadsheet_id: str, tab_name: str) -> tuple[int, int, int]:
        """(sheetId, rowCount, columnCount) of one tab."""
        data = self._call(
            "GET",
            f"{_API}/{spreadsheet_id}",
            params=[("fields", "sheets(properties(sheetId,title,gridProperties))")],
        )
        for sheet in data.get("sheets", []):
            props = sheet["properties"]
            if props["title"] == tab_name:
                grid = props.get("gridProperties", {})
                return (
                    int(props["sheetId"]),
                    int(grid.get("rowCount", 0)),
                    int(grid.get("columnCount", 0)),
                )
        raise SheetsError(
            "tab_missing", f'The tab "{tab_name}" was not found in the spreadsheet.'
        )

    def grow(
        self, spreadsheet_id: str, sheet_id: int, dimension: str, size: int, count: int
    ) -> None:
        """Add `count` ROWS or COLUMNS after the last of `size`, formatted like it."""
        self._call(
            "POST",
            f"{_API}/{spreadsheet_id}:batchUpdate",
            body={
                "requests": [
                    {
                        "insertDimension": {
                            "range": {
                                "sheetId": sheet_id,
                                "dimension": dimension,
                                "startIndex": size,
                                "endIndex": size + count,
                            },
                            "inheritFromBefore": True,
                        }
                    }
                ]
            },
        )
