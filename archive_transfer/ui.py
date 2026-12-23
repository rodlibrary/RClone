"""The window. All slow work runs on one background thread; results come back through a queue."""
import json
import os
import queue
import re
import subprocess
import sys
import threading
import time
import tkinter as tk
from tkinter import filedialog, font, messagebox, scrolledtext, ttk

from . import __version__, engine, fsutil, google_api

STEPS = ["Sign in", "Choose files", "Destination", "Review", "Transfer", "Result"]
INK, MUTED, PAPER, RAIL = "#1f2a33", "#5a6872", "#ffffff", "#e9eef0"
ACCENT, ACCENT_DARK, WARN, LINE = "#0b5c6b", "#084653", "#8a4b00", "#c9d3d7"


def settings_file():
    if fsutil.WINDOWS:
        base = os.environ.get("APPDATA") or os.path.expanduser("~")
    elif fsutil.MAC:
        base = os.path.expanduser("~/Library/Application Support")
    else:
        base = os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config")
    return os.path.join(base, "GoogleArchiveTransfer", "settings.json")


class App(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title("Google Archive Transfer")
        self.geometry("980x700")
        self.minsize(860, 620)
        self.configure(bg=PAPER)
        self.settings = {"client_file": "", "rclone": "", "dest": "", "operator": ""}
        try:
            with open(settings_file(), encoding="utf-8") as fh:
                self.settings.update({k: v for k, v in json.load(fh).items() if k in self.settings and isinstance(v, str)})
        except (OSError, ValueError, AttributeError):
            pass
        self.events, self.busy, self.stop = queue.Queue(), False, threading.Event()
        self.session = self.transfer = self.summary = None
        self.drives, self.extra_env, self.last_error = [], {}, ""
        self._style()
        self._variables()
        self._frame()
        self.show(0)
        self.protocol("WM_DELETE_WINDOW", self.close)
        self.after(80, self._pump)

    # ---- look ----
    def _style(self):
        base = font.nametofont("TkDefaultFont")
        base.configure(size=11)
        for name in ("TkTextFont", "TkMenuFont"):
            font.nametofont(name).configure(size=11)
        family = base.actual("family")
        self.f_title, self.f_bold = (family, 20, "bold"), (family, 11, "bold")
        s = ttk.Style(self)
        s.theme_use("clam")
        s.configure(".", background=PAPER, foreground=INK, bordercolor=LINE, lightcolor=PAPER, darkcolor=PAPER,
                    focuscolor=ACCENT)
        s.configure("Title.TLabel", font=self.f_title)
        s.configure("Bold.TLabel", font=self.f_bold)
        s.configure("Muted.TLabel", foreground=MUTED)
        s.configure("Warn.TLabel", foreground=WARN)
        s.configure("TButton", padding=(14, 7), background="#f1f5f6")
        s.map("TButton", background=[("active", "#dfe8ea")], foreground=[("disabled", "#7c8a92")])
        s.configure("Go.TButton", background=ACCENT, foreground="#ffffff", bordercolor=ACCENT)
        s.map("Go.TButton", background=[("disabled", "#d5dde0"), ("active", ACCENT_DARK)],
              foreground=[("disabled", "#5a6872")])
        s.configure("TEntry", padding=6, fieldbackground=PAPER)
        s.configure("TCombobox", padding=6, fieldbackground=PAPER)
        s.map("TCombobox", fieldbackground=[("readonly", PAPER)], selectbackground=[("readonly", PAPER)],
              selectforeground=[("readonly", INK)])
        for kind in ("TCheckbutton", "TRadiobutton"):
            s.configure(kind, padding=(0, 3), indicatorcolor=PAPER, indicatorsize=15, indicatormargin=(1, 1, 8, 1))
            s.map(kind, background=[("active", PAPER)], indicatorcolor=[("selected", ACCENT)])
        s.configure("Horizontal.TProgressbar", background=ACCENT, troughcolor=RAIL, thickness=14)

    def _variables(self):
        S, B = tk.StringVar, tk.BooleanVar
        self.v = {"office": S(), "operator": S(value=self.settings["operator"]), "drive": B(value=True),
                  "gmail": B(value=False), "calendar": B(value=False), "where": S(value="My Drive"), "folder": S(),
                  "format": S(value=next(iter(engine.FORMATS))), "shortcuts": B(value=False), "query": S(),
                  "spam": B(value=False), "mbox": B(value=False), "others": B(value=False),
                  "dest": S(value=self.settings["dest"]), "name": S()}
        self.notes = ""

    def _frame(self):
        self.rail = tk.Frame(self, bg=RAIL, width=200)
        self.rail.pack(side="left", fill="y")
        self.rail.pack_propagate(False)
        tk.Label(self.rail, text="Google\nArchive Transfer", bg=RAIL, fg=INK, font=self.f_bold, justify="left").pack(
            anchor="w", padx=20, pady=(24, 22))
        self.step_labels = []
        for n, name in enumerate(STEPS):
            lab = tk.Label(self.rail, text=f"{n + 1}  {name}", bg=RAIL, fg=MUTED, anchor="w", padx=20, pady=8)
            lab.pack(fill="x")
            self.step_labels.append(lab)
        ttk.Style(self).configure("Rail.TButton", background=RAIL, bordercolor=LINE)
        self.setup_button = ttk.Button(self.rail, text="IT setup", style="Rail.TButton", command=self.it_setup)
        self.setup_button.pack(side="bottom", anchor="w", padx=20, pady=20)
        self.account_label = tk.Label(self.rail, bg=RAIL, fg=MUTED, justify="left", wraplength=165, anchor="w")
        self.account_label.pack(side="bottom", anchor="w", padx=20)
        self.bar = ttk.Frame(self)
        self.bar.pack(side="bottom", fill="x", padx=36, pady=(8, 22))
        self.body = ttk.Frame(self)
        self.body.pack(fill="both", expand=True, padx=36, pady=(26, 0))

    # ---- small builders ----
    def show(self, step):
        self.step = step
        for w in self.body.winfo_children() + self.bar.winfo_children():
            w.destroy()
        for n, lab in enumerate(self.step_labels):
            here = n == step
            lab.configure(fg=PAPER if here else INK if n < step else MUTED, bg=ACCENT if here else RAIL,
                          font=self.f_bold if here else "TkDefaultFont")
        self.setup_button.state(["!disabled"] if step == 0 else ["disabled"])
        self.account_label.configure(text=f"Signed in as\n{self.session.email}" if self.session else "")
        self.status = ttk.Label(self.bar, style="Muted.TLabel", wraplength=360, justify="left")
        self.status.pack(side="left", fill="x", expand=True)
        [self.page_sign_in, self.page_choose, self.page_destination, self.page_review, self.page_transfer,
         self.page_result][step]()

    def title_text(self, title, text=""):
        ttk.Label(self.body, text=title, style="Title.TLabel").pack(anchor="w")
        if text:
            self.para(text, style="Muted.TLabel", pady=(4, 12))

    def para(self, text, parent=None, style="TLabel", pady=(0, 6), padx=0):
        lab = ttk.Label(parent or self.body, text=text, style=style, justify="left", wraplength=660)
        lab.pack(anchor="w", pady=pady, padx=padx)
        return lab

    def field(self, label, key, hint="", browse=None, parent=None):
        parent = parent or self.body
        ttk.Label(parent, text=label, style="Bold.TLabel").pack(anchor="w", pady=(10, 3))
        row = ttk.Frame(parent)
        row.pack(fill="x")
        entry = ttk.Entry(row, textvariable=self.v[key], font="TkTextFont")
        entry.pack(side="left", fill="x", expand=True)
        if browse:
            ttk.Button(row, text="Browse…", command=browse).pack(side="left", padx=(8, 0))
        if hint:
            self.para(hint, parent, "Muted.TLabel", (3, 0))
        return entry

    def check(self, text, key, parent=None, command=None):
        box = ttk.Checkbutton(parent or self.body, text=text, variable=self.v[key], command=command)
        box.pack(anchor="w")
        return box

    def heading(self, text):
        ttk.Label(self.body, text=text, style="Bold.TLabel").pack(anchor="w", pady=(16, 4))

    def button(self, text, command, go=False):
        b = ttk.Button(self.bar, text=text, command=command, style="Go.TButton" if go else "TButton")
        b.pack(side="right", padx=(8, 0))
        return b

    def say(self, text, warn=False):
        self.status.configure(text=text, style="Warn.TLabel" if warn else "Muted.TLabel")

    # ---- background work ----
    def work(self, job, done, failed=None):
        self.busy = True
        self.stop.clear()

        def run():
            try:
                self.events.put((done, (job(),)))
            except google_api.Cancelled:
                self.events.put((failed or self._failed, (None,)))
            except (google_api.GoogleError, engine.TransferError, OSError) as err:
                self.events.put((failed or self._failed, (str(err),)))
            except Exception as err:  # a bug must reach the person, not vanish with the thread
                self.events.put((failed or self._failed, (f"Unexpected problem: {type(err).__name__}: {err}",)))
        threading.Thread(target=run, daemon=True).start()

    def _failed(self, message):
        self.show(self.step)
        self.say(message or "Stopped.", warn=True)

    def _pump(self):
        latest = None
        while True:
            try:
                call, args = self.events.get_nowait()
            except queue.Empty:
                break
            if call == self._progress:
                latest = args  # only the newest progress matters
                continue
            if call != self._log_line:
                self.busy = False
                latest = None
            call(*args)
        if latest:
            self._progress(*latest)
        self.after(80, self._pump)

    # ---- 1 sign in ----
    def page_sign_in(self):
        self.title_text("Sign in to the office's Google account",
                        "Your web browser will open Google's own sign-in page. This app never sees the password, and it "
                        "asks only for permission to read. It can't change or delete anything in the account.")
        self.field("University office", "office")
        self.field("Your name", "operator", "Recorded in the transfer log as the person who ran it.")
        self.heading("What to transfer")
        self.check("Google Drive", "drive")
        self.check("Gmail", "gmail")
        self.check("Google Calendar", "calendar")
        self.go = self.button("Sign in with Google", self.sign_in, go=True)
        if not self.settings["client_file"] or not engine.find_rclone(self.settings["rclone"]):
            self.say("IT needs to finish setup first. Select IT setup.", warn=True)

    def sign_in(self):
        services = {s for s in google_api.SCOPES if self.v[s].get()}
        if not self.v["office"].get().strip() or not self.v["operator"].get().strip():
            return self.say("Enter the office and your name.", warn=True)
        if not services:
            return self.say("Choose at least one thing to transfer.", warn=True)
        rclone = engine.find_rclone(self.settings["rclone"])
        if "drive" in services and not rclone:
            return self.say("rclone wasn't found. Select IT setup.", warn=True)
        if not self.settings["client_file"]:
            return self.say("The Google client file isn't set. Select IT setup.", warn=True)
        self.settings["operator"] = self.v["operator"].get().strip()
        self.save_settings()
        self.go.state(["disabled"])
        self.button("Cancel", self.stop.set)
        self.say("Finish signing in in your web browser.")

        def job():
            engine.rclone_version(rclone)
            cid, secret = google_api.load_client(self.settings["client_file"])
            session = google_api.sign_in(cid, secret, services, self.stop)
            missing = services - session.services()
            if missing:
                session.revoke()
                names = ", ".join({"drive": "Drive", "gmail": "Gmail", "calendar": "Calendar"}[m] for m in sorted(missing))
                raise google_api.GoogleError(f"Google didn't grant access to {names}. Sign in again and tick every box "
                                             "on Google's permission page.")
            return session, session.shared_drives() if "drive" in services else []
        self.work(job, self._signed_in)

    def _signed_in(self, result):
        self.session, self.drives = result
        self.show(1)

    # ---- 2 choose ----
    def page_choose(self):
        self.title_text("Choose what to include")
        if self.v["drive"].get():
            self.heading("Google Drive")
            row = ttk.Frame(self.body)
            row.pack(fill="x", pady=(0, 2))
            row.columnconfigure((0, 1), weight=1, uniform="a")
            places = ["My Drive", "Shared with me"] + [f"Shared drive: {n}" for n, _ in self.drives]
            for col, (label, key, options) in enumerate((("Copy from", "where", places),
                                                         ("Save Google Docs, Sheets and Slides as", "format", list(engine.FORMATS)))):
                ttk.Label(row, text=label).grid(row=0, column=col, sticky="w", padx=(0, 12))
                ttk.Combobox(row, textvariable=self.v[key], values=options, state="readonly", font="TkTextFont").grid(
                    row=1, column=col, sticky="ew", padx=(0, 12) if col == 0 else 0, pady=(3, 0))
            ttk.Label(self.body, text="Only this folder (optional): paste its link from Google Drive").pack(anchor="w", pady=(10, 3))
            ttk.Entry(self.body, textvariable=self.v["folder"], font="TkTextFont").pack(fill="x", pady=(0, 4))
            self.check("Also copy files that shortcuts point to", "shortcuts")
        if self.v["gmail"].get():
            self.heading("Gmail")
            ttk.Label(self.body, text="Only messages matching this Gmail search (optional), such as "
                      "after:2015/01/01 label:senate").pack(anchor="w", pady=(0, 3))
            ttk.Entry(self.body, textvariable=self.v["query"], font="TkTextFont").pack(fill="x", pady=(0, 4))
            self.check("Include Spam and Trash", "spam")
            self.check("Also write one MBOX file (doubles the space used)", "mbox")
        if self.v["calendar"].get():
            self.heading("Google Calendar")
            self.check("Include calendars other people share with this account", "others")
        self.button("Continue", self._chosen, go=True)
        self.button("Sign out", self.sign_out)

    def _chosen(self):
        try:
            engine.folder_id_from_link(self.v["folder"].get())
        except engine.TransferError as err:
            return self.say(str(err), warn=True)
        self.show(2)

    # ---- 3 destination ----
    def page_destination(self):
        self.title_text("Choose where to save it", "The transfer gets its own folder at this location.")

        def browse():
            path = filedialog.askdirectory(parent=self, initialdir=self.v["dest"].get() or None)
            if path:
                self.v["dest"].set(os.path.normpath(path))
        if not self.v["name"].get():
            office = re.sub(r'[<>:"/\\|?*\x00-\x1f]+', " ", self.v["office"].get()).strip(" .")
            self.v["name"].set(f"{office} {time.strftime('%Y-%m-%d')}")
        self.field("Folder on the archives network", "dest", browse=browse)
        self.field("Transfer name", "name", "To continue a transfer that was interrupted, use its original name.")
        ttk.Label(self.body, text="Notes (optional)", style="Bold.TLabel").pack(anchor="w", pady=(12, 3))
        self.notes_box = tk.Text(self.body, height=4, font="TkTextFont", relief="solid", bd=1, highlightthickness=1,
                                 highlightbackground=LINE, highlightcolor=ACCENT, wrap="word", padx=6, pady=6)
        self.notes_box.pack(fill="x")
        self.notes_box.insert("1.0", self.notes)
        self.para("Saved in the record of this transfer, for example an accession number or agreement.",
                  style="Muted.TLabel", pady=(3, 0))
        if not fsutil.CAN_SET_CREATED:
            self.para("This computer can keep modified dates but not creation dates. Creation dates will be recorded "
                      "in the inventory. Run this on Windows to keep both on the files.", style="Warn.TLabel", pady=(14, 0))
        self.go = self.button("Scan", self.scan, go=True)
        self.back = self.button("Back", lambda: (self._keep_notes(), self.show(1)))

    def _keep_notes(self):
        self.notes = self.notes_box.get("1.0", "end").strip()

    def scan(self):
        self._keep_notes()
        v = {k: x.get() for k, x in self.v.items()}
        try:
            name = engine.check_name(v["name"])
            if not os.path.isdir(v["dest"]):
                raise engine.TransferError("That folder can't be opened. Check the network connection.")
            kind, drive_id = "my", ""
            if v["where"] == "Shared with me":
                kind = "shared_with_me"
            elif v["where"].startswith("Shared drive: "):
                kind, drive_id = "shared_drive", dict(self.drives)[v["where"][14:]]
            job = engine.Job(
                office=v["office"].strip(), operator=v["operator"].strip(), name=name, dest=v["dest"],
                account=self.session.email, notes=self.notes,
                services=tuple(s for s in google_api.SCOPES if v[s]), drive_kind=kind, drive_id=drive_id,
                drive_label=v["where"], folder_id=engine.folder_id_from_link(v["folder"]),
                doc_format=engine.FORMATS[v["format"]], follow_shortcuts=v["shortcuts"],
                gmail_query=v["query"].strip(), gmail_spam_trash=v["spam"], gmail_mbox=v["mbox"],
                calendars_shared=v["others"])
        except engine.TransferError as err:
            return self.say(str(err), warn=True)
        self.settings["dest"] = v["dest"]
        self.save_settings()
        self.go.state(["disabled"])
        self.back.configure(text="Stop", command=self.stop.set)
        self.say("Scanning. Nothing is copied yet.")

        def scan():
            self.transfer = engine.Transfer(
                job, self.session, engine.find_rclone(self.settings["rclone"]),
                progress=lambda *a: self.events.put((self._progress, a)),
                log=lambda t: self.events.put((self._log_line, (t,))), extra_env=self.extra_env)
            self.transfer.stop = self.stop
            return self.transfer.scan()
        self.work(scan, self._scanned)

    def _scanned(self, summary):
        self.summary = summary
        self.show(3)

    # ---- 4 review ----
    def page_review(self):
        s, job = self.summary, self.transfer.job
        self.title_text("Review before copying")
        rows = []
        if "drive" in job.services:
            rows.append(("Google Drive", f"{count(s['files'], 'file')} in {count(s['folders'], 'folder')}, {fsutil.human_size(s['bytes'])}"))
            if s["google_docs"]:
                rows.append(("", f"Includes {count(s['google_docs'], 'Google file')}, with no known size until exported."))
        if "gmail" in job.services:
            rows.append(("Gmail", count(s["messages"], "message")))
        if "calendar" in job.services:
            rows.append(("Google Calendar", ", ".join(s["calendars"][:6]) + (" and more" if len(s["calendars"]) > 6 else "")
                         or "No calendars found"))
        rows.append(("Save to", job.root))
        if s["free"] is not None:
            rows.append(("Free space", fsutil.human_size(s["free"])))
        grid = ttk.Frame(self.body)
        grid.pack(fill="x", pady=(14, 8))
        for n, (a, b) in enumerate(rows):
            ttk.Label(grid, text=a, style="Bold.TLabel").grid(row=n, column=0, sticky="nw", padx=(0, 24), pady=4)
            ttk.Label(grid, text=b, wraplength=500, justify="left").grid(row=n, column=1, sticky="w", pady=4)
        if s["resuming"]:
            self.para("This continues an earlier transfer. Files that already arrived won't be copied again.")
        if s["free"] is not None and s["bytes"] > s["free"]:
            self.para("There isn't enough free space at this location.", style="Warn.TLabel")
        if s["clashes"]:
            self.para(f"{s['clashes']:,} files share a name with another file in the same folder. All are kept, with "
                      "Google's file ID added to the extra names.")
        if s["unexportable"]:
            self.para(f"Google offers no download for {count(len(s['unexportable']), 'item')}, such as Forms and Sites. "
                      "The report will list:", style="Warn.TLabel", pady=(6, 4))
            box = scrolledtext.ScrolledText(self.body, height=6, font="TkTextFont", relief="solid", bd=1, wrap="none", padx=6, pady=4)
            box.insert("1.0", "\n".join(s["unexportable"]))
            box.configure(state="disabled")
            box.pack(fill="both", expand=True)
        self.button("Start transfer", lambda: self.show(4), go=True)
        self.button("Back", lambda: self.show(2))

    # ---- 5 transfer ----
    def page_transfer(self):
        self.title_text("Transferring", "Keep this window open and the computer awake. If it stops, you can continue later.")
        self.stage = ttk.Label(self.body, text="Starting", style="Bold.TLabel")
        self.stage.pack(anchor="w", pady=(6, 6))
        self.meter = ttk.Progressbar(self.body, mode="determinate")
        self.meter.pack(fill="x")
        self.detail = ttk.Label(self.body, style="Muted.TLabel")
        self.detail.pack(anchor="w", pady=(6, 12))
        self.log_box = scrolledtext.ScrolledText(self.body, height=10, font="TkFixedFont", relief="solid", bd=1,
                                                 state="disabled", wrap="word", padx=6, pady=4)
        self.log_box.pack(fill="both", expand=True)
        self.stop_button = self.button("Stop", self._ask_stop)

        def run():
            failures = self.transfer.run()
            if not failures:
                self.transfer.finish()
            return failures
        self.work(run, self._ran, self._broke)

    def _ask_stop(self):
        if messagebox.askyesno("Stop the transfer?", "Files already copied are kept. You can continue later by using the "
                               "same transfer name.", parent=self):
            self.stop.set()
            self.stop_button.state(["disabled"])
            self.say("Stopping…")

    def _progress(self, stage, done, total, detail):
        if self.step == 2:
            return self.say(stage + ". Nothing is copied yet.")
        if self.step != 4:
            return
        self.stage.configure(text=stage)
        if total:
            self.meter.stop()
            self.meter.configure(mode="determinate", maximum=total, value=done)
        elif str(self.meter.cget("mode")) != "indeterminate":
            self.meter.configure(mode="indeterminate")
            self.meter.start(20)
        tally = f"{done:,} of {total:,}" if total else ""
        text = "  ".join(x for x in (tally, detail) if x)
        self.detail.configure(text=text if len(text) < 95 else text[:92] + "…")

    def _log_line(self, text):
        if self.step == 4:
            self.log_box.configure(state="normal")
            self.log_box.insert("end", text[:400] + "\n")
            self.log_box.see("end")
            self.log_box.configure(state="disabled")

    def _ran(self, failures):
        self.outcome = "problems" if failures else "done"
        self.show(5)

    def _broke(self, message):
        self.outcome, self.last_error = "stopped", message or ""
        self.show(5)

    # ---- 6 result ----
    def page_result(self):
        t = self.transfer
        if self.outcome == "done":
            dates = len(t.date_notes)
            self.title_text("Transfer finished", f"Saved in {t.job.root}")
            if t.failures:
                self.para(f"Not transferred: {count(len(t.failures), 'item')}. See below and exceptions.csv.",
                          style="Warn.TLabel")
            if dates:
                self.para(f"The network location didn't keep the dates of {count(dates, 'file')}. The true dates are in the "
                          "inventory. Ask IT whether the share supports creation dates.", style="Warn.TLabel")
            self._text(t.report)
            self.button("Sign out", self.sign_out, go=True)
            self.button("Open folder", lambda: open_folder(t.job.root))
        elif self.outcome == "problems":
            self.title_text(f"{count(len(t.failures), 'item')} didn't transfer",
                            "Everything else arrived. Try again first, because a second attempt often works. If you "
                            "finish now, whatever is missing is listed as an exception and the transfer is closed.")
            self._text("\n".join(f"{s}: {i}\n    {why}" for s, i, why in t.failures))
            self.button("Try again", lambda: self.show(4), go=True)
            self.finish_button = self.button("Finish anyway", self._finish)
        else:
            self.title_text("Transfer stopped", "Files already copied are kept. Continue now, or later by using the same "
                            "transfer name and choices.")
            if self.last_error:
                self.para(self.last_error, style="Warn.TLabel")
            self.button("Continue", lambda: self.show(4), go=True)
            self.button("Sign out", self.sign_out)

    def _text(self, text):
        box = scrolledtext.ScrolledText(self.body, font="TkFixedFont", relief="solid", bd=1, wrap="word", padx=8, pady=6)
        box.insert("1.0", text)
        box.configure(state="disabled")
        box.pack(fill="both", expand=True)

    def _finish(self):
        self.finish_button.state(["disabled"])
        self.say("Writing checksums and records…")
        self.work(self.transfer.finish, lambda _: self._ran([]), self._broke)

    # ---- leaving ----
    def sign_out(self):
        session, self.session = self.session, None
        self.transfer = self.summary = None
        for key in ("office", "folder", "query", "name"):
            self.v[key].set("")
        self.v["where"].set("My Drive")
        self.notes = ""
        self.show(0)
        if session:
            self.say("Signing out…")
            self.go.state(["disabled"])

            def done(ok):
                self.go.state(["!disabled"])
                self.say("Signed out. The app's access to that account has been removed." if ok else
                         "Signed out here, but Google didn't confirm removing access. The office can remove it at "
                         "myaccount.google.com/permissions.", warn=not ok)
            self.work(session.revoke, done)

    def close(self):
        if self.busy and self.step == 4 and not messagebox.askyesno(
                "Close and stop the transfer?", "You can continue later by using the same transfer name.", parent=self):
            return
        self.stop.set()
        if self.session:
            self.session.revoke()
        deadline = time.time() + 5  # give rclone a moment to end
        while self.busy and time.time() < deadline:
            try:
                call, _ = self.events.get(timeout=0.2)
                self.busy = call in (self._progress, self._log_line)
            except queue.Empty:
                pass
        self.destroy()

    # ---- IT setup ----
    def save_settings(self):
        path = settings_file()
        try:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "w", encoding="utf-8") as fh:
                json.dump(self.settings, fh, indent=1)
        except OSError as err:
            self.say(f"Settings couldn't be saved: {err}", warn=True)

    def it_setup(self):
        win = tk.Toplevel(self, bg=PAPER, padx=28, pady=22)
        win.title("IT setup")
        win.transient(self)
        self.v["_client"] = tk.StringVar(value=self.settings["client_file"])
        self.v["_rclone"] = tk.StringVar(value=self.settings["rclone"] or engine.find_rclone())
        note = ttk.Label(win, style="Warn.TLabel", wraplength=560)

        def pick(key, kinds):
            path = filedialog.askopenfilename(parent=win, filetypes=kinds)
            if path:
                self.v[key].set(os.path.normpath(path))
        ttk.Label(win, text="IT setup", style="Title.TLabel").pack(anchor="w")
        self.field("Google client file (JSON)", "_client", "From Google Cloud: an OAuth client of type Desktop app.",
                   lambda: pick("_client", [("JSON", "*.json"), ("All files", "*")]), win)
        self.field("rclone program", "_rclone", "Version 1.66 or newer, from rclone.org.", lambda: pick("_rclone", [("All files", "*")]), win)

        def save():
            try:
                google_api.load_client(self.v["_client"].get())
                engine.rclone_version(self.v["_rclone"].get())
            except (google_api.GoogleError, engine.TransferError) as err:
                return note.configure(text=str(err))
            self.settings.update(client_file=self.v["_client"].get(), rclone=self.v["_rclone"].get())
            self.save_settings()
            win.destroy()
            self.say("Setup saved.")
        row = ttk.Frame(win)
        row.pack(side="bottom", fill="x", pady=(18, 0))
        ttk.Button(row, text="Save", style="Go.TButton", command=save).pack(side="right")
        ttk.Button(row, text="Cancel", command=win.destroy).pack(side="right", padx=8)
        note.pack(anchor="w", pady=(14, 0))
        ttk.Label(win, text=f"Version {__version__}", style="Muted.TLabel").pack(anchor="w", pady=(8, 0))
        win.geometry("620x470")
        win.grab_set()


def count(n, one, many=None):
    return f"{n:,} {one if n == 1 else many or one + 's'}"


def open_folder(path):
    if fsutil.WINDOWS:
        os.startfile(path)
    else:
        subprocess.Popen(["open" if fsutil.MAC else "xdg-open", path])


def main():
    if sys.platform == "win32":
        import ctypes
        try:
            ctypes.windll.shcore.SetProcessDpiAwareness(1)
        except (AttributeError, OSError):
            pass
    App().mainloop()
