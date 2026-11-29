"""GenericRestAdapter: a hospital with a home-grown JSON API, described entirely by config.

Each operation is an `Endpoint` (method, path, query params, JSON body template) plus JSON paths
that pick the data out of the reply. Templates use `{placeholder}` tokens:

    list_doctors  -
    get_slots     doctor_id, start_date, end_date (local ISO dates)
    book          doctor_id, slot_start, slot_end (UTC ISO), slot_start_local, slot_end_local,
                  branch, patient_id, patient_name, patient_phone, patient_dob, idem_key
    cancel        ref, idem_key
    find_booking  idem_key

A string that is exactly one token (`"{patient_dob}"`) is replaced by the raw value (so null
stays null); otherwise tokens are interpolated. Values in paths are URL-encoded. JSON paths are
dotted with optional indices: `data.items`, `$.result[0].id`.

Idempotency: every write carries the idempotency key in `idempotency_header`, and `book` first
asks `find_booking` (when configured) so a retried or replayed book returns the existing booking
even if the hospital ignores the header."""

from __future__ import annotations

import re
from datetime import UTC, date, datetime, time, timedelta
from typing import Any
from urllib.parse import quote
from zoneinfo import ZoneInfo

import httpx
from pydantic import BaseModel, ConfigDict, Field

from app.integrations.base import (
    AdapterRejected,
    DoctorDTO,
    PatientDTO,
    SlotDTO,
    SlotTakenAtHospital,
)
from app.integrations.http import HttpClient, HttpConfig, json_body, raise_for_status

_TOKEN = re.compile(r"\{([a-z_]+)\}")
_PATH_PART = re.compile(r"([^.\[\]]+)|\[(\d+)\]")


class Endpoint(BaseModel):
    model_config = ConfigDict(extra="forbid")

    method: str = "GET"
    path: str
    params: dict[str, str] = Field(default_factory=dict)
    body: Any = None
    items: str | None = None  # JSON path to the list of results
    ref: str | None = None  # JSON path to the booking reference (book / find_booking)
    status: str | None = None  # JSON path to a booking's status (find_booking)
    ok_statuses: list[int] = Field(default_factory=list)  # extra HTTP codes that mean "done"
    slot_taken_statuses: list[int] = Field(default_factory=lambda: [409])


class DoctorFields(BaseModel):
    model_config = ConfigDict(extra="forbid")

    external_id: str = "id"
    name: str = "name"
    specialty: str | None = "specialty"
    branch: str | None = "branch"
    gender: str | None = "gender"
    languages: str | None = "languages"


class SlotFields(BaseModel):
    model_config = ConfigDict(extra="forbid")

    start: str = "start"
    end: str | None = "end"
    branch: str | None = "branch"
    available: str | None = None  # JSON path to a flag/status; None = every slot is free
    available_values: list[Any] = Field(default_factory=lambda: [True, "free", "available"])
    duration_min: int = Field(default=15, ge=1)  # used when `end` is absent


class RestConfig(HttpConfig):
    idempotency_header: str = "Idempotency-Key"
    list_doctors: Endpoint
    get_slots: Endpoint
    book: Endpoint
    cancel: Endpoint
    find_booking: Endpoint | None = None
    doctor_fields: DoctorFields = Field(default_factory=DoctorFields)
    slot_fields: SlotFields = Field(default_factory=SlotFields)
    cancelled_values: list[str] = Field(default_factory=lambda: ["cancelled", "canceled"])


def json_path(obj: Any, path: str | None) -> Any:
    """`a.b[0].c` (leading `$.` optional). Missing keys give None."""
    if path is None or path in ("", "$"):
        return obj
    if path.startswith("$."):
        path = path[2:]
    cur = obj
    for key, index in _PATH_PART.findall(path):
        if cur is None:
            return None
        if index:
            if not isinstance(cur, list) or int(index) >= len(cur):
                return None
            cur = cur[int(index)]
        elif key.isdigit() and isinstance(cur, list):
            cur = cur[int(key)] if int(key) < len(cur) else None
        elif isinstance(cur, dict):
            cur = cur.get(key)
        else:
            return None
    return cur


