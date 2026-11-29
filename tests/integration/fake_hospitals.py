"""In-memory fake hospital servers (FHIR R4 and a generic REST API) behind httpx.MockTransport.

No network: every adapter under test gets `transport=router.transport`, and the router sends each
request to the fake whose host matches."""

from __future__ import annotations

import itertools
import json
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time, timedelta
from typing import Any
from urllib.parse import parse_qs, unquote, urlencode
from zoneinfo import ZoneInfo

import httpx

TZ = ZoneInfo("Asia/Kolkata")
SLOT_TIMES = [time(9, 0), time(9, 30), time(17, 0)]


def local(day: date, t: time) -> datetime:
    return datetime.combine(day, t, tzinfo=TZ).astimezone(UTC)


def z(dt: datetime) -> str:
    return dt.astimezone(UTC).isoformat().replace("+00:00", "Z")


class HostRouter:
    """One MockTransport serving several fake hospitals keyed by host name."""

    def __init__(self) -> None:
        self.hosts: dict[str, Callable[[httpx.Request], httpx.Response]] = {}
        self.transport = httpx.MockTransport(self._route)

    def add(self, host: str, handler: Callable[[httpx.Request], httpx.Response]) -> None:
        self.hosts[host] = handler

    def _route(self, request: httpx.Request) -> httpx.Response:
        handler = self.hosts.get(request.url.host)
        if handler is None:
            raise httpx.ConnectError(f"unknown host {request.url.host}", request=request)
        return handler(request)


