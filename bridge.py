"""Read-only Attendance Connect bridge. Python 3.10+, standard library only."""
from __future__ import annotations
import argparse
from collections import defaultdict, deque
import datetime as dt
import http.cookiejar
import ipaddress
import json
import os
import re
import ssl
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from html.parser import HTMLParser
from pathlib import Path

BASE = Path(__file__).resolve().parent
MAX_HTML = 2_000_000
HEX48 = re.compile(r"[a-f0-9]{48}\Z")
HEX64 = re.compile(r"[a-f0-9]{64}\Z")
ID = re.compile(r"[A-Za-z0-9_.-]{1,32}\Z")
CLOCK = re.compile(r"(?:[01]\d|2[0-3]):[0-5]\d\Z")
EXPECTED_FIELDS = {"txtUserId", "txtDOB", "ddlMonth", "ddlYear", "btnFetch"}
OFFROLL_FIELDS = {"txtUserId", "ddlMonth", "ddlYear", "btnFetch"}

class BridgeError(Exception):
    """Safe error category only; no personal data."""

class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None

def opener(cookiejar=None):
    handlers = [urllib.request.ProxyHandler({}), NoRedirect(),
                urllib.request.HTTPSHandler(context=ssl.create_default_context())]
    if cookiejar is not None:
        handlers.append(urllib.request.HTTPCookieProcessor(cookiejar))
    return urllib.request.build_opener(*handlers)

def read_limited(response, maximum):
    content = response.read(maximum + 1)
    if len(content) > maximum:
        raise BridgeError("Response too large")
    return content

def validate_portal(url):
    u = urllib.parse.urlsplit(url)
    if (u.scheme != "https" or not u.hostname or u.username or u.password
            or u.query or u.fragment or not u.path.endswith("/api.php")):
        raise BridgeError("Portal must be a dedicated HTTPS api.php URL")
    return url

