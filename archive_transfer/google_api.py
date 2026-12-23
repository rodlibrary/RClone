"""Google sign-in and read-only API calls. Tokens stay in memory and are never written to disk."""
import base64
import hashlib
import html
import http.server
import json
import secrets
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import webbrowser

AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_URL = "https://oauth2.googleapis.com/token"
REVOKE_URL = "https://oauth2.googleapis.com/revoke"
USERINFO_URL = "https://openidconnect.googleapis.com/v1/userinfo"
DRIVE_URL = "https://www.googleapis.com/drive/v3"
GMAIL_URL = "https://gmail.googleapis.com/gmail/v1/users/me"
CALENDAR_URL = "https://www.googleapis.com/calendar/v3"

SCOPES = {
    "drive": "https://www.googleapis.com/auth/drive.readonly",
    "gmail": "https://www.googleapis.com/auth/gmail.readonly",
    "calendar": "https://www.googleapis.com/auth/calendar.readonly",
}


class GoogleError(Exception):
    pass


class Cancelled(Exception):
    pass


def load_client(path):
    """Read the OAuth client file that IT downloads from Google Cloud."""
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
        client = data["installed"]
        return client["client_id"], client["client_secret"]
    except (OSError, ValueError) as err:
        raise GoogleError(f"The Google client file couldn't be read: {err}") from err
    except (KeyError, TypeError) as err:
        raise GoogleError("That isn't a \"Desktop app\" client file. In Google Cloud, create an OAuth "
                          "client of type Desktop app and download its JSON.") from err


class Session:
    """One signed-in Google account."""

    def __init__(self, client_id, client_secret, token):
        self.client_id, self.client_secret = client_id, client_secret
        self._access = token["access_token"]
        self._refresh = token.get("refresh_token")
        self._expires = time.time() + float(token.get("expires_in", 3600))
        self.granted = set(token.get("scope", "").split())
        self._lock = threading.Lock()
        self.email = ""

    def services(self):
        return {name for name, scope in SCOPES.items() if scope in self.granted}

    def access_token(self):
        with self._lock:
            if time.time() > self._expires - 120:
                if not self._refresh:
                    raise GoogleError("The sign-in has expired. Sign in again to continue.")
                token = _post(TOKEN_URL, {"client_id": self.client_id, "client_secret": self.client_secret,
                                          "refresh_token": self._refresh, "grant_type": "refresh_token"})
                self._access = token["access_token"]
                self._expires = time.time() + float(token.get("expires_in", 3600))
            return self._access

    def rclone_token(self):
        expiry = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(self._expires))
        return json.dumps({"access_token": self.access_token(), "token_type": "Bearer",
                           "refresh_token": self._refresh or "", "expiry": expiry})

    def get(self, url, params=None, stop=None):
        """GET JSON, waiting and retrying when Google asks us to slow down."""
        if params:
            url += "?" + urllib.parse.urlencode(params, doseq=True)
        for attempt in range(8):
            if stop is not None and stop.is_set():
                raise Cancelled
            req = urllib.request.Request(url, headers={"Authorization": "Bearer " + self.access_token()})
            try:
                with urllib.request.urlopen(req, timeout=120) as res:
                    return json.load(res)
            except urllib.error.HTTPError as err:
                body = err.read().decode("utf-8", "replace")
                busy = err.code in (429, 500, 502, 503, 504) or (
                    err.code == 403 and ("ateLimitExceeded" in body or "RATE_LIMIT" in body))
                if not busy or attempt == 7:
                    raise GoogleError(f"Google refused the request ({err.code}): {_reason(body)}") from err
            except (urllib.error.URLError, TimeoutError, ConnectionError, ValueError) as err:
                if attempt == 7:
                    raise GoogleError(f"Couldn't reach Google: {err}") from err
            pause = min(60, 2 ** attempt) + secrets.randbelow(1000) / 1000
            if stop is not None:
                stop.wait(pause)
            else:
                time.sleep(pause)

    def pages(self, url, params, key, stop=None):
        params = dict(params)
        while True:
            page = self.get(url, params, stop)
            yield page, page.get(key, [])
            if not page.get("nextPageToken"):
                return
            params["pageToken"] = page["nextPageToken"]

    def shared_drives(self):
        found = []
        for _, drives in self.pages(DRIVE_URL + "/drives", {"pageSize": 100}, "drives"):
            found += [(d["name"], d["id"]) for d in drives]
        return sorted(found, key=lambda d: d[0].casefold())

    def revoke(self):
        """Withdraw this app's access. Returns True once Google confirms."""
        try:
            _post(REVOKE_URL, {"token": self._refresh or self._access})
            return True
        except GoogleError:
            return False


def _reason(body):
    try:
        err = json.loads(body)["error"]
        return err["message"] if isinstance(err, dict) else str(err)
    except (ValueError, KeyError, TypeError):
        return body[:200]


def _post(url, fields):
    req = urllib.request.Request(url, data=urllib.parse.urlencode(fields).encode())
    try:
        with urllib.request.urlopen(req, timeout=60) as res:
            body = res.read()
            return json.loads(body) if body.strip() else {}
    except urllib.error.HTTPError as err:
        raise GoogleError(f"Google refused the sign-in: {_reason(err.read().decode('utf-8', 'replace'))}") from err
    except (urllib.error.URLError, TimeoutError, ConnectionError, ValueError) as err:
        raise GoogleError(f"Couldn't reach Google: {err}") from err


def sign_in(client_id, client_secret, services, stop, open_browser=webbrowser.open, timeout=600):
    """Sign in through the person's own browser. This app never sees their password."""
    state, verifier = secrets.token_urlsafe(32), secrets.token_urlsafe(64)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    answer = {}

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            query = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
            if not secrets.compare_digest(query.get("state", [""])[0], state):
                self.send_error(404)
                return
            answer.update({k: v[0] for k, v in query.items()})
            text = ("Sign-in was not completed. Return to Google Archive Transfer to try again."
                    if "error" in answer else
                    "You're signed in. Close this tab and return to Google Archive Transfer.")
            body = f"<!doctype html><meta charset=utf-8><title>Google Archive Transfer</title><p>{html.escape(text)}".encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    with http.server.HTTPServer(("127.0.0.1", 0), Handler) as server:
        server.timeout = 0.5
        redirect = f"http://127.0.0.1:{server.server_port}"
        open_browser(AUTH_URL + "?" + urllib.parse.urlencode({
            "client_id": client_id, "redirect_uri": redirect, "response_type": "code",
            "scope": " ".join(["openid", "email"] + [SCOPES[s] for s in sorted(services)]),
            "state": state, "code_challenge": challenge, "code_challenge_method": "S256",
            "access_type": "offline", "prompt": "consent select_account"}))
        deadline = time.time() + timeout
        while not answer:
            if stop.is_set():
                raise Cancelled
            if time.time() > deadline:
                raise GoogleError("Nobody finished signing in within 10 minutes. Try again.")
            server.handle_request()
    if "code" not in answer:
        raise GoogleError(f"Sign-in was not completed ({answer.get('error', 'no code')}).")
    token = _post(TOKEN_URL, {"client_id": client_id, "client_secret": client_secret,
                              "code": answer["code"], "code_verifier": verifier,
                              "redirect_uri": redirect, "grant_type": "authorization_code"})
    session = Session(client_id, client_secret, token)
    session.email = session.get(USERINFO_URL, stop=stop).get("email", "")
    return session
