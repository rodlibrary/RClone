"""A pretend Google account. rclone reaches it through a local TLS proxy; nothing leaves this computer."""
import base64
import hashlib
import http.server
import json
import re
import socketserver
import ssl
import subprocess
import threading
import urllib.parse

FOLDER = "application/vnd.google-apps.folder"
DOC = "application/vnd.google-apps.document"
FORM = "application/vnd.google-apps.form"
SHORTCUT = "application/vnd.google-apps.shortcut"
DOCX = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
FILES, MESSAGES, SEEN = {}, {}, []
BROKEN = {"corrupt": set(), "missing": set()}


def add(fid, name, parent, data=None, mime="text/plain", created="2009-03-04T05:06:07.123Z",
        modified="2011-02-03T04:05:06.789Z", **extra):
    f = {"id": fid, "name": name, "parents": [parent], "mimeType": mime, "createdTime": created,
         "modifiedTime": modified, "trashed": False, "owners": [{"emailAddress": "dean@example.edu"}],
         "capabilities": {"canDownload": True}, **extra}
    if mime == DOC:
        f["exportLinks"] = {DOCX: "https://docs.google.com/export?id=" + fid}
    if data is not None:
        f.update(size=str(len(data)), md5Checksum=hashlib.md5(data).hexdigest(), _data=data)
    FILES[fid] = f


def mail(mid, date_ms, subject, body=b"Hello"):
    raw = (f"From: Dean <dean@example.edu>\r\nTo: staff@example.edu\r\nSubject: {subject}\r\n"
           f"Message-ID: <{mid}@example.edu>\r\nDate: Mon, 01 Jan 2018 10:00:00 -0600\r\n\r\n").encode() + body
    MESSAGES[mid] = {"id": mid, "threadId": "t" + mid, "internalDate": str(date_ms), "labelIds": ["INBOX", "L1"],
                     "raw": base64.urlsafe_b64encode(raw).decode().rstrip("="), "_raw": raw}


EVENTS = [
    {"id": "e1", "iCalUID": "e1@google.com", "status": "confirmed", "summary": "Senate; budget, review",
     "created": "2017-01-02T03:04:05.000Z", "updated": "2017-02-02T03:04:05.000Z",
     "start": {"dateTime": "2017-03-01T09:00:00-06:00", "timeZone": "America/Chicago"},
     "end": {"dateTime": "2017-03-01T10:00:00-06:00", "timeZone": "America/Chicago"},
     "description": "Línea larga " * 20, "organizer": {"email": "dean@example.edu"},
     "attendees": [{"email": "a@example.edu", "responseStatus": "accepted"}]},
    {"id": "r1", "iCalUID": "r1@google.com", "status": "confirmed", "summary": "Weekly staff",
     "created": "2016-01-02T03:04:05.000Z", "updated": "2016-02-02T03:04:05.000Z",
     "start": {"dateTime": "2016-03-01T09:00:00-06:00", "timeZone": "America/Chicago"},
     "end": {"dateTime": "2016-03-01T10:00:00-06:00", "timeZone": "America/Chicago"},
     "recurrence": ["RRULE:FREQ=WEEKLY;COUNT=5"]},
    {"id": "r1_x", "status": "cancelled", "recurringEventId": "r1",
     "originalStartTime": {"dateTime": "2016-03-15T09:00:00-05:00", "timeZone": "America/Chicago"}},
    {"id": "d1", "iCalUID": "d1@google.com", "status": "confirmed", "summary": "Commencement",
     "created": "2018-01-02T03:04:05.000Z", "updated": "2018-02-02T03:04:05.000Z",
     "start": {"date": "2018-05-12"}, "end": {"date": "2018-05-13"}},
]


def reset():
    FILES.clear(); MESSAGES.clear(); SEEN.clear()
    BROKEN["corrupt"].clear(); BROKEN["missing"].clear()
    add("ROOTID0000000", "My Drive", "none", mime=FOLDER)
    add("folderA00000", "Minutes", "ROOTID0000000", mime=FOLDER, created="2008-01-01T00:00:00.000Z",
        modified="2010-01-01T00:00:00.000Z")
    add("folderA00001", "Minutes", "ROOTID0000000", mime=FOLDER)  # Drive allows two folders with one name
    add("folderB00000", "Empty box", "ROOTID0000000", mime=FOLDER)
    add("file00000001", "jan.txt", "folderA00000", b"January minutes")
    add("file00000002", "feb.txt", "folderA00001", b"February minutes")
    add("file00000003", "same.txt", "ROOTID0000000", b"first copy", created="2001-01-01T00:00:00.000Z")
    add("file00000004", "same.txt", "ROOTID0000000", b"second, different copy")
    add("file00000005", "SAME.txt", "ROOTID0000000", b"third, differs only by case")
    add("file00000006", 'Budget: Q1/Q2 "final"? [v1]*.txt', "ROOTID0000000", b"odd characters")
    add("file00000007", "ends with dot.", "ROOTID0000000", b"dot")
    add("file00000008", "=HYPERLINK(1).txt", "ROOTID0000000", b"formula")
    add("file00000009", "100%.txt", "ROOTID0000000", b"percent")
    add("file00000010", "empty.txt", "ROOTID0000000", b"")
    add("gdoc00000001", "Charter", "ROOTID0000000", mime=DOC, created="2012-01-01T00:00:00.000Z")
    add("file00000011", "Charter.docx", "ROOTID0000000", b"a real Word file")  # clashes with the exported Doc
    add("gform0000001", "Survey", "folderA00000", mime=FORM)
    add("short0000001", "Shortcut to jan", "ROOTID0000000", mime=SHORTCUT,
        shortcutDetails={"targetId": "file00000001", "targetMimeType": "text/plain"})
    mail("m1", 1514822400000, "Welcome")
    mail("m2", 1546300800000, "=cmd()", b"From the desk of\r\n>From quoted\r\nbye")


