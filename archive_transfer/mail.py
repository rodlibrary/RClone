"""Gmail: every message is saved byte for byte as Google holds it, one .eml each."""
import base64
import concurrent.futures as cf
import email
import email.policy
import json
import os
import re
import threading
import time

from . import fsutil, google_api


def list_ids(session, query, spam_trash, stop):
    params = {"maxResults": 500, "includeSpamTrash": "true" if spam_trash else "false"}
    if query:
        params["q"] = query
    ids = []
    for _, rows in session.pages(google_api.GMAIL_URL + "/messages", params, "messages", stop):
        ids += [row["id"] for row in rows]
    return list(dict.fromkeys(ids))


def _header(msg, name):
    try:
        return re.sub(r"\s+", " ", str(msg.get(name, ""))).strip()
    except Exception:  # a malformed header must not stop the message being saved
        return ""


def save_message(session, folder, mid, labels, stop):
    data = session.get(f"{google_api.GMAIL_URL}/messages/{mid}", {"format": "raw"}, stop)
    raw = base64.urlsafe_b64decode(data["raw"] + "=" * (-len(data["raw"]) % 4))
    received = int(data["internalDate"]) / 1000
    when = time.gmtime(received)
    rel = time.strftime("%Y/%m/%Y%m%d-%H%M%S_", when) + mid + ".eml"
    path = os.path.join(folder, *rel.split("/"))
    fsutil.write_atomic(path, raw)
    msg = email.message_from_bytes(raw, policy=email.policy.default)
    return {"id": mid, "thread": data.get("threadId", ""), "path": rel, "received": received,
            "labels": [labels.get(x, x) for x in data.get("labelIds", [])],
            "from": _header(msg, "From"), "to": _header(msg, "To"), "cc": _header(msg, "Cc"),
            "date_header": _header(msg, "Date"), "subject": _header(msg, "Subject"),
            "message_id": _header(msg, "Message-ID")}


def collect(session, folder, journal, ids, stop, progress, log):
    """Save the messages in ids. Returns (rows, failures). Skips any saved by an earlier run."""
    done = {}
    if os.path.exists(journal):
        with open(journal, encoding="utf-8") as fh:
            for line in fh:
                try:
                    row = json.loads(line)
                except ValueError:
                    continue  # a line cut off when the last run stopped
                if os.path.exists(fsutil.long_path(os.path.join(folder, *row["path"].split("/")))):
                    done[row["id"]] = row
    todo = [i for i in ids if i not in done]
    labels = {x["id"]: x["name"] for x in
              session.get(google_api.GMAIL_URL + "/labels", stop=stop).get("labels", [])}
    failures, lock, count = [], threading.Lock(), len(ids) - len(todo)
    progress(count, len(ids))
    with open(journal, "a", encoding="utf-8") as out, cf.ThreadPoolExecutor(5) as pool:
        out.write("\n")
        jobs = {pool.submit(save_message, session, folder, i, labels, stop): i for i in todo}
        try:
            for job in cf.as_completed(jobs):
                if stop.is_set():
                    raise google_api.Cancelled
                try:
                    row = job.result()
                    with lock:
                        out.write(json.dumps(row, ensure_ascii=False) + "\n")
                    done[row["id"]] = row
                except (google_api.GoogleError, OSError, KeyError, ValueError) as err:
                    failures.append((jobs[job], str(err)))
                    log(f"Gmail message {jobs[job]} failed: {err}")
                count += 1
                progress(count, len(ids))
        except BaseException:
            pool.shutdown(wait=False, cancel_futures=True)
            raise
    return [done[i] for i in ids if i in done], failures


def write_mbox(folder, rows, path):
    """Optional second copy for tools that want MBOX (mboxrd quoting, which is reversible)."""
    tmp = fsutil.long_path(path) + ".part"
    with open(tmp, "wb") as out:
        for row in sorted(rows, key=lambda r: r["received"]):
            with open(fsutil.long_path(os.path.join(folder, *row["path"].split("/"))), "rb") as fh:
                raw = fh.read().replace(b"\r\n", b"\n")
            stamp = time.strftime("%a %b %d %H:%M:%S %Y", time.gmtime(row["received"]))
            out.write(b"From MAILER-DAEMON " + stamp.encode() + b"\n")
            out.write(re.sub(rb"(?m)^(>*From )", rb">\1", raw))
            out.write(b"\n" if raw.endswith(b"\n") else b"\n\n")
    os.replace(tmp, fsutil.long_path(path))
