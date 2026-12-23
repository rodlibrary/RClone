"""Runs one transfer: scan, copy with rclone, check every file, package as a BagIt bag."""
import collections
import csv
import dataclasses
import datetime as dt
import json
import os
import platform
import re
import shutil
import subprocess
import threading
import time

from . import __version__, calendars, fsutil, google_api, mail

FORMATS = {
    "Microsoft Office (docx, xlsx, pptx)": "docx,xlsx,pptx,svg",
    "OpenDocument (odt, ods, odp)": "odt,ods,odp,svg",
    "PDF": "pdf",
}
MIN_RCLONE = (1, 66)
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


class TransferError(Exception):
    pass


@dataclasses.dataclass
class Job:
    office: str
    operator: str
    name: str
    dest: str                       # folder that will hold the transfer
    account: str = ""
    notes: str = ""
    services: tuple = ("drive",)
    drive_kind: str = "my"          # my | shared_with_me | shared_drive
    drive_id: str = ""
    drive_label: str = "My Drive"
    folder_id: str = ""             # limit to one folder
    doc_format: str = "docx,xlsx,pptx,svg"
    follow_shortcuts: bool = False
    gmail_query: str = ""
    gmail_spam_trash: bool = False
    gmail_mbox: bool = False
    calendars_shared: bool = False

    @property
    def root(self):
        return os.path.join(self.dest, self.name)

    def source_settings(self):
        keep = dataclasses.asdict(self)
        for key in ("operator", "notes", "dest", "name"):
            keep.pop(key)
        keep["services"] = sorted(keep["services"])
        return keep


def folder_id_from_link(text):
    """Accept a Drive folder link or a bare ID. Returns "" for blank input."""
    text = text.strip()
    if not text:
        return ""
    match = re.search(r"/folders/([\w-]{10,})", text) or re.search(r"[?&]id=([\w-]{10,})", text)
    if match:
        return match.group(1)
    if re.fullmatch(r"[\w-]{10,}", text):
        return text
    raise TransferError("That doesn't look like a Google Drive folder link. Open the folder in Drive and "
                        "copy the address from the browser.")


def check_name(name):
    name = name.strip()
    if not name or re.search(r'[<>:"/\\|?*\x00-\x1f]', name) or name[-1] in ". " or name.startswith("."):
        raise TransferError('The transfer name can\'t be blank, end with a period, or use < > : " / \\ | ? *')
    return name


def find_rclone(setting=""):
    here = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    exe = "rclone.exe" if fsutil.WINDOWS else "rclone"
    for path in (setting, os.path.join(here, exe), shutil.which("rclone")):
        if path and os.path.isfile(path):
            return path
    return ""


def rclone_version(path):
    try:
        out = subprocess.run([path, "version"], capture_output=True, text=True, timeout=30,
                             creationflags=NO_WINDOW).stdout
    except (OSError, subprocess.SubprocessError) as err:
        raise TransferError(f"rclone couldn't be started: {err}") from err
    match = re.search(r"rclone v(\d+)\.(\d+)(\S*)", out)
    if not match:
        raise TransferError("That program doesn't look like rclone.")
    if (int(match[1]), int(match[2])) < MIN_RCLONE:
        raise TransferError(f"rclone {MIN_RCLONE[0]}.{MIN_RCLONE[1]} or newer is needed. This is {match[1]}.{match[2]}.")
    return f"{match[1]}.{match[2]}{match[3]}"


def _cell(value):
    """Stop a spreadsheet program running text such as =HYPERLINK(...) as a formula."""
    text = "" if value is None else str(value)
    return "'" + text if text[:1] in ("=", "+", "-", "@", "\t", "\r") else text