def _render(value: Any, ctx: dict[str, Any], *, url: bool = False) -> Any:
    if isinstance(value, dict):
        return {k: _render(v, ctx) for k, v in value.items()}
    if isinstance(value, list):
        return [_render(v, ctx) for v in value]
    if not isinstance(value, str):
        return value

    def lookup(name: str) -> Any:
        if name not in ctx:
            raise AdapterRejected(f"adapter config uses unknown placeholder {{{name}}}")
        return ctx[name]

    whole = _TOKEN.fullmatch(value)
    if whole and not url:
        return lookup(whole.group(1))

    def sub(m: re.Match[str]) -> str:
        v = lookup(m.group(1))
        s = "" if v is None else str(v)
        return quote(s, safe="") if url else s

    return _TOKEN.sub(sub, value)


def _iso_z(dt: datetime) -> str:
    return dt.astimezone(UTC).isoformat().replace("+00:00", "Z")


class GenericRestAdapter:
    def __init__(
        self,
        cfg: RestConfig,
        *,
        timezone: str,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.cfg = cfg
        self._tz = ZoneInfo(timezone)
        self._http = HttpClient(cfg, transport=transport)

    async def aclose(self) -> None:
        await self._http.aclose()

    async def _call(
        self,
        ep: Endpoint,
        ctx: dict[str, Any],
        *,
        what: str,
        idem_key: str | None = None,
    ) -> httpx.Response:
        path = _render(ep.path, ctx, url=True)
        params = {k: _render(v, ctx) for k, v in ep.params.items()}
        headers = {"Accept": "application/json"}
        if idem_key is not None and self.cfg.idempotency_header:
            headers[self.cfg.idempotency_header] = idem_key
        body = _render(ep.body, ctx) if ep.body is not None else None
        resp = await self._http.request(
            ep.method.upper(),
            str(path).lstrip("/"),
            params={k: v for k, v in params.items() if v is not None},
            json=body,
            headers=headers,
        )
        return resp

    def _items(self, payload: Any, ep: Endpoint, *, what: str) -> list[Any]:
        items = json_path(payload, ep.items)
        if items is None:
            return []
        if isinstance(items, dict):
            return [items]
        if not isinstance(items, list):
            raise AdapterRejected(f"{what}: `items` path does not point at a list")
        return items

    def _parse_time(self, value: Any) -> datetime:
        if not isinstance(value, str):
            raise AdapterRejected("slot time missing")
        try:
            dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError as exc:
            raise AdapterRejected("slot time malformed") from exc
        if dt.tzinfo is None:  # local wall time at the hospital
            dt = dt.replace(tzinfo=self._tz)
        return dt.astimezone(UTC)

    # ------------------------------------------------------------------ contract

    async def list_doctors(self) -> list[DoctorDTO]:
        ep = self.cfg.list_doctors
        resp = await self._call(ep, {}, what="list_doctors")
        raise_for_status(resp, what="list_doctors")
        f = self.cfg.doctor_fields
        out: list[DoctorDTO] = []
        for item in self._items(json_body(resp, what="list_doctors"), ep, what="list_doctors"):
            ext = json_path(item, f.external_id)
            if ext is None or ext == "":
                continue
            langs = json_path(item, f.languages) if f.languages else None
            if isinstance(langs, str):
                langs = [p.strip() for p in langs.split(",") if p.strip()]

            def opt(path: str | None, item: Any = item) -> str | None:
                v = json_path(item, path) if path else None
                return None if v is None else str(v)

            out.append(
                DoctorDTO(
                    external_id=str(ext),
                    name=opt(f.name) or str(ext),
                    specialty=opt(f.specialty),
                    branch=opt(f.branch),
                    gender=opt(f.gender),
                    languages=[str(x).lower() for x in langs or [] if x],
                )
            )
        return out

    async def get_slots(self, doctor_ext_id: str, start: date, end: date) -> list[SlotDTO]:
        ep = self.cfg.get_slots
        ctx = {
            "doctor_id": doctor_ext_id,
            "start_date": start.isoformat(),
            "end_date": end.isoformat(),
        }
        resp = await self._call(ep, ctx, what="get_slots")
        raise_for_status(resp, what="get_slots")
        f = self.cfg.slot_fields
        lo = datetime.combine(start, time.min, tzinfo=self._tz)
        hi = datetime.combine(end + timedelta(days=1), time.min, tzinfo=self._tz)
        out: list[SlotDTO] = []
        for item in self._items(json_body(resp, what="get_slots"), ep, what="get_slots"):
            if f.available is not None and json_path(item, f.available) not in f.available_values:
                continue
            s = self._parse_time(json_path(item, f.start))
            raw_end = json_path(item, f.end) if f.end else None
            e = (
                self._parse_time(raw_end)
                if raw_end is not None
                else s + timedelta(minutes=f.duration_min)
            )
            if not lo <= s < hi:
                continue
            branch = json_path(item, f.branch) if f.branch else None
            out.append(
                SlotDTO(
                    doctor_external_id=doctor_ext_id,
                    start=s,
                    end=e,
                    branch=None if branch is None else str(branch),
                )
            )
        out.sort(key=lambda x: x.start)
        return out

    async def find_booking(self, idem_key: str) -> str | None:
        ep = self.cfg.find_booking
        if ep is None:
            return None
        resp = await self._call(ep, {"idem_key": idem_key}, what="find_booking")
        if resp.status_code == 404:
            return None
        raise_for_status(resp, what="find_booking")
        cancelled = {v.lower() for v in self.cfg.cancelled_values}
        for item in self._items(json_body(resp, what="find_booking"), ep, what="find_booking"):
            ref = json_path(item, ep.ref)
            if ref is None or ref == "":
                continue
            status = json_path(item, ep.status) if ep.status else None
            if isinstance(status, str) and status.lower() in cancelled:
                continue
            return str(ref)
        return None

    async def book(self, slot: SlotDTO, patient: PatientDTO, idem_key: str) -> str:
        existing = await self.find_booking(idem_key)
        if existing is not None:
            return existing
        ep = self.cfg.book
        ctx = {
            "doctor_id": slot.doctor_external_id,
            "slot_start": _iso_z(slot.start),
            "slot_end": _iso_z(slot.end),
            "slot_start_local": slot.start.astimezone(self._tz).isoformat(),
            "slot_end_local": slot.end.astimezone(self._tz).isoformat(),
            "branch": slot.branch,
            "patient_id": str(patient.id),
            "patient_name": patient.name,
            "patient_phone": patient.phone,
            "patient_dob": patient.dob.isoformat() if patient.dob else None,
            "idem_key": idem_key,
        }
        resp = await self._call(ep, ctx, what="book", idem_key=idem_key)
        if resp.status_code in ep.slot_taken_statuses:
            # The conflict may be our own earlier attempt that timed out after succeeding.
            again = await self.find_booking(idem_key)
            if again is not None:
                return again
            raise SlotTakenAtHospital(slot.start.isoformat())
        raise_for_status(resp, what="book")
        ref = json_path(json_body(resp, what="book"), ep.ref)
        if ref is None or ref == "":
            raise AdapterRejected("book: reply has no booking reference at the `ref` path")
        return str(ref)

    async def cancel(self, external_ref: str, idem_key: str) -> None:
        ep = self.cfg.cancel
        resp = await self._call(
            ep, {"ref": external_ref, "idem_key": idem_key}, what="cancel", idem_key=idem_key
        )
        if resp.status_code in (ep.ok_statuses or [404, 410]):
            return  # already cancelled / gone
        raise_for_status(resp, what="cancel")
