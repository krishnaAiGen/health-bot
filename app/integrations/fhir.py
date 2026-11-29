"""FhirAdapter: a hospital that exposes FHIR R4 (PRD 7.4).

Mapping:
- doctors: `PractitionerRole?active=true&_include=PractitionerRole:practitioner`. The doctor's
  external_id is the Practitioner id; specialty and branch come from the role.
- slots: `Schedule?actor=Practitioner/{id}`, then
  `Slot?schedule=...&status=free&start=ge..&start=lt..`.
- book: `Appointment` with `identifier = {identifier_system}|{idem_key}`. Before creating, the
  adapter searches by that identifier and returns the existing Appointment, and the create
  itself is conditional (`If-None-Exist`), so a retried or replayed book never creates a second
  Appointment. The slot is referenced as `Slot/{id}`.
- cancel: read the Appointment, set `status = cancelled`, PUT it back (If-Match when the server
  sends an ETag). Already cancelled or gone (404/410) counts as done.
"""

from __future__ import annotations

from datetime import UTC, date, datetime, time, timedelta
from typing import Any
from urllib.parse import quote
from zoneinfo import ZoneInfo

import httpx
from pydantic import Field

from app.integrations.base import (
    AdapterError,
    AdapterRejected,
    DoctorDTO,
    PatientDTO,
    SlotDTO,
    SlotTakenAtHospital,
)
from app.integrations.http import HttpClient, HttpConfig, json_body, raise_for_status

FHIR_JSON = "application/fhir+json"
MAX_PAGES = 50


class FhirConfig(HttpConfig):
    identifier_system: str = "urn:hospital-agent:action-id"
    patient_identifier_system: str = "urn:hospital-agent:patient-id"
    page_size: int = Field(default=200, ge=1, le=1000)


def _parse_instant(value: Any) -> datetime:
    if not isinstance(value, str):
        raise AdapterRejected("FHIR instant missing")
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise AdapterRejected("FHIR instant malformed") from exc
    if dt.tzinfo is None:  # FHIR instants always carry an offset; refuse to guess
        raise AdapterRejected("FHIR instant without timezone")
    return dt.astimezone(UTC)


def _concept_text(concept: Any) -> str | None:
    if not isinstance(concept, dict):
        return None
    if concept.get("text"):
        return str(concept["text"])
    for coding in concept.get("coding") or []:
        if coding.get("display"):
            return str(coding["display"])
        if coding.get("code"):
            return str(coding["code"])
    return None


def _human_name(practitioner: dict[str, Any]) -> str | None:
    for name in practitioner.get("name") or []:
        if name.get("text"):
            return str(name["text"])
        parts = [*(name.get("prefix") or []), *(name.get("given") or [])]
        if name.get("family"):
            parts.append(name["family"])
        if parts:
            return " ".join(str(p) for p in parts)
    return None


def _languages(practitioner: dict[str, Any]) -> list[str]:
    """R4 `communication` is CodeableConcept[]; R5 wraps it as {language: CodeableConcept}."""
    out: list[str] = []
    for comm in practitioner.get("communication") or []:
        concept = comm.get("language", comm) if isinstance(comm, dict) else None
        for coding in (concept or {}).get("coding") or []:
            if coding.get("code"):
                code = str(coding["code"]).split("-")[0].lower()
                if code not in out:
                    out.append(code)
                break
    return out


def _ref_id(reference: Any, resource_type: str) -> str | None:
    if not isinstance(reference, dict):
        return None
    ref = str(reference.get("reference") or "")
    prefix = f"{resource_type}/"
    if ref.startswith(prefix):
        return ref[len(prefix) :].split("/")[0]
    if f"/{prefix}" in ref:  # absolute reference
        return ref.split(f"/{prefix}", 1)[1].split("/")[0]
    return None