def clean(f):
    return {k: v for k, v in f.items() if not k.startswith("_")}


class API(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        pass

    def send(self, body, code=200, ctype="application/json"):
        if not isinstance(body, bytes):
            body = json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        self.rfile.read(int(self.headers.get("Content-Length", 0)))
        SEEN.append(("POST", self.path))
        if self.path == "/token":
            return self.send({"access_token": "tok", "refresh_token": "ref", "expires_in": 3600, "token_type": "Bearer",
                              "scope": " ".join("https://www.googleapis.com/auth/%s.readonly" % s
                                                for s in ("drive", "gmail", "calendar"))})
        if self.path == "/revoke":
            return self.send({})
        self.send({"error": {"code": 405, "message": "writes are not expected"}}, 405)

    do_PATCH = do_PUT = do_DELETE = do_POST

    def do_GET(self):
        url = urllib.parse.urlsplit(self.path)
        q = {k: v[0] for k, v in urllib.parse.parse_qs(url.query).items()}
        path = url.path.replace("/drive/v3", "", 1)
        SEEN.append(("GET", self.path))
        if path == "/userinfo":
            return self.send({"email": "dean@example.edu"})
        if path == "/about":
            return self.send({"exportFormats": {DOC: [DOCX, "application/pdf"]}, "importFormats": {}})
        if path == "/export":  # docs.google.com
            return self.send(b"exported " + FILES[q["id"]]["name"].encode(), ctype=DOCX)
        if path == "/drives":
            return self.send({"drives": [{"id": "sd1", "name": "Provost records"}]})
        if path == "/files":
            query = q.get("q", "")
            parents = {("ROOTID0000000" if p == "root" else p) for p in re.findall(r"'([^']+)' in parents", query)}
            found = [clean(f) for f in FILES.values() if not parents or parents & set(f["parents"])]
            found = [f for f in found if f["parents"] != ["none"]]
            if f"mimeType!='{SHORTCUT}'" in query:
                found = [f for f in found if f["mimeType"] != SHORTCUT]
            return self.send({"files": found})
        m = re.fullmatch(r"/files/([^/]+)", path)
        if m:
            f = FILES.get("ROOTID0000000" if m[1] == "root" else m[1])
            if not f:
                return self.send({"error": {"code": 404, "message": "File not found"}}, 404)
            if q.get("alt") == "media":
                if f["id"] in BROKEN["missing"]:
                    return self.send({"error": {"code": 403, "message": "Download refused",
                                                "errors": [{"reason": "cannotDownloadFile"}]}}, 403)
                data = f["_data"]
                if f["id"] in BROKEN["corrupt"]:
                    data = b"X" * len(data)
                return self.send(data, ctype="text/plain")
            return self.send(clean(f))
        if path == "/gmail/messages":
            return self.send({"messages": [{"id": i} for i in MESSAGES]})
        if path == "/gmail/labels":
            return self.send({"labels": [{"id": "L1", "name": "Committees/Senate"}]})
        m = re.fullmatch(r"/gmail/messages/(\w+)", path)
        if m:
            return self.send(clean(MESSAGES[m[1]]))
        if path == "/cal/users/me/calendarList":
            return self.send({"items": [
                {"id": "dean@example.edu", "summary": "Dean / main", "accessRole": "owner", "timeZone": "America/Chicago"},
                {"id": "other@example.edu", "summary": "Someone else", "accessRole": "reader"}]})
        if path.startswith("/cal/calendars/"):
            return self.send({"summary": "Dean", "timeZone": "America/Chicago", "items": EVENTS})
        self.send({"error": {"code": 404, "message": "no such page " + path}}, 404)


class Threaded(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True

    def handle_error(self, *a):
        pass


def start(folder):
    """Returns (plain http base URL for the app, environment for rclone)."""
    run = lambda *a: subprocess.run(["openssl", *a], cwd=folder, check=True, capture_output=True)
    run("req", "-x509", "-newkey", "rsa:2048", "-nodes", "-keyout", "ca.key", "-out", "ca.pem", "-days", "2", "-subj", "/CN=Test CA")
    run("req", "-newkey", "rsa:2048", "-nodes", "-keyout", "s.key", "-out", "s.csr", "-subj", "/CN=www.googleapis.com")
    (folder / "ext").write_text("subjectAltName=DNS:www.googleapis.com,DNS:docs.google.com,DNS:oauth2.googleapis.com")
    run("x509", "-req", "-in", "s.csr", "-CA", "ca.pem", "-CAkey", "ca.key", "-CAcreateserial", "-out", "s.pem",
        "-days", "2", "-extfile", "ext")
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(folder / "s.pem", folder / "s.key")

    class Proxy(API):
        def do_CONNECT(self):
            self.send_response(200)
            self.end_headers()
            self.wfile.flush()
            self.connection = ctx.wrap_socket(self.connection, server_side=True)
            self.rfile = self.connection.makefile("rb")
            self.wfile = socketserver._SocketWriter(self.connection)
            self.close_connection = False

    plain, proxy = Threaded(("127.0.0.1", 0), API), Threaded(("127.0.0.1", 0), Proxy)
    for s in (plain, proxy):
        threading.Thread(target=s.serve_forever, daemon=True).start()
    return (f"http://127.0.0.1:{plain.server_port}",
            {"HTTPS_PROXY": f"http://127.0.0.1:{proxy.server_port}", "NO_PROXY": "", "no_proxy": "",
             "https_proxy": f"http://127.0.0.1:{proxy.server_port}", "RCLONE_CA_CERT": str(folder / "ca.pem"),
             "RCLONE_LOW_LEVEL_RETRIES": "2"})
