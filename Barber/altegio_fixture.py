"""
A fake Altegio server for local runs (ALTEGIO_MOCK=1) and tests.

It answers the same HTTP paths as the real API from fixtures/altegio.json, so
HttpAltegioClient's request building and response parsing run unchanged.
Appointments live in memory: created ones block their time in the grid.
Nothing here ever talks to the network.
"""
from __future__ import annotations

import json
import os
import re
from datetime import date, datetime, timedelta
from typing import Optional
from zoneinfo import ZoneInfo

import httpx

from altegio import HttpAltegioClient

FIXTURE_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fixtures", "altegio.json")


def _minutes(hhmm: str) -> int:
    return int(hhmm[:2]) * 60 + int(hhmm[3:5])


class FixtureBackend:
    def __init__(self, fixture: Optional[dict] = None, tz: str = "Europe/Kyiv"):
        if fixture is None:
            with open(FIXTURE_PATH, encoding="utf-8") as f:
                fixture = json.load(f)
        self.fx = fixture
        self.tz = ZoneInfo(tz)
        self.appointments = {}  # id -> wire-format dict (+ "_loc")
        self.clients = {}  # (loc, client_id) -> {"id", "name", "phone"}
        self.requests = []  # (method, path, params, body) for assertions
        self.fail_next = None  # (status, message) to simulate an API error once
        self.page_cap = None  # simulate a server that returns fewer rows per page than asked
        # OAuth (application token): the app's credentials, tokens issued, tokens Altegio stopped accepting
        self.oauth_client = ("app-id", "app-secret")
        self.oauth_issued = []
        self.oauth_revoked = set()
        self._next_id = 900000001
        self.transactions = []  # wire-format /transactions items (+ "_loc")
        self.overall = {}       # (loc, staff_id or None) -> wire-format analytics/overall data

    # -- test helpers

    def add_appointment(self, location_id, staff_id, start: datetime, duration=3600,
                        phone="", name="", attendance=0, deleted=False, services=None, client_id=None,
                        online=False, api_id="", comment=""):
        appt_id = self._next_id
        self._next_id += 1
        cid = client_id if client_id is not None else (appt_id + 5000 if phone else 0)
        if cid:
            self.clients[(int(location_id), int(cid))] = {"id": cid, "name": name, "phone": phone}
        self.appointments[appt_id] = {
            "_loc": int(location_id),
            "id": appt_id,
            "staff_id": int(staff_id),
            "datetime": start.astimezone(self.tz).isoformat(),
            "seance_length": duration,
            "attendance": attendance,
            "deleted": deleted,
            "client_id": cid,
            "services": services or [],
            "online": online,
            "api_id": api_id,
            "comment": comment,
        }
        return appt_id

    def add_transaction(self, location_id, when: datetime, amount, item_id=5, item_title="Services rendered",
                        account_id=575311, master_id=0, goods=False):
        self.transactions.append({
            "_loc": int(location_id), "id": len(self.transactions) + 700000001,
            "date": when.astimezone(self.tz).strftime("%Y-%m-%d %H:%M:%S"), "amount": amount,
            "expense": {"id": item_id if item_id else "", "title": item_title, "type": 0},
            "account": {"id": account_id, "title": "Каса", "type": 0, "is_cash": True},
            "master": {"id": master_id, "name": "", "position": ""} if master_id else [],
            "sold_item_type": "goods_transaction" if goods else ("service" if item_id == 5 else None),
            "record_id": 0, "visit_id": 0, "comment": ""})

    def set_overall(self, location_id, staff_id=None, **values):
        """values: income, avg_check, occupancy, records, completed, cancelled, new_clients, returning, lost..."""
        money = lambda v: {"current_sum": "%.2f" % v, "previous_sum": "0", "change_percent": 0, "currency": {}}  # noqa: E731
        self.overall[(int(location_id), staff_id)] = {
            "income_total_stats": money(values.get("income", 0)),
            "income_services_stats": money(values.get("income_services", values.get("income", 0))),
            "income_goods_stats": money(values.get("income_goods", 0)),
            "income_average_stats": money(values.get("avg_check", 0)),
            "income_average_services_stats": money(values.get("avg_check", 0)),
            "fullness_stats": {"current_percent": values.get("occupancy", 0), "previous_percent": 0, "change_percent": 0},
            "record_stats": {"current_total_count": values.get("records", 0),
                             "current_completed_count": values.get("completed", 0),
                             "current_pending_count": values.get("pending", 0),
                             "current_canceled_count": values.get("cancelled", 0),
                             "current_canceled_percent": values.get("cancelled_percent", 0)},
            "client_stats": {"total_count": values.get("clients_total", 0), "new_count": values.get("new_clients", 0),
                             "new_percent": values.get("new_percent", 0), "return_count": values.get("returning", 0),
                             "return_percent": values.get("return_percent", 0), "active_count": values.get("active", 0),
                             "lost_count": values.get("lost", 0), "lost_percent": values.get("lost_percent", 0)},
        }

    # -- routing

    def _oauth_token(self, request: httpx.Request) -> httpx.Response:
        """POST /oauth/token, client_credentials with HTTP Basic auth, like Altegio's."""
        import base64
        from urllib.parse import parse_qs
        auth = request.headers.get("Authorization", "")
        try:
            cid, secret = base64.b64decode(auth.split(" ", 1)[1]).decode().split(":", 1)
        except Exception:  # noqa: BLE001
            cid = secret = ""
        form = {k: v[0] for k, v in parse_qs(request.content.decode()).items()}
        if (cid, secret) != self.oauth_client:
            return httpx.Response(401, json={"error": "invalid_client", "error_description": "Client authentication failed"})
        if form.get("grant_type") != "client_credentials" or "location_id" in form:
            return httpx.Response(400, json={"error": "unauthorized_client"})
        token = "app-token-%d" % (len(self.oauth_issued) + 1)
        self.oauth_issued.append(token)
        return httpx.Response(200, json={"access_token": token, "token_type": "Bearer", "expires_in": 3600, "scope": ""})

    def handler(self, request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/oauth/token"):
            self.requests.append((request.method, "/oauth/token", {}, None))
            return self._oauth_token(request)
        user = request.headers.get("Authorization", "").rsplit("User ", 1)[-1]
        if user in self.oauth_revoked:
            return httpx.Response(401, json={"success": False, "data": None, "meta": {"message": "Unauthorized"}})
        path = request.url.path
        path = path[path.index("/api/v1") + len("/api/v1"):] if "/api/v1" in path else path
        params = dict(request.url.params)
        body = json.loads(request.content) if request.content else None
        self.requests.append((request.method, path, params, body))

        if self.fail_next:
            status, msg = self.fail_next
            self.fail_next = None
            return httpx.Response(status, json={"success": False, "data": None, "meta": {"message": msg}})

        routes = [
            ("GET", r"/locations/(\d+)/team_members", self._team_members),
            ("GET", r"/locations/(\d+)/services", self._services),
            ("GET", r"/timetable/dates/(\d+)/([\d-]+)", self._dates),
            ("GET", r"/timetable/seances/(\d+)/(\d+)/([\d-]+)", self._seances),
            ("GET", r"/book_dates/(\d+)", self._book_dates),
            ("GET", r"/book_times/(\d+)/(\d+)/([\d-]+)", self._book_times),
            ("GET", r"/locations/(\d+)/appointments", self._list_appointments),
            ("POST", r"/locations/(\d+)/appointments", self._create),
            ("GET", r"/locations/(\d+)/appointments/(\d+)", self._get_appointment),
            ("PUT", r"/locations/(\d+)/appointments/(\d+)", self._update),
            ("POST", r"/locations/(\d+)/appointments/(\d+)/attendance", self._attendance),
            ("DELETE", r"/locations/(\d+)/appointments/(\d+)", self._delete),
            ("GET", r"/client/(\d+)/(\d+)", self._client),
            ("GET", r"/transactions/(\d+)", self._transactions),
            ("GET", r"/accounts/(\d+)", self._accounts),
            ("GET", r"/company/(\d+)/analytics/overall/?", self._overall),
        ]
        for method, pattern, fn in routes:
            m = re.fullmatch(pattern, path)
            if m and method == request.method:
                status, payload = fn(params, body, *m.groups())
                if payload is None:
                    return httpx.Response(status)
                return httpx.Response(status, json=payload)
        return httpx.Response(404, json={"success": False, "meta": {"message": "not found"}})

    @staticmethod
    def _ok(data, status=200, **extra):
        return status, {"success": True, "data": data, "meta": {}, **extra}

    def _loc(self, loc):
        return self.fx["locations"].get(str(loc), {})

    def _team_members(self, params, body, loc):
        return self._ok(self._loc(loc).get("team_members", []))

    def _services(self, params, body, loc):
        staff = params.get("staff_id") or params.get("team_member_id")
        by_staff = self._loc(loc).get("services_by_staff", {})
        if staff:
            return self._ok(by_staff.get(str(staff), []))
        return self._ok([s for items in by_staff.values() for s in items])

    def _works(self, day: date) -> bool:
        return day.weekday() not in self.fx["schedule"].get("days_off", [])

    def _dates(self, params, body, loc, day):
        start = date.fromisoformat(day)
        return self._ok([(start + timedelta(days=i)).isoformat() for i in range(31)
                         if self._works(start + timedelta(days=i))])

    def _service_length(self, loc, staff, service_id):
        for svc in self._loc(loc).get("services_by_staff", {}).get(str(staff), []):
            attrs = svc.get("attributes", svc)
            if str(svc.get("id")) == str(service_id):
                return int(attrs.get("seance_length") or attrs.get("duration") or attrs.get("length") or 3600)
        return 3600

    def _book_times(self, params, body, loc, staff, day):
        from altegio import compute_free_starts
        d = date.fromisoformat(day)
        service = params.get("service_ids[]")
        length = self._service_length(loc, staff, service) if service else 3600
        grid = self._seances(params, body, loc, staff, day)[1]["data"]
        starts = compute_free_starts(grid, d, length, self.tz, now=datetime.now(self.tz))
        return self._ok([{"time": s.strftime("%H:%M"), "seance_length": length, "sum_length": length,
                          "datetime": s.isoformat()} for s in starts])

    def _book_dates(self, params, body, loc):
        """Like the real API: only the calendar month of `date` (default: this month), from today."""
        staff = params.get("staff_id")
        today = datetime.now(self.tz).date()
        ref = date.fromisoformat(params["date"][:10]) if params.get("date") else today
        working, booking = [], []
        d = date(ref.year, ref.month, 1)
        while d.month == ref.month:
            day, d = d, d + timedelta(days=1)
            if day < today or not self._works(day):
                continue
            d_iso = day.isoformat()
            working.append(d_iso)
            if staff and self._book_times(params, body, loc, staff, d_iso)[1]["data"]:
                booking.append(d_iso)
        return self._ok({"booking_dates": booking, "working_dates": working})

    def _seances(self, params, body, loc, staff, day):
        d = date.fromisoformat(day)
        if not self._works(d):
            return self._ok([])
        sch = self.fx["schedule"]
        step = int(sch.get("step_minutes", 5))
        busy = []
        for b in self.fx.get("busy", []):
            if str(b["staff_id"]) == staff and d.weekday() in b.get("weekdays", []):
                busy.append((_minutes(b["from"]), _minutes(b["to"])))
        for a in self.appointments.values():
            if a["deleted"] or str(a["staff_id"]) != staff or a["_loc"] != int(loc):
                continue
            s = datetime.fromisoformat(a["datetime"]).astimezone(self.tz)
            if s.date() == d:
                m = s.hour * 60 + s.minute
                busy.append((m, m + a["seance_length"] // 60))
        cells = []
        for m in range(_minutes(sch["open"]), _minutes(sch["close"]), step):
            free = not any(lo <= m < hi for lo, hi in busy)
            cells.append({"time": "%02d:%02d" % (m // 60, m % 60), "is_free": free})
        return self._ok(cells)

    def _wire(self, a):
        out = {k: v for k, v in a.items() if k != "_loc"}
        return {"type": "record", "id": str(a["id"]), "attributes": out,
                "relationships": {"client": {"data": {"type": "client", "id": str(a["client_id"])}
                                             if a["client_id"] else None}}}

    def _transactions(self, params, body, loc):
        lo, hi = params.get("start_date", ""), params.get("end_date", "9999")
        rows = [{k: v for k, v in t.items() if k != "_loc"} for t in self.transactions
                if t["_loc"] == int(loc) and lo <= t["date"][:10] <= hi]
        count, page = int(params.get("count", 1000)), int(params.get("page", 1))
        return self._ok(rows[(page - 1) * count: page * count])

    def _accounts(self, params, body, loc):
        return self._ok([{"id": 575311, "title": "Основная касса", "type": 0, "type_slug": "cash"},
                         {"id": 575312, "title": "Расчетный счет", "type": 1, "type_slug": "cashless"},
                         {"id": 587164, "title": "Сейф", "type": 0, "type_slug": "cash"}])

    def _overall(self, params, body, loc):
        staff = params.get("staff_id")
        data = self.overall.get((int(loc), int(staff) if staff else None))
        if data is None:
            self.set_overall(loc, int(staff) if staff else None)
            data = self.overall[(int(loc), int(staff) if staff else None)]
        return self._ok(data)

    def _list_appointments(self, params, body, loc):
        # Like the real API: whole days from start_date..end_date (inclusive); `filter[...]` is
        # NOT supported there (it is silently ignored and the full history comes back).
        lo_day, hi_day = params.get("start_date"), params.get("end_date")
        rows, included = [], []
        for a in self.appointments.values():
            if a["_loc"] != int(loc) or a["deleted"]:
                continue
            if params.get("client_id") and str(a["client_id"]) != params["client_id"]:
                continue
            day = a["datetime"][:10]
            if (not lo_day or day >= lo_day) and (not hi_day or day <= hi_day):
                rows.append(self._wire(a))
                c = self.clients.get((int(loc), a["client_id"]))
                if c and "client" in params.get("include", ""):
                    included.append({"type": "client", "id": str(c["id"]),
                                     "attributes": {"name": c["name"], "phone": c["phone"]}})
        page, limit = int(params.get("page", 1)), int(params.get("count", params.get("limit", 50)))
        limit = min(limit, self.page_cap or limit)
        return self._ok(rows[(page - 1) * limit: page * limit], included=included)

    def _busy_conflict(self, loc, staff, start, length, ignore=None):
        for a in self.appointments.values():
            if a["deleted"] or a["id"] == ignore or a["_loc"] != int(loc) or a["staff_id"] != int(staff):
                continue
            s = datetime.fromisoformat(a["datetime"])
            if s < start + timedelta(seconds=length) and start < s + timedelta(seconds=a["seance_length"]):
                return True
        return False

    def _create(self, params, body, loc):
        for key in ("staff_id", "services", "client", "datetime", "seance_length"):
            if key not in body:
                return 422, {"success": False, "meta": {"message": "%s is required" % key}}
        start = datetime.fromisoformat(body["datetime"])
        if self._busy_conflict(loc, body["staff_id"], start, body["seance_length"]):
            return 422, {"success": False, "meta": {"message": "Team member is busy at this time"}}
        client = body["client"]
        appt_id = self.add_appointment(loc, body["staff_id"], start, body["seance_length"],
                                       phone=client.get("phone", ""), name=client.get("name", ""),
                                       services=[{"id": s["id"]} for s in body["services"]])
        a = self.appointments[appt_id]
        a.update(comment=body.get("comment", ""), api_id=body.get("api_id", ""))
        return self._ok([{**{k: v for k, v in a.items() if k != "_loc"},
                          "client": {"phone": client.get("phone", ""), "name": client.get("name", "")}}], 201)

    def _get_appointment(self, params, body, loc, appt_id):
        a = self.appointments.get(int(appt_id))
        if not a or a["_loc"] != int(loc):
            return 404, {"success": False, "meta": {"message": "Appointment not found"}}
        return self._ok(self._wire(a))

    def _update(self, params, body, loc, appt_id):
        a = self.appointments.get(int(appt_id))
        if not a:
            return 404, {"success": False, "meta": {"message": "Appointment not found"}}
        start = datetime.fromisoformat(body["datetime"])
        if self._busy_conflict(loc, body["staff_id"], start, body["seance_length"], ignore=a["id"]):
            return 422, {"success": False, "meta": {"message": "Team member is busy at this time"}}
        a.update(datetime=start.astimezone(self.tz).isoformat(), staff_id=int(body["staff_id"]),
                 seance_length=body["seance_length"], services=body["services"],
                 comment=body.get("comment", ""), api_id=body.get("api_id", ""),
                 attendance=body.get("attendance", 0))
        return self._ok({k: v for k, v in a.items() if k != "_loc"})

    def _delete(self, params, body, loc, appt_id):
        a = self.appointments.get(int(appt_id))
        if not a or a["_loc"] != int(loc) or a["deleted"]:
            return 404, {"success": False, "meta": {"message": "not found"}}
        a["deleted"] = True
        return 204, None

    def _attendance(self, params, body, loc, appt_id):
        a = self.appointments.get(int(appt_id))
        if not a:
            return 404, {"success": False, "meta": {"message": "Appointment not found"}}
        a["attendance"] = body["attendance"]
        return self._ok({"attendance": body["attendance"], "records": []})

    def _client(self, params, body, loc, client_id):
        c = self.clients.get((int(loc), int(client_id)))
        if not c:
            return 404, {"success": False, "meta": {"message": "Client not found"}}
        return self._ok(c)


def fixture_client(fixture: Optional[dict] = None, tz: str = "Europe/Kyiv", oauth: bool = False, store=None):
    """HttpAltegioClient wired to a FixtureBackend. The backend is on `client.backend`.
    oauth=True: authorised with an application token (AppToken) instead of a user token."""
    from altegio import DEFAULT_BASE_URL, AppToken, token_url
    backend = FixtureBackend(fixture, tz)
    transport = httpx.MockTransport(backend.handler)
    app = AppToken(*backend.oauth_client, token_url(DEFAULT_BASE_URL), transport=transport, store=store) if oauth else None
    client = HttpAltegioClient("mock-partner", None if oauth else "mock-user", tz=tz,
                               transport=transport, min_interval=0, is_mock=True, app_token=app)
    client.backend = backend
    return client