def validate_source(url):
    u = urllib.parse.urlsplit(url)
    try:
        ip = ipaddress.IPv4Address(u.hostname or "")
        private = any(ip in ipaddress.IPv4Network(cidr) for cidr in
                      ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16"))
        port = u.port
    except ValueError as exc:
        raise BridgeError("Source must be an approved private IPv4 URL") from exc
    if (u.scheme not in ("http", "https") or not private or u.username
            or u.password or u.query or u.fragment or not u.path.lower().endswith("/default.aspx")
            or port is not None and not 1 <= port <= 65535):
        raise BridgeError("Source must be the approved private attendance endpoint")
    return url

def normalized(value):
    return " ".join(value.split()).casefold()

def header(value):
    return re.sub(r"[^a-z0-9]", "", value.casefold())

def check_request(request, employees):
    if not isinstance(request, dict) or set(request) not in ({"employee", "dob", "month", "year"}, {"employee", "dob", "month", "year", "type"}):
        raise BridgeError("Invalid request")
    emp, dob, month, year = (request[k] for k in ("employee", "dob", "month", "year"))
    if not isinstance(emp, str) or not ID.fullmatch(emp) or emp not in employees:
        raise BridgeError("Employee not approved on bridge")
    record = employees[emp]
    expected = record.get("name") if isinstance(record,dict) else record
    role = record.get("type", "onroll") if isinstance(record,dict) else "onroll"
    if role not in ("onroll", "offroll") or request.get("type", role) != role:
        raise BridgeError("Employee category mismatch")
    if not isinstance(expected, str) or not expected.strip():
        raise BridgeError("Employee approval missing")
    if role == "offroll" and dob is None:
        pass
    elif not isinstance(dob, str) or not re.fullmatch(r"\d{2}-\d{2}-\d{4}", dob):
        raise BridgeError("Invalid date of birth")
    if role == "onroll":
        try: parsed = dt.datetime.strptime(dob, "%d-%m-%Y").date()
        except ValueError as exc: raise BridgeError("Invalid date of birth") from exc
        if not dt.date(1900, 1, 1) <= parsed <= dt.date.today():
            raise BridgeError("Invalid date of birth")
    else:
        if dob is not None: raise BridgeError("Off-roll lookup must not include DOB")
    if type(year) is not int or type(month) is not int or not (2025 <= year <= dt.date.today().year and 1 <= month <= 12):
        raise BridgeError("Invalid attendance month")
    return emp, dob, month, year, expected

class AttendanceHTML(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.form = None
        self.form_count = 0
        self.in_form = False
        self.hidden = {}
        self.fields = set()
        self.select = None
        self.options = {}
        self.submit = None
        self.tables = []
        self.table = None
        self.depth = 0
        self.row = None
        self.cell = None

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag == "form":
            self.form_count += 1
            if a.get("id") == "form1":
                self.in_form = True
                self.form = (a.get("method", "").lower(), a.get("action", ""))
        if self.in_form:
            if tag == "input":
                key = a.get("name")
                if key:
                    self.fields.add(key)
                    if a.get("type", "").lower() == "hidden":
                        if key in self.hidden: raise BridgeError("Duplicate hidden form field")
                        self.hidden[key] = a.get("value", "")
                    if key == "btnFetch" and a.get("type", "").lower() == "submit":
                        self.submit = a.get("value", "")
            if tag == "select":
                self.select = a.get("name")
                if self.select:
                    self.fields.add(self.select)
                    self.options[self.select] = set()
            if tag == "option" and self.select:
                self.options[self.select].add(a.get("value", ""))
        if tag == "table":
            self.depth += 1
            if self.depth == 1:
                self.table = []
        if self.depth == 1 and tag == "tr":
            self.row = {"class": a.get("class", ""), "cells": [], "tags": []}
        if self.depth == 1 and tag in ("th", "td") and self.row is not None:
            self.cell = []
            self.row["tags"].append(tag)

    def handle_data(self, data):
        if self.cell is not None and self.depth == 1:
            self.cell.append(data)

    def handle_endtag(self, tag):
        if tag == "form":
            self.in_form = False
        if tag == "select":
            self.select = None
        if self.depth == 1 and tag in ("th", "td") and self.cell is not None and self.row is not None:
            self.row["cells"].append(" ".join("".join(self.cell).split()))
            self.cell = None
        if self.depth == 1 and tag == "tr" and self.row is not None:
            self.table.append(self.row)
            self.row = None
        if tag == "table" and self.depth:
            self.depth -= 1
            if self.depth == 0:
                self.tables.append(self.table)
                self.table = None

def parse_html(content):
    p = AttendanceHTML()
    p.feed(content)
    p.close()
    return p

def form_payload(page, source_url, employee, dob, month, year, role="onroll"):
    if page.form_count != 1 or page.form is None or page.form[0] != "post":
        raise BridgeError("Unrecognized source form")
    action = urllib.parse.urljoin(source_url, page.form[1])
    if action != source_url:
        raise BridgeError("Unexpected form destination")
    fields = OFFROLL_FIELDS if role == "offroll" else EXPECTED_FIELDS
    if not fields <= page.fields or not {"__VIEWSTATE", "__EVENTVALIDATION"} <= page.hidden.keys() or not page.submit:
        raise BridgeError("Source form fields changed")
    if str(month) not in page.options.get("ddlMonth", set()) or str(year) not in page.options.get("ddlYear", set()):
        raise BridgeError("Period unavailable in source")
    payload = dict(page.hidden)
    payload.update(txtUserId=employee, ddlMonth=str(month), ddlYear=str(year), btnFetch=page.submit)
    if role == "onroll": payload["txtDOB"] = dob
    return payload

def normalize_punch(value):
    value = value.strip()
    if not value:
        return ""
    m = re.fullmatch(r"([0-9]{1,2}):([0-9]{2})(?::([0-9]{2}))?(?:\s*([AP]M))?", value, re.IGNORECASE)
    if not m:
        raise BridgeError("Unrecognized punch format")
    hour, minute = int(m[1]), int(m[2])
    second = int(m[3] or 0)
    if minute > 59 or second > 59:
        raise BridgeError("Unrecognized punch format")
    if m[4]:
        if not 1 <= hour <= 12:
            raise BridgeError("Unrecognized punch format")
        hour = hour % 12 + (12 if m[4].upper() == "PM" else 0)
    elif hour > 23:
        raise BridgeError("Unrecognized punch format")
    return f"{hour:02d}:{minute:02d}"

def parse_attendance(page, month, year, expected_name):
    expected_headers = ["attendancedate", "employeename", "intime", "outtime"]
    candidates = []
    for table in page.tables:
        if table and [header(s) for s in table[0]["cells"]] == expected_headers:
            candidates.append(table)
    if len(candidates) != 1:
        raise BridgeError("Attendance table not found or ambiguous")
    rows, seen = [], set()
    verified = False
    for row in candidates[0][1:]:
        if len(row["cells"]) != 4:
            raise BridgeError("Unexpected attendance columns")
        date, name, in_time, out_time = row["cells"]
        if not re.fullmatch(r"\d{2}-\d{2}-\d{4}", date):
            raise BridgeError("Invalid record date")
        try:
            d = dt.datetime.strptime(date, "%d-%m-%Y").date()
        except ValueError as exc:
            raise BridgeError("Invalid record date") from exc
        if d.month != month or d.year != year or date in seen:
            raise BridgeError("Result period mismatch or duplicate")
        seen.add(date)
        if name:
            if normalized(name) != normalized(expected_name):
                raise BridgeError("Employee identity mismatch")
            verified = True
        elif in_time or out_time:
            raise BridgeError("Unverified employee record")
        in_time, out_time = normalize_punch(in_time), normalize_punch(out_time)
        rows.append({"date": date, "in": in_time or None, "out": out_time or None,
                     "sunday": "sunday-row" in row["class"].split()})
    if not verified or not 1 <= len(rows) <= 31:
        raise BridgeError("No identity-verified attendance records")
    return {"name": expected_name, "rows": rows}

def fetch_attendance(source_url, request, employees):
    employee, dob, month, year, expected = check_request(request, employees)
    record = employees[employee]
    role = record.get("type", "onroll") if isinstance(record, dict) else "onroll"
    if role == "offroll":
        u = urllib.parse.urlsplit(source_url)
        source_url = urllib.parse.urlunsplit((u.scheme,u.netloc,"/Offroll.aspx","",""))
    browser = opener(http.cookiejar.CookieJar())
    headers = {"User-Agent": "AttendanceConnect-ApprovedBridge/1.0", "Accept": "text/html"}
    def get_html(req):
        with browser.open(req, timeout=12) as response:
            if response.geturl() != source_url or response.status != 200:
                raise BridgeError("Unexpected source response")
            charset = response.headers.get_content_charset() or "utf-8"
            return parse_html(read_limited(response, MAX_HTML).decode(charset, "strict"))
    page = get_html(urllib.request.Request(source_url, headers=headers))
    payload = form_payload(page, source_url, employee, dob, month, year, role)
    encoded = urllib.parse.urlencode(payload).encode("utf-8")
    result = get_html(urllib.request.Request(source_url, data=encoded, headers={
        **headers, "Content-Type": "application/x-www-form-urlencoded", "Referer": source_url},
        method="POST"))
    return parse_attendance(result, month, year, expected)

class Portal:
    def __init__(self, url, token):
        self.url = validate_portal(url)
        if not isinstance(token, str) or not HEX64.fullmatch(token): raise BridgeError("Invalid bridge token")
        self.token = token
        self.http = opener()

    def call(self, action, payload):
        req = urllib.request.Request(self.url + "?action=" + action,
            data=json.dumps(payload, separators=(",", ":")).encode(),
            headers={"Content-Type": "application/json", "Accept": "application/json",
                     "X-Bridge-Token": self.token, "User-Agent":"AttendanceConnect-Bridge/1.0"},
            method="POST")
        with self.http.open(req, timeout=15) as response:
            if response.status != 200:
                raise BridgeError("Unexpected portal response")
            result = json.loads(read_limited(response, 65536))
            if not isinstance(result, dict): raise BridgeError("Invalid portal response")
            return result

def load_config(path):
    c = json.loads(Path(path).read_text(encoding="utf-8"))
    if c.get("live_enabled") is not True:
        raise BridgeError("Live bridge disabled; obtain IT approval and run approved setup")
    if not isinstance(c.get("employees"), dict) or not c["employees"]:
        raise BridgeError("No employee approved on this bridge")
    for emp, name in c["employees"].items():
        if isinstance(name, dict):
            role=name.get("type");name=name.get("name")
            if role not in ("onroll", "offroll"): raise BridgeError("Invalid employee category")
        if not ID.fullmatch(emp) or not isinstance(name, str) or not 1 <= len(name.strip()) <= 100:
            raise BridgeError("Invalid employee allowlist")
    c["source_url"] = validate_source(c["source_url"])
    c["portal_url"] = validate_portal(c["portal_url"])
    if not HEX64.fullmatch(c.get("bridge_token","")):
        raise BridgeError("Invalid bridge token")
    return c

def reason(err):
    """Safe to print: BridgeError texts are fixed; other errors show only a type or HTTP status."""
    if isinstance(err, BridgeError): return str(err)
    if isinstance(err, urllib.error.HTTPError): return "HTTP %s" % err.code
    if isinstance(err, urllib.error.URLError): return "Cannot reach server: %s" % type(err.reason).__name__
    return type(err).__name__

def run(path):
    c = load_config(path)
    portal = Portal(c["portal_url"], c["bridge_token"])
    print("Attendance Connect bridge started. Approved employee requests only. Ctrl+C to stop.", flush=True)
    delay = 3
    next_log = 0.0
    submissions = defaultdict(deque)  # Independent in-memory source limit per approved employee.
    while True:
        try:
            claim = portal.call("claim", {})
            delay = 3
            if claim.get("job") is None:
                if time.monotonic() >= next_log:
                    print("Bridge connected; waiting for requests.", flush=True)
                    next_log = time.monotonic() + 60
                time.sleep(delay)
                continue
            job, lease = claim.get("job"), claim.get("lease")
            if not isinstance(job, str) or not HEX48.fullmatch(job) or not isinstance(lease, str) or not HEX48.fullmatch(lease):
                raise BridgeError("Invalid job lease")
            # Independent employee allowlist: cannot submit arbitrary IDs from Hostinger.
            response = {"job": job, "lease": lease, "ok": False}
            try:
                request = claim.get("request")
                emp, *_ = check_request(request, c["employees"])
                history = submissions[emp]
                stamp = time.monotonic()
                while history and history[0] <= stamp - 3600: history.popleft()
                if len(history) >= 12 or (history and history[-1] > stamp - 12):
                    raise BridgeError("Local source rate limit")
                history.append(stamp)
                response["result"] = fetch_attendance(c["source_url"], request, c["employees"])
                response["ok"] = True
                print("Approved lookup completed.", flush=True)
            except (BridgeError, OSError, ValueError, UnicodeError, LookupError) as err:
                print("Lookup failed; no records released. REASON: " + reason(err), flush=True)
            finally:
                # Do not write DOB, HTML, credentials or attendance to local disk/log.
                claim = None
                request = None
            portal.call("complete", response)
            response = None
            time.sleep(delay)
        except (BridgeError, OSError, ValueError, UnicodeError) as err:
            print("Portal connection/job issue (" + reason(err) + "); retrying poll (no source replay).", flush=True)
            time.sleep(delay)
            delay = min(30, delay*2)

def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", default=str(BASE / "bridge-config.json"))
    args = parser.parse_args()
    try:
        run(args.config)
    except KeyboardInterrupt:
        print("\nBridge stopped.")
    except (BridgeError, OSError, ValueError, KeyError, TypeError):
        print("Bridge configuration is missing or invalid. Run SETUP.bat after IT approval.", file=sys.stderr)
        raise SystemExit(1)

if __name__ == "__main__":
    main()