@dataclass
class FakeFhir:
    """A tiny FHIR R4 server: Practitioner(Role), Schedule, Slot, Appointment."""

    host: str = "fhir.test"
    prefix: str = "/fhir"
    token: str | None = None  # required bearer token, if set
    token_endpoint_secret: str | None = None  # enables POST /oauth/token
    page_size_cap: int | None = None  # force paging
    down: bool = False
    fail_status: int = 503
    timeout_after_create: int = 0  # next N creates succeed server-side, then the client times out
    honour_if_none_exist: bool = True
    issued_tokens: list[str] = field(default_factory=list)
    requests: list[httpx.Request] = field(default_factory=list)
    practitioners: dict[str, dict[str, Any]] = field(default_factory=dict)
    roles: dict[str, dict[str, Any]] = field(default_factory=dict)
    schedules: dict[str, dict[str, Any]] = field(default_factory=dict)
    slots: dict[str, dict[str, Any]] = field(default_factory=dict)
    appointments: dict[str, dict[str, Any]] = field(default_factory=dict)
    _ids: itertools.count[int] = field(default_factory=lambda: itertools.count(1))

    @property
    def base_url(self) -> str:
        return f"https://{self.host}{self.prefix}"

    # ------------------------------------------------------------------ seeding

    def add_doctor(
        self,
        pid: str,
        name: str,
        *,
        specialty: str = "Cardiology",
        branch: str = "Bandra",
        gender: str = "female",
        languages: tuple[str, ...] = ("en",),
        active: bool = True,
    ) -> None:
        self.practitioners[pid] = {
            "resourceType": "Practitioner",
            "id": pid,
            "active": True,
            "name": [{"prefix": ["Dr."], "given": [name.split()[0]], "family": name.split()[-1]}],
            "gender": gender,
            "communication": [
                {"coding": [{"system": "urn:ietf:bcp:47", "code": code}]} for code in languages
            ],
        }
        self.roles[f"role-{pid}"] = {
            "resourceType": "PractitionerRole",
            "id": f"role-{pid}",
            "active": active,
            "practitioner": {"reference": f"Practitioner/{pid}"},
            "specialty": [{"coding": [{"display": specialty}]}],
            "location": [{"reference": "Location/1", "display": branch}],
        }
        self.schedules[f"sch-{pid}"] = {
            "resourceType": "Schedule",
            "id": f"sch-{pid}",
            "active": True,
            "actor": [{"reference": f"Practitioner/{pid}"}],
        }

    def add_slots(self, pid: str, days: list[date], times: list[time] = SLOT_TIMES) -> None:
        for d in days:
            for t in times:
                start = local(d, t)
                sid = f"slot-{next(self._ids)}"
                self.slots[sid] = {
                    "resourceType": "Slot",
                    "id": sid,
                    "schedule": {"reference": f"Schedule/sch-{pid}"},
                    "status": "free",
                    "start": z(start),
                    "end": z(start + timedelta(minutes=30)),
                }

    def live_appointments(self) -> list[dict[str, Any]]:
        return [a for a in self.appointments.values() if a["status"] != "cancelled"]

    # ------------------------------------------------------------------ http

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self.down:
            if self.fail_status == 0:
                raise httpx.ConnectError("connection refused", request=request)
            return httpx.Response(self.fail_status)
        path = request.url.path
        if path == "/oauth/token" and request.method == "POST":
            return self._token(request)
        if self.token is not None:
            auth = request.headers.get("Authorization", "")
            valid = {self.token, *self.issued_tokens[-1:]}
            if auth.removeprefix("Bearer ") not in valid:
                return httpx.Response(401)
        if not path.startswith(self.prefix + "/"):
            return httpx.Response(404)
        parts = path[len(self.prefix) + 1 :].split("/")
        q = parse_qs(request.url.query.decode(), keep_blank_values=True)
        if len(parts) == 1 and request.method == "GET":
            return self._search(parts[0], q)
        if parts == ["Appointment"] and request.method == "POST":
            return self._create(request)
        if len(parts) == 2 and parts[0] == "Appointment":
            appt = self.appointments.get(unquote(parts[1]))
            if appt is None:
                return httpx.Response(404)
            if request.method == "GET":
                return httpx.Response(
                    200, json=appt, headers={"ETag": f'W/"{appt["meta"]["versionId"]}"'}
                )
            if request.method == "PUT":
                return self._update(request, appt)
        return httpx.Response(400)

    def _token(self, request: httpx.Request) -> httpx.Response:
        form = parse_qs(request.content.decode())
        if form.get("client_secret") != [self.token_endpoint_secret]:
            return httpx.Response(401)
        tok = f"tok-{len(self.issued_tokens) + 1}"
        self.issued_tokens.append(tok)
        self.token = tok
        return httpx.Response(200, json={"access_token": tok, "expires_in": 3600})

    def _bundle(self, resources: list[dict[str, Any]], q: dict[str, list[str]]) -> httpx.Response:
        count = int(q.get("_count", ["100"])[0])
        if self.page_size_cap:
            count = min(count, self.page_size_cap)
        offset = int(q.get("_offset", ["0"])[0])
        page = resources[offset : offset + count]
        links = []
        if offset + count < len(resources):
            nq = {k: v for k, v in q.items() if k != "_offset"}
            query = urlencode([(k, v) for k, vs in nq.items() for v in vs])
            links.append(
                {
                    "relation": "next",
                    "url": f"{self.base_url}/{self._last_type}?{query}&_offset={offset + count}",
                }
            )
        return httpx.Response(
            200,
            json={
                "resourceType": "Bundle",
                "type": "searchset",
                "link": links,
                "entry": [{"resource": r} for r in page],
            },
        )

    def _search(self, rtype: str, q: dict[str, list[str]]) -> httpx.Response:
        self._last_type = rtype
        if rtype == "PractitionerRole":
            roles = [r for r in self.roles.values() if r["active"] or "active" not in q]
            out: list[dict[str, Any]] = list(roles)
            if q.get("_include"):
                for r in roles:
                    pid = r["practitioner"]["reference"].split("/")[1]
                    out.append(self.practitioners[pid])
            return self._bundle(out, q)
        if rtype == "Schedule":
            actor = q.get("actor", [""])[0]
            return self._bundle(
                [s for s in self.schedules.values() if s["actor"][0]["reference"] == actor], q
            )
        if rtype == "Slot":
            schedules = set(q.get("schedule", [""])[0].split(","))
            status = q.get("status", [None])[0]
            res = []
            for s in self.slots.values():
                if s["schedule"]["reference"] not in schedules:
                    continue
                if status and s["status"] != status:
                    continue
                start = datetime.fromisoformat(s["start"].replace("Z", "+00:00"))
                ok = True
                for cond in q.get("start", []):
                    bound = datetime.fromisoformat(cond[2:])
                    if cond.startswith("ge") and not start >= bound:
                        ok = False
                    if cond.startswith("lt") and not start < bound:
                        ok = False
                if ok:
                    res.append(s)
            res.sort(key=lambda s: s["start"])
            return self._bundle(res, q)
        if rtype == "Appointment":
            ident = q.get("identifier", [""])[0]
            return self._bundle(
                [a for a in self.appointments.values() if self._ident(a) == ident], q
            )
        return httpx.Response(400)

    @staticmethod
    def _ident(appt: dict[str, Any]) -> str:
        i = appt["identifier"][0]
        return f"{i['system']}|{i['value']}"

    def _create(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        cond = request.headers.get("If-None-Exist")
        if cond and self.honour_if_none_exist:
            ident = unquote(cond.split("=", 1)[1])
            for a in self.appointments.values():
                if self._ident(a) == ident:
                    return httpx.Response(200, json=a)
        slot_id = body["slot"][0]["reference"].split("/")[1]
        slot = self.slots.get(slot_id)
        if slot is None or slot["status"] != "free":
            return httpx.Response(409)
        slot["status"] = "busy"
        aid = f"appt-{next(self._ids)}"
        body["id"] = aid
        body["meta"] = {"versionId": "1"}
        self.appointments[aid] = body
        if self.timeout_after_create > 0:
            self.timeout_after_create -= 1
            raise httpx.ReadTimeout("read timed out", request=request)
        return httpx.Response(
            201, json=body, headers={"Location": f"{self.base_url}/Appointment/{aid}/_history/1"}
        )

    def _update(self, request: httpx.Request, appt: dict[str, Any]) -> httpx.Response:
        if_match = request.headers.get("If-Match")
        if if_match and if_match != f'W/"{appt["meta"]["versionId"]}"':
            return httpx.Response(412)
        body = json.loads(request.content)
        if body["status"] == "cancelled" and appt["status"] != "cancelled":
            for ref in appt.get("slot", []):
                self.slots[ref["reference"].split("/")[1]]["status"] = "free"
        body["meta"] = {"versionId": str(int(appt["meta"]["versionId"]) + 1)}
        self.appointments[appt["id"]] = body
        return httpx.Response(200, json=body)


@dataclass
class FakeRest:
    """A home-grown hospital JSON API with its own field names."""

    host: str = "rest.test"
    down: bool = False
    honour_idempotency_header: bool = False
    timeout_after_create: int = 0
    requests: list[httpx.Request] = field(default_factory=list)
    doctors: list[dict[str, Any]] = field(default_factory=list)
    slots: list[dict[str, Any]] = field(default_factory=list)
    bookings: dict[str, dict[str, Any]] = field(default_factory=dict)
    _ids: itertools.count[int] = field(default_factory=lambda: itertools.count(100))

    base_url = "https://rest.test/api/v2"

    def config(self, **overrides: Any) -> dict[str, Any]:
        cfg: dict[str, Any] = {
            "base_url": self.base_url,
            "auth": {"type": "bearer", "token": "rest-secret"},
            "idempotency_header": "X-Request-Key",
            "list_doctors": {"path": "/doctors", "items": "result.doctors"},
            "get_slots": {
                "path": "/doctors/{doctor_id}/availability",
                "params": {"from": "{start_date}", "to": "{end_date}"},
                "items": "$.result",
            },
            "book": {
                "method": "POST",
                "path": "/bookings",
                "body": {
                    "doctor": "{doctor_id}",
                    "when": "{slot_start_local}",
                    "patient": {"ref": "{patient_id}", "name": "{patient_name}"},
                    "note": "via whatsapp {idem_key}",
                },
                "ref": "booking.code",
            },
            "cancel": {"method": "DELETE", "path": "/bookings/{ref}"},
            "find_booking": {
                "path": "/bookings",
                "params": {"client_key": "{idem_key}"},
                "items": "result",
                "ref": "code",
                "status": "state",
            },
            "doctor_fields": {
                "external_id": "code",
                "name": "full_name",
                "specialty": "dept.name",
                "branch": "site",
                "gender": "sex",
                "languages": "langs",
            },
            "slot_fields": {
                "start": "from",
                "end": "to",
                "branch": None,
                "available": "state",
                "available_values": ["OPEN"],
            },
        }
        cfg.update(overrides)
        return cfg

    def add_doctor(self, code: str, name: str, dept: str = "Orthopaedics") -> None:
        self.doctors.append(
            {
                "code": code,
                "full_name": name,
                "dept": {"name": dept},
                "site": "Andheri",
                "sex": "male",
                "langs": "en, HI",
            }
        )

    def add_slots(self, code: str, days: list[date], times: list[time] = SLOT_TIMES) -> None:
        for d in days:
            for t in times:
                start = datetime.combine(d, t)  # naive local wall time
                self.slots.append(
                    {
                        "doctor": code,
                        "from": start.isoformat(),
                        "to": (start + timedelta(minutes=30)).isoformat(),
                        "state": "OPEN",
                    }
                )

    def live_bookings(self) -> list[dict[str, Any]]:
        return [b for b in self.bookings.values() if b["state"] != "CANCELLED"]

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self.down:
            return httpx.Response(502)
        if request.headers.get("Authorization") != "Bearer rest-secret":
            return httpx.Response(401)
        path = request.url.path.removeprefix("/api/v2")
        q = parse_qs(request.url.query.decode())
        if path == "/doctors":
            return httpx.Response(200, json={"result": {"doctors": self.doctors}})
        if path.startswith("/doctors/") and path.endswith("/availability"):
            code = unquote(path.split("/")[2])
            lo, hi = q["from"][0], q["to"][0]
            return httpx.Response(
                200,
                json={
                    "result": [
                        s for s in self.slots if s["doctor"] == code and lo <= s["from"][:10] <= hi
                    ]
                },
            )
        if path == "/bookings" and request.method == "GET":
            key = q.get("client_key", [""])[0]
            return httpx.Response(
                200, json={"result": [b for b in self.bookings.values() if b["key"] == key]}
            )
        if path == "/bookings" and request.method == "POST":
            body = json.loads(request.content)
            key = request.headers.get("X-Request-Key", "")
            if self.honour_idempotency_header:
                for b in self.bookings.values():
                    if b["key"] == key:
                        return httpx.Response(200, json={"booking": b})
            when = datetime.fromisoformat(body["when"]).astimezone(TZ).replace(tzinfo=None)
            slot = next(
                (
                    s
                    for s in self.slots
                    if s["doctor"] == body["doctor"] and s["from"] == when.isoformat()
                ),
                None,
            )
            if slot is None or slot["state"] != "OPEN":
                return httpx.Response(409, json={"error": "slot not open"})
            slot["state"] = "BOOKED"
            code = f"BK{next(self._ids)}"
            booking = {"code": code, "key": key, "state": "BOOKED", "body": body, "slot": slot}
            self.bookings[code] = booking
            if self.timeout_after_create > 0:
                self.timeout_after_create -= 1
                raise httpx.ReadTimeout("read timed out", request=request)
            return httpx.Response(201, json={"booking": {"code": code}})
        if path.startswith("/bookings/") and request.method == "DELETE":
            b = self.bookings.get(unquote(path.split("/")[2]))
            if b is None:
                return httpx.Response(404)
            if b["state"] != "CANCELLED":
                b["state"] = "CANCELLED"
                b["slot"]["state"] = "OPEN"
            return httpx.Response(204)
        return httpx.Response(400)