class Transfer:
    """progress(stage, done, total, detail) and log(text) may be called from any thread."""

    def __init__(self, job, session, rclone, progress=lambda *a: None, log=lambda t: None, extra_env=None):
        self.job, self.session, self.rclone = job, session, rclone
        self.progress, self._log_ui = progress, log
        self.extra_env = extra_env or {}
        self.stop = threading.Event()
        self.items, self.folders, self.unexportable = [], [], []
        self.mail_ids, self.calendars = [], []
        self.mail_rows, self.calendar_rows = [], []
        self.failures, self.date_notes = [], []
        self.started = None
        self._log_file = None
        self.version = rclone_version(rclone)

    # ---- helpers ----
    def log(self, text):
        if self._log_file:
            self._log_file.write(f"{fsutil.iso(time.time())}  {text}\n")
            self._log_file.flush()
        self._log_ui(text)

    def _path(self, *parts):
        return os.path.join(self.job.root, *parts)

    def _disk(self, item):
        return self._path("data", "Drive", *item["local"].split("/"))

    def _env(self):
        # Settings travel in the environment of the child process, never in a file or on the command line.
        env = {k: v for k, v in os.environ.items() if not k.upper().startswith("RCLONE_")}
        j = self.job
        env.update({
            "RCLONE_CONFIG": "",  # keep rclone's configuration in memory only
            "RCLONE_CONFIG_SRC_TYPE": "drive",
            "RCLONE_CONFIG_SRC_SCOPE": "drive.readonly",
            "RCLONE_CONFIG_SRC_CLIENT_ID": self.session.client_id,
            "RCLONE_CONFIG_SRC_CLIENT_SECRET": self.session.client_secret,
            "RCLONE_CONFIG_SRC_TOKEN": self.session.rclone_token(),
            "RCLONE_CONFIG_SRC_EXPORT_FORMATS": j.doc_format,
            "RCLONE_CONFIG_SRC_SKIP_SHORTCUTS": "false" if j.follow_shortcuts else "true",
            "RCLONE_CONFIG_SRC_SHARED_WITH_ME": "true" if j.drive_kind == "shared_with_me" and not j.folder_id else "false",
        })
        if j.drive_kind == "shared_drive":
            env["RCLONE_CONFIG_SRC_TEAM_DRIVE"] = j.drive_id
        if j.folder_id:
            env["RCLONE_CONFIG_SRC_ROOT_FOLDER_ID"] = j.folder_id
        env.update(self.extra_env)
        return env

    def _spawn(self, args):
        return subprocess.Popen([self.rclone, "--config", ""] + args, stdin=subprocess.DEVNULL,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=self._env(),
                                text=True, encoding="utf-8", errors="replace", creationflags=NO_WINDOW)

    def _run(self, args, on_log=None):
        """Run rclone, honoring Stop. Returns (exit code, stdout, last error lines)."""
        proc = self._spawn(args + ["--use-json-log"])
        errors = collections.deque(maxlen=20)

        def read_err():
            for line in proc.stderr:
                try:
                    rec = json.loads(line)
                except ValueError:
                    rec = {"level": "error", "msg": line.strip()}
                if rec.get("level") in ("error", "critical", "fatal"):
                    errors.append(rec.get("msg", ""))
                if on_log:
                    on_log(rec)

        def watch():
            while proc.poll() is None:
                if self.stop.wait(0.3):
                    proc.terminate()
                    return

        threads = [threading.Thread(target=f, daemon=True) for f in (read_err, watch)]
        for t in threads:
            t.start()
        out = proc.stdout.read()
        code = proc.wait()
        for t in threads:
            t.join()
        proc.stdout.close()
        proc.stderr.close()
        if self.stop.is_set():
            raise google_api.Cancelled
        return code, out, list(errors)

    def _list(self, *extra):
        code, out, errors = self._run(["lsjson", "SRC:", "-R", "--fast-list", "--metadata", "--hash",
                                       "--hash-type", "MD5", *extra])
        if code:
            raise TransferError("Google Drive couldn't be listed completely, so nothing was copied. "
                                + (errors[-1] if errors else f"rclone error {code}"))
        return json.loads(out or "[]")

    # ---- step 1: scan ----
    def scan(self):
        """Look at everything without copying. Returns a summary for the person to review."""
        j = self.job
        if "drive" in j.services:
            self.progress("Looking through Google Drive", 0, 0, "")
            listing = self._list()
            self.progress("Looking for Google files that can't be exported", 0, 0, "")
            everything = self._list("--drive-show-all-gdocs")
            self._plan(listing, everything)
        if "gmail" in j.services:
            self.progress("Counting Gmail messages", 0, 0, "")
            self.mail_ids = mail.list_ids(self.session, j.gmail_query, j.gmail_spam_trash, self.stop)
        if "calendar" in j.services:
            self.progress("Finding calendars", 0, 0, "")
            self.calendars = calendars.list_calendars(self.session, j.calendars_shared, self.stop)
        return self.summary()

    def _plan(self, listing, everything):
        """Give every Drive file its own place on disk, even where Drive allows clashing names."""
        def ident(e):
            return e.get("ID", "").split("\t")[0]

        # The second listing keeps Google's own type, where the first shows the export type.
        native = {ident(e): e.get("MimeType", "") for e in everything}
        self.folders, files = [], []
        for e in listing:
            meta = e.get("Metadata") or {}
            row = {"id": ident(e), "path": e["Path"], "type": native.get(ident(e)) or e.get("MimeType", ""),
                   "created": fsutil.parse_time(meta.get("btime")),
                   "modified": fsutil.parse_time(meta.get("mtime") or e.get("ModTime")),
                   "owner": meta.get("owner", ""), "description": meta.get("description", ""),
                   "size": e.get("Size", -1), "md5": (e.get("Hashes") or {}).get("md5", "")}
            (self.folders if e.get("IsDir") else files).append(row)
        # The same file can be listed twice when a shortcut to it is followed; keep both places.
        groups = collections.defaultdict(list)
        for f in files:
            groups[fsutil.collision_key(fsutil.local_path(f["path"]))].append(f)
        folder_keys = {fsutil.collision_key(fsutil.local_path(f["path"])) for f in self.folders}
        self.items = []
        for key, group in groups.items():
            group.sort(key=lambda f: (f["created"] or 0, f["id"], f["path"]))
            for n, f in enumerate(group):
                f["clash"] = len(group) > 1 or key in folder_keys
                name = f["path"]
                if n or key in folder_keys:
                    folder, _, leaf = name.rpartition("/")
                    stem, ext = os.path.splitext(leaf)
                    name = (folder + "/" if folder else "") + f"{stem} [{f['id']}]{ext}"
                f["local"] = fsutil.local_path(name)
                self.items.append(f)
        self.items.sort(key=lambda f: f["path"])
        have = {f["id"] for f in self.items}
        self.unexportable = [
            {"id": ident(e), "path": e["Path"], "type": e.get("MimeType", ""),
             "created": fsutil.parse_time((e.get("Metadata") or {}).get("btime")),
             "modified": fsutil.parse_time(e.get("ModTime")),
             "owner": (e.get("Metadata") or {}).get("owner", "")}
            for e in everything if not e.get("IsDir") and ident(e) not in have]

    def summary(self):
        sizes = [i["size"] for i in self.items if i["size"] >= 0]
        try:
            free = shutil.disk_usage(self.job.dest).free
        except OSError:
            free = None
        return {"files": len(self.items), "folders": len(self.folders), "bytes": sum(sizes),
                "google_docs": len(self.items) - len(sizes),
                "clashes": sum(1 for i in self.items if i["clash"]),
                "unexportable": [i["path"] for i in self.unexportable],
                "messages": len(self.mail_ids), "calendars": [c.get("summary", c["id"]) for c in self.calendars],
                "free": free, "resuming": os.path.exists(self._path("_work", "job.json"))}

    # ---- step 2: copy ----
    def _open(self):
        root = self.job.root
        settings = self.job.source_settings()
        if os.path.exists(os.path.join(root, "bagit.txt")):
            raise TransferError(f"\"{self.job.name}\" is already a finished transfer. Choose another name.")
        marker = self._path("_work", "job.json")
        if os.path.exists(marker):
            with open(marker, encoding="utf-8") as fh:
                saved = json.load(fh)
            if saved["settings"] != settings:
                raise TransferError(f"\"{self.job.name}\" was started with a different account or different "
                                    "choices. Use the same choices to continue it, or choose another name.")
            self.started = self.started or saved["started"]
        else:
            if os.path.isdir(root) and os.listdir(root):
                raise TransferError(f"There is already a folder named \"{self.job.name}\" there. Choose another name.")
            self.started = time.time()
            os.makedirs(self._path("_work"), exist_ok=True)
            fsutil.write_atomic(marker, json.dumps({"settings": settings, "started": self.started}).encode())
        os.makedirs(self._path("data"), exist_ok=True)
        os.makedirs(self._path("metadata"), exist_ok=True)
        self._log_file = open(self._path("metadata", "transfer_log.txt"), "a", encoding="utf-8")

    def run(self):
        """Copy and check everything. Safe to call again: finished files are not copied twice."""
        self.failures, self.date_notes = [], []
        self._open()
        try:
            j = self.job
            self.log(f"Started. App {__version__}, rclone {self.version}, {platform.platform()}. "
                     f"Operator: {j.operator}. Google account: {j.account}")
            self.log("Choices: " + json.dumps(j.source_settings(), ensure_ascii=False))
            if "drive" in j.services:
                self._copy_drive()
                self._check_drive()
            if "gmail" in j.services:
                self._copy_mail()
            if "calendar" in j.services:
                self.log(f"Saving {len(self.calendars)} calendars")
                os.makedirs(self._path("data", "Calendar"), exist_ok=True)
                self.calendar_rows, failed = calendars.collect(
                    self.session, self._path("data", "Calendar"), self.calendars, self.stop,
                    lambda n, total: self.progress("Saving calendars", n, total, ""), self.log)
                self.failures += [("Calendar", name, why) for name, why in failed]
            self.log(f"Copy pass finished with {len(self.failures)} problems")
            return self.failures
        except google_api.Cancelled:
            self.log("Stopped by the operator")
            raise
        except Exception as err:
            self.log(f"Stopped by an error: {err}")
            raise
        finally:
            if self._log_file:
                self._log_file.close()
                self._log_file = None

    def _copy_drive(self):
        dest = self._path("data", "Drive")
        os.makedirs(dest, exist_ok=True)
        total = sum(max(i["size"], 0) for i in self.items)
        self.log(f"Copying {len(self.items)} Drive files, {fsutil.human_size(total)} plus exported Google files")
        # Files whose names clash are fetched one by one afterwards, so none can overwrite another.
        exclude = self._path("_work", "exclude.txt")
        rules = sorted({"/" + re.sub(r"([\\*?\[\]{}])", r"\\\1", i["path"]) for i in self.items if i["clash"]})
        fsutil.write_atomic(exclude, "\n".join(rules + [""]).encode("utf-8"))

        def on_log(rec):
            stats = rec.get("stats")
            if stats:
                now = [t.get("name", "") for t in stats.get("transferring") or []]
                self.progress("Copying Google Drive", stats.get("transfers", 0),
                              max(stats.get("totalTransfers", 0), 1),
                              f"{fsutil.human_size(stats.get('bytes', 0))} copied" + (f"  {now[0]}" if now else ""))
            elif rec.get("level") in ("error", "warning", "notice"):
                self.log("rclone: " + " ".join(x for x in (rec.get("object", ""), rec.get("msg", "")) if x))

        args = ["copy", "SRC:", dest, "--fast-list", "--create-empty-src-dirs", "--exclude-from", exclude,
                "--local-encoding", fsutil.RCLONE_ENCODING, "--transfers", "4", "--checkers", "8",
                "--retries", "3", "--stats", "1s", "--stats-log-level", "NOTICE"]
        if fsutil.WINDOWS:
            args.append("--metadata")  # rclone sets creation dates on Windows only; stamp() covers macOS
        code, _, errors = self._run(args, on_log)
        if code:
            self.log(f"rclone finished with code {code}. Each file is checked next. " + " | ".join(errors[-3:]))

    def _is_here(self, item):
        path = self._disk(item)
        if not os.path.isfile(fsutil.long_path(path)):
            return False
        return item["size"] < 0 or os.path.getsize(fsutil.long_path(path)) == item["size"]

    def _fetch_by_id(self, items):
        """Second route for clashing names and anything the main copy missed."""
        holding = self._path("_work", "by_id")
        os.makedirs(holding, exist_ok=True)
        for start in range(0, len(items), 20):
            batch = items[start:start + 20]
            self.progress("Fetching files with clashing or missed names", start, len(items), "")
            args = ["backend", "copyid", "SRC:"]
            for n, item in enumerate(batch):
                args += [item["id"], os.path.join(holding, f"{start + n}.bin")]
            code, _, errors = self._run(args)
            if code and len(batch) > 1:  # one bad file must not cost its neighbors
                for n, item in enumerate(batch):
                    if not os.path.exists(os.path.join(holding, f"{start + n}.bin")):
                        code, _, errors = self._run(["backend", "copyid", "SRC:", item["id"],
                                                     os.path.join(holding, f"{start + n}.bin")])
                        if code:
                            item["why"] = errors[-1] if errors else f"rclone error {code}"
            elif code:
                batch[0]["why"] = errors[-1] if errors else f"rclone error {code}"
            for n, item in enumerate(batch):
                got = os.path.join(holding, f"{start + n}.bin")
                if os.path.exists(got):
                    target = fsutil.long_path(self._disk(item))
                    os.makedirs(os.path.dirname(target), exist_ok=True)
                    os.replace(got, target)

    def _check_drive(self):
        wanted = [i for i in self.items if not self._is_here(i)]
        if wanted:
            self.log(f"Fetching {len(wanted)} files by Google file ID")
            self._fetch_by_id(wanted)
        for n, item in enumerate(self.items):
            if self.stop.is_set():
                raise google_api.Cancelled
            if n % 10 == 0:
                self.progress("Checking every file", n, len(self.items), item["path"])
            path = self._disk(item)
            try:
                if not os.path.isfile(fsutil.long_path(path)):
                    raise TransferError(item.get("why") or "Google did not supply this file")
                md5, item["sha256"], item["bytes"] = fsutil.hash_file(path, self.stop)
                if item["md5"] and md5 != item["md5"]:
                    os.remove(fsutil.long_path(path))  # so the next attempt fetches it again
                    raise TransferError("The copy didn't match Google's checksum, so it was discarded")
                item["fixity"] = "matches Google MD5" if item["md5"] else "Google gives no checksum for this type"
                item["created_status"], item["modified_status"] = fsutil.stamp(path, item["created"], item["modified"])
                item["status"] = "transferred"
                if "not kept" in (item["created_status"], item["modified_status"]):
                    self.date_notes.append(item["path"])
            except InterruptedError:
                raise google_api.Cancelled from None
            except (TransferError, OSError) as err:
                item["status"], item["why"] = "failed", str(err)
                self.failures.append(("Drive", item["path"], str(err)))
                self.log(f"Drive file failed: {item['path']}: {err}")
        # Adding files changes a folder's own date, so folders are dated last, deepest first.
        for folder in sorted(self.folders, key=lambda f: -f["path"].count("/")):
            path = self._path("data", "Drive", *fsutil.local_path(folder["path"]).split("/"))
            if os.path.isdir(fsutil.long_path(path)):
                try:
                    folder["created_status"], folder["modified_status"] = fsutil.stamp(
                        path, folder["created"], folder["modified"])
                except OSError as err:
                    self.log(f"Folder dates not set: {folder['path']}: {err}")

    def _copy_mail(self):
        self.log(f"Saving {len(self.mail_ids)} Gmail messages")
        folder = self._path("data", "Gmail")
        os.makedirs(folder, exist_ok=True)
        self.mail_rows, failed = mail.collect(
            self.session, folder, self._path("_work", "gmail.jsonl"), self.mail_ids, self.stop,
            lambda n, total: self.progress("Saving Gmail messages", n, total, ""), self.log)
        self.failures += [("Gmail", "message " + mid, why) for mid, why in failed]
        for row in self.mail_rows:
            path = os.path.join(folder, *row["path"].split("/"))
            row["created_status"], row["modified_status"] = fsutil.stamp(path, row["received"], row["received"])
            if "not kept" in (row["created_status"], row["modified_status"]):
                self.date_notes.append("Gmail/" + row["path"])
        if self.job.gmail_mbox and self.mail_rows:
            self.progress("Writing the MBOX copy", 0, 0, "")
            mail.write_mbox(folder, self.mail_rows, os.path.join(folder, "all_messages.mbox"))

    # ---- step 3: package ----
    def _csv(self, name, columns, rows):
        with open(self._path("metadata", name), "w", encoding="utf-8-sig", newline="") as fh:
            out = csv.writer(fh)
            out.writerow([c[0] for c in columns])
            for row in rows:
                out.writerow([_cell(c[1](row)) for c in columns])

    def _write_records(self):
        def col(key):
            return lambda r: r.get(key, "")

        def when(key):
            return lambda r: fsutil.iso(r.get(key))

        if "drive" in self.job.services:
            rows = ([dict(i, kind="file") for i in self.items]
                    + [dict(f, kind="folder", local=fsutil.local_path(f["path"]), status="folder") for f in self.folders]
                    + [dict(u, kind="file", status="not exportable",
                            why="Google offers no download for this file type") for u in self.unexportable])
            self._csv("drive_files.csv", [
                ("Drive path", col("path")), ("Kind", col("kind")), ("Status", col("status")),
                ("Saved as", lambda r: "data/Drive/" + r["local"] if r.get("local") and r["status"] in ("transferred", "folder") else ""),
                ("Created (UTC)", when("created")), ("Modified (UTC)", when("modified")),
                ("Creation date on disk", col("created_status")), ("Modified date on disk", col("modified_status")),
                ("Owner", col("owner")), ("Google type", col("type")), ("Google file ID", col("id")),
                ("Bytes saved", col("bytes")), ("Google MD5", col("md5")), ("SHA-256", col("sha256")),
                ("Checksum result", col("fixity")), ("Description", col("description")),
                ("Problem", lambda r: r.get("why", "") if r["status"] in ("failed", "not exportable") else ""),
            ], sorted(rows, key=lambda r: r["path"]))
            fsutil.write_atomic(self._path("metadata", "drive_files.json"),
                                json.dumps(rows, ensure_ascii=False, indent=1).encode("utf-8"))
        if "gmail" in self.job.services:
            self._csv("gmail_messages.csv", [
                ("Saved as", lambda r: "data/Gmail/" + r["path"]), ("Received by Gmail (UTC)", when("received")),
                ("Date header", col("date_header")), ("From", col("from")), ("To", col("to")), ("Cc", col("cc")),
                ("Subject", col("subject")), ("Labels", lambda r: "; ".join(r["labels"])),
                ("Message-ID", col("message_id")), ("Gmail ID", col("id")), ("Gmail thread ID", col("thread")),
                ("Creation date on disk", col("created_status")), ("Modified date on disk", col("modified_status")),
            ], self.mail_rows)
        if "calendar" in self.job.services:
            self._csv("calendars.csv", [
                ("Calendar", col("name")), ("Saved as", lambda r: "data/Calendar/" + r["path"]),
                ("Access copy", lambda r: "data/Calendar/" + r["ics"]), ("Events", col("events")),
                ("Last changed (UTC)", when("last_changed")), ("Time zone", col("time_zone")),
                ("Account's role", col("role")), ("Calendar ID", col("id"))], self.calendar_rows)
        if self.failures:
            self._csv("exceptions.csv", [("Service", lambda r: r[0]), ("Item", lambda r: r[1]),
                                         ("Problem", lambda r: r[2])], self.failures)

    def finish(self):
        """Write the inventories and checksums, turning the folder into a valid BagIt 1.0 bag."""
        root, j = self.job.root, self.job
        self.progress("Writing checksums and records", 0, 0, "")
        self._write_records()
        # Drive files were hashed moments ago; everything else is hashed here.
        known = {os.path.normcase(self._disk(i)): i for i in self.items if i.get("status") == "transferred"}
        paths = []
        for folder, _, names in os.walk(fsutil.long_path(self._path("data"))):
            paths += [os.path.join(folder, n) for n in names]
        base = fsutil.long_path(root)
        manifest, total = [], 0
        for n, full in enumerate(sorted(paths)):
            if self.stop.is_set():
                raise google_api.Cancelled
            if n % 25 == 0:
                self.progress("Writing checksums and records", n, len(paths), "")
            rel = os.path.relpath(full, base)
            item = known.get(os.path.normcase(os.path.join(root, rel)))
            if item:
                digest, size = item["sha256"], item["bytes"]
            else:
                _, digest, size = fsutil.hash_file(full, self.stop)
                if rel.split(os.sep)[1] == "Drive":
                    self._append_log(f"File on disk that isn't in the Drive listing: {rel}")
            total += size
            manifest.append(f"{digest}  {_manifest_path(rel)}\n")
        now = dt.datetime.now().astimezone()
        unkept = len(self.date_notes)
        self.report = self._report(now, len(paths), total)
        fsutil.write_atomic(self._path("metadata", "report.txt"), self.report.encode("utf-8"))
        self._append_log(f"Packaged {len(paths)} files, {total} bytes. Problems: {len(self.failures)}. "
                         f"Dates not kept: {unkept}")
        info = [("Source-Organization", j.office), ("Contact-Name", j.operator),
                ("External-Identifier", j.name),
                ("External-Description", j.notes or f"Google Workspace transfer from {j.office}"),
                ("Google-Account", j.account), ("Transfer-Started", fsutil.iso(self.started)),
                ("Bagging-Date", now.strftime("%Y-%m-%d")), ("Bag-Size", fsutil.human_size(total)),
                ("Payload-Oxum", f"{total}.{len(paths)}"),
                ("Bag-Software-Agent", f"Google Archive Transfer {__version__}, rclone {self.version}")]
        text = "".join(k + ": " + re.sub(r"\s+", " ", str(v)).strip() + "\n" for k, v in info)
        fsutil.write_atomic(self._path("bag-info.txt"), text.encode("utf-8"))
        fsutil.write_atomic(self._path("manifest-sha256.txt"), "".join(manifest).encode("utf-8"))
        shutil.rmtree(self._path("_work"), ignore_errors=True)
        # bagit.txt goes last but one: its presence marks the transfer as finished.
        bagit = b"BagIt-Version: 1.0\nTag-File-Character-Encoding: UTF-8\n"
        tags = []
        for rel in ["bag-info.txt", "manifest-sha256.txt"] + sorted(
                "metadata/" + n for n in os.listdir(self._path("metadata"))):
            tags.append(f"{fsutil.hash_file(self._path(*rel.split('/')))[1]}  {_manifest_path(rel)}\n")
        tags.append(f"{google_api.hashlib.sha256(bagit).hexdigest()}  bagit.txt\n")
        fsutil.write_atomic(self._path("tagmanifest-sha256.txt"), "".join(tags).encode("utf-8"))
        fsutil.write_atomic(self._path("bagit.txt"), bagit)
        return self.report

    def _append_log(self, text):
        with open(self._path("metadata", "transfer_log.txt"), "a", encoding="utf-8") as fh:
            fh.write(f"{fsutil.iso(time.time())}  {text}\n")
        self._log_ui(text)

    def _report(self, now, count, total):
        j = self.job
        lines = [f"Transfer report: {j.name}", "", f"Office:          {j.office}", f"Google account:  {j.account}",
                 f"Operator:        {j.operator}", f"Started:         {fsutil.iso(self.started)}",
                 f"Finished:        {now.isoformat(timespec='seconds')}",
                 f"Saved:           {count:,} files, {fsutil.human_size(total)}", ""]
        if "drive" in j.services:
            ok = [i for i in self.items if i.get("status") == "transferred"]
            matched = sum(1 for i in ok if i["md5"])
            lines += [f"Google Drive ({j.drive_label}{', one folder' if j.folder_id else ''})",
                      f"  {len(ok):,} of {len(self.items):,} files transferred",
                      f"  Match Google's own checksum: {matched:,}",
                      f"  No Google checksum to compare (exported Google files): {len(ok) - matched:,}",
                      f"  Not downloadable from Google (listed below): {len(self.unexportable):,}",
                      f"  Shortcuts: {'followed' if j.follow_shortcuts else 'not followed, and not listed'}", ""]
        if "gmail" in j.services:
            lines += ["Gmail", f"  {len(self.mail_rows):,} of {len(self.mail_ids):,} messages saved",
                      f"  Search used: {j.gmail_query or 'none (all mail)'}",
                      f"  Spam and trash: {'included' if j.gmail_spam_trash else 'not included'}", ""]
        if "calendar" in j.services:
            lines += ["Google Calendar", f"  {len(self.calendar_rows)} of {len(self.calendars)} calendars saved, "
                      f"{sum(r['events'] for r in self.calendar_rows):,} events", ""]
        lines.append("Dates")
        if fsutil.CAN_SET_CREATED:
            lines.append(f"  Dates that this storage did not keep: {len(self.date_notes):,}")
        else:
            lines.append("  Modified dates are on the files. This computer can't set creation dates, so they are")
            lines.append("  in the metadata folder only. Run on Windows to set both.")
            if self.date_notes:
                lines.append(f"  Modified dates that this storage did not keep: {len(self.date_notes):,}")
        lines += ["  " + p for p in self.date_notes[:200]]
        if self.unexportable:
            lines += ["", "Not downloadable from Google (ask the office for another copy)"]
            lines += [f"  {u['path']}  ({u['type'].rpartition('.')[2]})" for u in self.unexportable]
        if self.failures:
            lines += ["", "Not transferred"] + [f"  {s}: {i}: {why}" for s, i, why in self.failures]
        return "\n".join(lines) + "\n"


def _manifest_path(rel):
    return rel.replace(os.sep, "/").replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")