class FhirAdapter:
    def __init__(
        self,
        cfg: FhirConfig,
        *,
        timezone: str,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.cfg = cfg
        self._tz = ZoneInfo(timezone)
        self._http = HttpClient(cfg, transport=transport)

    async def aclose(self) -> None:
        await self._http.aclose()

    # ------------------------------------------------------------------ helpers

    async def _get(self, url: str, params: list[tuple[str, Any]] | None = None) -> Any:
        resp = await self._http.request("GET", url, params=params, headers={"Accept": FHIR_JSON})
        raise_for_status(resp, what=f"GET {url.split('?')[0]}")
        return json_body(resp, what="FHIR")

    async def _search(self, resource: str, params: list[tuple[str, Any]]) -> list[dict[str, Any]]:
        """All entries of a search, following `next` links (same origin only)."""
        entries: list[dict[str, Any]] = []
        bundle = await self._get(resource, [*params, ("_count", self.cfg.page_size)])
        for _ in range(MAX_PAGES):
            if not isinstance(bundle, dict) or bundle.get("resourceType") != "Bundle":
                raise AdapterRejected("FHIR search did not return a Bundle")
            for e in bundle.get("entry") or []:
                if isinstance(e, dict) and isinstance(e.get("resource"), dict):
                    entries.append(e["resource"])
            nxt = next(
                (
                    lnk.get("url")
                    for lnk in bundle.get("link") or []
                    if lnk.get("relation") == "next"
                ),
                None,
            )
            if not nxt:
                return entries
            bundle = await self._get(str(nxt))
        raise AdapterRejected("FHIR search has too many pages")

    def _identifier_token(self, idem_key: str) -> str:
        return f"{self.cfg.identifier_system}|{idem_key}"

    # ------------------------------------------------------------------ contract

    async def list_doctors(self) -> list[DoctorDTO]:
        resources = await self._search(
            "PractitionerRole",
            [("active", "true"), ("_include", "PractitionerRole:practitioner")],
        )
        practitioners = {
            str(r["id"]): r for r in resources if r.get("resourceType") == "Practitioner"
        }
        doctors: dict[str, DoctorDTO] = {}
        for role in resources:
            if role.get("resourceType") != "PractitionerRole" or role.get("active") is False:
                continue
            pid = _ref_id(role.get("practitioner"), "Practitioner")
            if pid is None or pid in doctors:
                continue
            p = practitioners.get(pid, {})
            if p.get("active") is False:
                continue
            specialty = next(
                (t for t in (_concept_text(c) for c in role.get("specialty") or []) if t), None
            )
            branch = next(
                (str(loc["display"]) for loc in role.get("location") or [] if loc.get("display")),
                None,
            )
            languages = _languages(p)
            doctors[pid] = DoctorDTO(
                external_id=pid,
                name=_human_name(p) or pid,
                specialty=specialty,
                branch=branch,
                gender=p.get("gender"),
                languages=languages,
            )
        return list(doctors.values())

    async def _schedules(self, doctor_ext_id: str) -> list[str]:
        resources = await self._search(
            "Schedule", [("actor", f"Practitioner/{doctor_ext_id}"), ("active", "true")]
        )
        return [
            str(r["id"])
            for r in resources
            if r.get("resourceType") == "Schedule" and r.get("active") is not False
        ]

    async def _free_slots(
        self, doctor_ext_id: str, lo: datetime, hi: datetime
    ) -> list[tuple[str, SlotDTO]]:
        schedules = await self._schedules(doctor_ext_id)
        if not schedules:
            return []
        resources = await self._search(
            "Slot",
            [
                ("schedule", ",".join(f"Schedule/{s}" for s in schedules)),
                ("status", "free"),
                ("start", f"ge{lo.isoformat()}"),
                ("start", f"lt{hi.isoformat()}"),
                ("_sort", "start"),
            ],
        )
        out: list[tuple[str, SlotDTO]] = []
        for r in resources:
            if r.get("resourceType") != "Slot" or r.get("status") != "free":
                continue
            start, end = _parse_instant(r.get("start")), _parse_instant(r.get("end"))
            if not lo <= start < hi:
                continue
            out.append(
                (
                    str(r["id"]),
                    SlotDTO(doctor_external_id=doctor_ext_id, start=start, end=end, branch=None),
                )
            )
        out.sort(key=lambda x: x[1].start)
        return out

    async def get_slots(self, doctor_ext_id: str, start: date, end: date) -> list[SlotDTO]:
        lo = datetime.combine(start, time.min, tzinfo=self._tz)
        hi = datetime.combine(end + timedelta(days=1), time.min, tzinfo=self._tz)
        return [s for _, s in await self._free_slots(doctor_ext_id, lo, hi)]

    async def _by_identifier(self, idem_key: str) -> list[dict[str, Any]]:
        found = await self._search(
            "Appointment", [("identifier", self._identifier_token(idem_key))]
        )
        return [r for r in found if r.get("resourceType") == "Appointment" and r.get("id")]

    async def find_booking(self, idem_key: str) -> str | None:
        """The live (not cancelled) Appointment created with this idempotency key."""
        for r in await self._by_identifier(idem_key):
            if r.get("status") != "cancelled":
                return str(r["id"])
        return None

    async def book(self, slot: SlotDTO, patient: PatientDTO, idem_key: str) -> str:
        existing = await self._by_identifier(idem_key)
        if any(r.get("status") != "cancelled" for r in existing):
            return str(next(r["id"] for r in existing if r.get("status") != "cancelled"))
        if existing:
            # Booked with this key once and since cancelled at the hospital: never revive it.
            raise SlotTakenAtHospital("booking for this action was cancelled at the hospital")
        start = slot.start.astimezone(UTC)
        matches = [
            sid
            for sid, s in await self._free_slots(
                slot.doctor_external_id, start, start + timedelta(seconds=1)
            )
            if s.start == start
        ]
        if not matches:
            raise SlotTakenAtHospital(start.isoformat())
        patient_actor: dict[str, Any] = {
            "identifier": {
                "system": self.cfg.patient_identifier_system,
                "value": str(patient.id),
            }
        }
        if patient.name:
            patient_actor["display"] = patient.name
        body = {
            "resourceType": "Appointment",
            "status": "booked",
            "identifier": [{"system": self.cfg.identifier_system, "value": idem_key}],
            "slot": [{"reference": f"Slot/{matches[0]}"}],
            "start": start.isoformat().replace("+00:00", "Z"),
            "end": slot.end.astimezone(UTC).isoformat().replace("+00:00", "Z"),
            "participant": [
                {
                    "actor": {"reference": f"Practitioner/{slot.doctor_external_id}"},
                    "status": "accepted",
                },
                {"actor": patient_actor, "status": "accepted"},
            ],
        }
        resp = await self._http.request(
            "POST",
            "Appointment",
            json=body,
            headers={
                "Content-Type": FHIR_JSON,
                "Accept": FHIR_JSON,
                "Prefer": "return=representation",
                "If-None-Exist": f"identifier={quote(self._identifier_token(idem_key), safe='')}",
            },
        )
        if resp.status_code in (409, 412):
            # Slot busy, or a concurrent create with our identifier won: look again.
            again = await self.find_booking(idem_key)
            if again is not None:
                return again
            raise SlotTakenAtHospital(start.isoformat())
        raise_for_status(resp, what="POST Appointment")
        ref = self._created_id(resp)
        if ref is None:
            ref = await self.find_booking(idem_key)
        if ref is None:
            raise AdapterRejected("FHIR server did not return the Appointment id")
        return ref

    @staticmethod
    def _created_id(resp: httpx.Response) -> str | None:
        if resp.content:
            try:
                body = resp.json()
            except ValueError:
                body = None
            if isinstance(body, dict) and body.get("resourceType") == "Appointment":
                if body.get("id"):
                    return str(body["id"])
        location = str(resp.headers.get("Location") or resp.headers.get("Content-Location") or "")
        if location and "Appointment/" in location:
            return location.split("Appointment/", 1)[1].split("/")[0]
        return None

    async def cancel(self, external_ref: str, idem_key: str) -> None:
        url = f"Appointment/{quote(external_ref, safe='')}"
        resp = await self._http.request("GET", url, headers={"Accept": FHIR_JSON})
        if resp.status_code in (404, 410):
            return
        raise_for_status(resp, what="GET Appointment")
        appt = json_body(resp, what="FHIR")
        if not isinstance(appt, dict) or appt.get("resourceType") != "Appointment":
            raise AdapterRejected("FHIR read did not return an Appointment")
        if appt.get("status") == "cancelled":
            return
        appt["status"] = "cancelled"
        appt.setdefault("cancelationReason", {"text": "Cancelled by patient via WhatsApp"})
        headers = {"Content-Type": FHIR_JSON, "Accept": FHIR_JSON}
        if etag := resp.headers.get("ETag"):
            headers["If-Match"] = etag
        put = await self._http.request("PUT", url, json=appt, headers=headers)
        if put.status_code in (409, 412):
            # Someone changed it under us; the retry layer re-reads and tries again.
            raise AdapterError("FHIR Appointment version conflict")
        raise_for_status(put, what="PUT Appointment")
