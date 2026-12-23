# Google Archive Transfer

A desktop app for archivists. It copies Google Drive, Gmail and Google Calendar from an office's account to a network folder, checks every file, and packages the result as a BagIt bag. It only ever asks Google for read access.

**Status: version 0.1, a pilot.** It has been tested with the real rclone program against a simulated Google account on Linux. It has not yet been used with a live Google account, on Windows or on macOS. Do the pilot below before using it for real records.

## What does the copying

| Service | How | Saved as |
|---|---|---|
| Drive | rclone | Original files. Google Docs, Sheets and Slides are exported to Office, OpenDocument or PDF |
| Gmail | Gmail API (rclone has no Gmail support) | One `.eml` per message, byte for byte as Google supplies it. MBOX copy optional |
| Calendar | Calendar API (rclone has no Calendar support) | Google's full record as `.json`, plus an `.ics` access copy |

## Dates

| Computer | Modified date | Creation date |
|---|---|---|
| Windows | On the file | On the file |
| macOS | On the file | On the file (set by this app; rclone doesn't) |
| Linux | On the file | In the inventory only |

The app reads both dates back from the network folder after setting them and reports any that didn't hold. All original dates are also in the inventory, so they survive even if someone later copies the files with a tool that resets them.

- Drive's creation date is when the file was created in or uploaded to Drive. It can be later than the date the document was first written.
- Email files carry the date Gmail received the message. The sender's own date is inside the message, unchanged.
- Calendar files carry the date of the latest change to any event. Each event's own created and changed dates are inside.

## IT setup (once)

1. In [Google Cloud](https://console.cloud.google.com), create a project inside the university's Google Workspace organization.
2. Turn on the **Google Drive API**, **Gmail API** and **Google Calendar API**.
3. Set up the OAuth consent screen with user type **Internal**. This limits sign-in to university accounts. Add the scopes `drive.readonly`, `gmail.readonly` and `calendar.readonly`.
4. Create an OAuth client of type **Desktop app** and download its JSON file. Keep it in a folder only archives staff can read.
5. If the university restricts third-party apps, mark this client as trusted in the Workspace Admin console, under API controls.
6. On the archives computer, install [Python](https://www.python.org/downloads/) 3.10 or newer (3.12 or newer on Windows) and [rclone](https://rclone.org/downloads/) 1.66 or newer. Compare the rclone download with its published SHA-256.
7. On Windows, open a command prompt in this folder and run `py -m pip install -r requirements.txt`. This adds time zone data for calendars. Nothing else is needed.
8. Open the app, select **IT setup**, and choose the JSON file and the rclone program.

## Open the app

Double-click `Start Archive Transfer.pyw`, or run `python -m archive_transfer` in this folder.

## What a finished transfer contains

```
Office of the Dean 2026-12-23/
  bagit.txt, bag-info.txt, manifest-sha256.txt, tagmanifest-sha256.txt
  data/Drive/  data/Gmail/  data/Calendar/
  metadata/
    report.txt            what arrived, what didn't, and why
    drive_files.csv       every file: original path, both dates, owner, Google ID, checksums
    gmail_messages.csv    sender, recipients, subject, dates, labels
    calendars.csv
    transfer_log.txt      who ran it, when, and with which choices
    exceptions.csv        only if something failed
```

Any BagIt tool can recheck it later, for example `bagit.py --validate "Office of the Dean 2026-12-23"`.

## How awkward cases are handled

- **Two files with the same name in one folder** (Drive allows this; plain rclone keeps only one): all are kept. Extra copies get Google's file ID in the name. Names that differ only by capital letters are treated the same way.
- **Characters Windows can't use**, such as `:` and `?`: replaced with look-alikes (`：` `？`). `%` is replaced too, because some BagIt tools mishandle it. The inventory has the original name.
- **Forms, Sites and other files Google won't export:** listed in the review step and the report.
- **Google Docs, Sheets and Slides:** Google gives no checksum for exports, so the app can only record a SHA-256 of what arrived. Comments and version history may not carry over, and very large files can fail to export.
- **Shortcuts:** not followed or listed unless you turn that on.
- **Interruptions:** open the app again and use the same account, choices and transfer name. A transfer is closed only once the checks are done.
- **Spreadsheet safety:** in the CSV files, text starting with `=`, `+`, `-` or `@` has an apostrophe in front so Excel won't run it. `drive_files.json` has the exact text.

## Security

- Sign-in happens in the person's own browser. The app never sees the password.
- Access tokens stay in memory. They are passed to rclone through its private environment, not on the command line or in a file.
- **Sign out**, or closing the app, asks Google to withdraw the app's access.
- Copies travel over HTTPS. After that, they are protected by the network folder's own permissions and encryption, which the app doesn't change.

## Pilot before real use

1. Use a test account with a few hundred files, including a Google Doc, a Form, a shared drive and two files with the same name.
2. Run it on the actual Windows computer, saving to the actual network share.
3. Read `report.txt`. If creation dates weren't kept, the share is the likely cause.
4. Compare ten files with Drive by hand, including both dates.
5. Stop a transfer halfway and continue it.

## Tests

`python -m pip install pytest bagit icalendar`, then `python -m pytest tests`. This needs rclone and openssl on the computer.

## License

GNU General Public License v3.0. See `LICENSE`. rclone is a separate program and is not included here.

Never commit the Google client JSON file. `.gitignore` blocks the usual file names.
