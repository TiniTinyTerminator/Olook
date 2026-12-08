"""Command line surface.

Every subcommand prints JSON when stdout is a pipe (which is how the Quickshell
plugin always calls it) and a readable table when a human runs it in a
terminal. Failures print {"ok": false, "error": ...} and exit non-zero, so the
UI can show the reason instead of a blank panel.
"""

import argparse
import datetime
import imaplib
import json
import os
import pathlib
import shutil
import smtplib
import ssl
import subprocess
import sys
import time
import urllib.parse

from . import (addressbook, hostsetup, caldav, carddav, config, graph, htmldoc,
               icsfeed, htmlrich, htmltext, keyring,
               mailbox, markdown, message, oauth, providers, rules, send, store, tls)

JSON_OUT = False


class CliError(Exception):
    pass


# --------------------------------------------------------------------- output

def emit(payload, human=None):
    if JSON_OUT or not sys.stdout.isatty():
        json.dump(payload, sys.stdout, ensure_ascii=False)
        sys.stdout.write("\n")
    elif human is not None:
        print(_printable(human(payload) if callable(human) else human))
    else:
        json.dump(payload, sys.stdout, ensure_ascii=False, indent=2)
        sys.stdout.write("\n")
    sys.stdout.flush()


# Control characters shown as their visible symbols. Subjects, names and
# folder names come from other people, and an escape sequence printed as-is
# can rewrite the clipboard (OSC 52), retitle the terminal, or hide text.
_CONTROL = {c: 0x2400 + c for c in range(0x20) if c not in (0x09, 0x0A)}
_CONTROL[0x7F] = 0x2421
_CONTROL.update({c: 0xFFFD for c in range(0x80, 0xA0)})


def _printable(text):
    return str(text).translate(_CONTROL)


def emit_event(payload):
    """One JSON object per line, for streaming commands (auth, watch)."""
    json.dump(payload, sys.stdout, ensure_ascii=False)
    sys.stdout.write("\n")
    sys.stdout.flush()


def fail(text, code=1):
    json.dump({"ok": False, "error": str(text)}, sys.stdout, ensure_ascii=False)
    sys.stdout.write("\n")
    sys.stdout.flush()
    sys.exit(code)


def when(timestamp):
    if not timestamp:
        return ""
    moment = datetime.datetime.fromtimestamp(int(timestamp))
    today = datetime.date.today()
    if moment.date() == today:
        return moment.strftime("%H:%M")
    if moment.date().year == today.year:
        return moment.strftime("%d %b")
    return moment.strftime("%d %b %Y")


# ------------------------------------------------------------------- accounts

def cmd_accounts(args):
    conn = store.connect()
    counts = store.unread_counts(conn)
    out = []
    for account in config.accounts():
        folders = counts.get(account["id"], {})
        out.append({
            "id": account["id"],
            "email": account["email"],
            "name": account["name"],
            "provider": account["provider"],
            "auth": account["auth"],
            "enabled": account["enabled"],
            "signature": account["signature"],
            "imapHost": account["imap"]["host"],
            "smtpHost": account["smtp"]["host"],
            "unread": folders.get("INBOX", 0),
            "unreadTotal": sum(folders.values()),
            "authorized": bool(account.get("demo")
                               or keyring.get_secret(account["id"], "refresh_token")
                               or keyring.get_secret(account["id"], "password")),
            "demo": bool(account.get("demo")),
            # Whether the People tab may add to and edit this account's book,
            # which needs an application of your own behind it.
            "addressBook": bool(book_for(account).supports(account)
                                and book_for(account).configured(account)),
            # Separate from the address book: Google's calendar needs only
            # the mail client's own grant, while its contacts still want an
            # application of your own.
            "calendar": bool(calendar_for(account).supports(account)
                             and calendar_for(account).configured(account)),
            # Whether the side grant -- contacts, calendar, and on Microsoft
            # the ability to send -- has been signed in for. The client needs
            # this to offer the sign-in beside the accounts still missing it,
            # rather than only when nothing at all has been signed in.
            "extrasAuthorized": _extras_authorized(account),
            # Read from the cache only. This command runs constantly, and a
            # picture is not worth a round trip every time the bar repaints;
            # the contacts sync refreshes it.
            "avatar": store.get_state(conn, _avatar_key(account["id"]), "") or "",
        })
    emit({"ok": True, "accounts": out},
         lambda d: "\n".join(
             f"{a['id']:24} {a['email']:34} {a['provider']:10} "
             f"{'ok' if a['authorized'] else 'NEEDS AUTH':11} {a['unread']} unread"
             for a in d["accounts"]) or "No accounts. Run: olook setup")


def _avatar_key(account_id):
    return "avatar:" + str(account_id)


def refresh_avatar(conn, account):
    """Fetch the account's own picture, where the provider offers one."""
    if not graph.supports(account) or not graph.configured(account):
        return ""
    try:
        photo = graph.account_photo(account)
    except (graph.GraphError, oauth.OAuthError):
        return ""
    # An empty answer is a mailbox with no picture, which is worth recording
    # so the next sync does not ask again for nothing.
    store.set_state(conn, _avatar_key(account["id"]), photo)
    return photo


def _extras_authorized(account):
    """Whether this account's contacts-and-calendar grant holds a token."""
    for chooser in (book_for, calendar_for):
        try:
            backend = chooser(account)
            if not backend.supports(account) or not backend.configured(account):
                continue
            grant = backend.grant(account)
        except Exception:
            continue
        if keyring.get_secret(grant["id"], "refresh_token"):
            return True
    return False


def cmd_discover(args):
    found = providers.discover(args.email, offline=args.offline)
    emit({"ok": True, **found},
         lambda d: (f"{args.email}\n  provider : {d['provider']} ({d['source']})\n"
                    f"  auth     : {d['auth']}\n"
                    f"  imap     : {d['imap']['host']}:{d['imap']['port']}\n"
                    f"  smtp     : {d['smtp']['host']}:{d['smtp']['port']}"
                    + (f"\n  note     : {d['note']}" if d.get("note") else "")))


def cmd_add(args):
    email_address = args.email.strip()
    if "@" not in email_address:
        raise CliError(f"Not an email address: {email_address}")
    found = providers.discover(email_address, offline=args.offline)

    entry = {
        "id": args.id or config.default_id(email_address),
        "email": email_address,
        "name": args.name or "",
        "provider": found["provider"],
        "auth": args.auth or found["auth"],
        "username": args.username or email_address,
        "imap": dict(found["imap"]),
        "smtp": dict(found["smtp"]),
        "folders": dict(found.get("folders") or {}),
        "oauth": dict(found.get("oauth") or {}),
    }
    if found.get("legacyCiphers") is True:
        entry["legacyCiphers"] = True
    if args.imap_host:
        entry["imap"]["host"] = args.imap_host
    if args.imap_port:
        entry["imap"]["port"] = args.imap_port
        entry["imap"]["ssl"] = args.imap_port == 993
        entry["imap"]["starttls"] = args.imap_port != 993
    if args.smtp_host:
        entry["smtp"]["host"] = args.smtp_host
    if args.smtp_port:
        entry["smtp"]["port"] = args.smtp_port
        entry["smtp"]["ssl"] = args.smtp_port == 465
        entry["smtp"]["starttls"] = args.smtp_port != 465
    if args.tenant:
        entry["oauth"]["tenant"] = args.tenant
    if args.client_id:
        entry["oauth"]["client_id"] = args.client_id

    saved = config.upsert(entry)
    if args.password_stdin:
        password = sys.stdin.read().rstrip("\n")
        if password:
            keyring.set_secret(saved["id"], "password", password)
    emit({"ok": True, "account": saved, "note": found.get("note", "")},
         lambda d: f"Added {d['account']['email']} as '{d['account']['id']}'"
                   + (f"\n{d['note']}" if d.get("note") else ""))


def cmd_set(args):
    """Edit one account in place — what the settings panel writes through."""
    account = config.account(args.account)
    changed = []

    def put(key, value):
        account[key] = value
        changed.append(key)

    if args.name is not None:
        put("name", args.name)
    if args.username:
        put("username", args.username)
    if args.signature_stdin:
        put("signature", sys.stdin.read().rstrip("\n"))
    elif args.signature is not None:
        put("signature", args.signature)
    if args.enabled is not None:
        put("enabled", args.enabled)
    if args.imap_host:
        account["imap"]["host"] = args.imap_host
        changed.append("imap.host")
    if args.imap_port:
        account["imap"]["port"] = args.imap_port
        account["imap"]["ssl"] = args.imap_port == 993
        account["imap"]["starttls"] = args.imap_port != 993
        changed.append("imap.port")
    if args.smtp_host:
        account["smtp"]["host"] = args.smtp_host
        changed.append("smtp.host")
    if args.smtp_port:
        account["smtp"]["port"] = args.smtp_port
        account["smtp"]["ssl"] = args.smtp_port == 465
        account["smtp"]["starttls"] = args.smtp_port != 465
        changed.append("smtp.port")
    # Your own OAuth application, which is the only way to ask Google for
    # anything beyond mail. See docs/CONTACTS.md.
    if args.client_id is not None:
        account.setdefault("oauth", {})["client_id"] = args.client_id
        changed.append("oauth.client_id")
    if args.client_secret_stdin:
        account.setdefault("oauth", {})["client_secret"] = _secret_from_stdin("Client secret")
        changed.append("oauth.client_secret")
    if args.contacts_client_id is not None:
        account.setdefault("contactsOauth", {})["client_id"] = args.contacts_client_id
        changed.append("contactsOauth.client_id")
    if args.contacts_client_secret_stdin:
        account.setdefault("contactsOauth", {})["client_secret"] = \
            _secret_from_stdin("Contacts client secret")
        changed.append("contactsOauth.client_secret")
    if args.contacts_scopes is not None:
        account.setdefault("contactsOauth", {})["scopes"] = \
            providers.expand_scope(args.contacts_scopes)
        changed.append("contactsOauth.scopes")
    # A server that signs its own certificate: that one certificate, and no
    # other, is accepted for this account. See tls.py.
    if args.tls_cert:
        try:
            put("tlsPin", tls.fingerprint_of_file(args.tls_cert))
        except (OSError, ValueError) as exc:
            raise CliError(f"Cannot read a certificate from {args.tls_cert}: {exc}")
    elif args.forget_tls_cert:
        account.pop("tlsPin", None)
        changed.append("tlsPin")
    if args.legacy_ciphers is not None:
        put("legacyCiphers", args.legacy_ciphers)

    saved = config.upsert(account)
    emit({"ok": True, "account": saved, "changed": changed},
         lambda d: f"Updated {d['account']['id']}: " + (", ".join(d["changed"]) or "nothing"))


def cmd_remove(args):
    account = config.account(args.account)
    conn = store.connect()
    store.purge_account(conn, account["id"])
    keyring.clear_account(account["id"])
    removed = config.remove(account["id"])
    emit({"ok": removed, "id": account["id"]},
         lambda d: f"Removed {d['id']}" if d["ok"] else "Nothing removed")


def cmd_auth(args):
    account = config.account(args.account)

    if args.password_stdin or account["auth"] == "password":
        password = sys.stdin.read().rstrip("\n") if not sys.stdin.isatty() else ""
        if not password:
            import getpass
            password = getpass.getpass(f"Password for {account['email']}: ")
        keyring.set_secret(account["id"], "password", password)
        if args.stream:
            emit_event({"event": "authorized"})
            return
        emit({"ok": True, "stored": "password"}, lambda d: "Password stored.")
        return

    def report(event):
        if args.stream:
            emit_event(event)
            return
        if event.get("event") == "device_code":
            print(f"\n  Go to {event['verification_uri']}\n"
                  f"  and enter the code:  {event['user_code']}\n")
        elif event.get("event") == "open_url":
            print("  Opening your browser to finish sign-in…")
        elif event.get("event") == "authorized":
            print("  Authorized.")

    def opener(event):
        report(event)
        url = event.get("verification_uri") if event.get("event") == "device_code" \
            else event.get("url")
        if url and not args.no_browser:
            _open_url(url)
        if event.get("event") == "device_code" and event.get("user_code"):
            _copy_clipboard(event["user_code"])

    try:
        oauth.authorize(account, opener, flow=args.flow)
    except oauth.OAuthError as exc:
        if args.stream:
            emit_event({"event": "error", "error": str(exc)})
            sys.exit(1)
        raise CliError(str(exc)) from exc

    # Signing in should sign the account in, not sign its mail in. Outlook
    # asks once and has the calendar; there is no reason this should ask
    # again later, through a button most people would never find.
    if not args.no_extras:
        _authorize_extras(args, account, opener)

    if not args.stream:
        emit({"ok": True, "stored": "oauth2"}, lambda d: "Account authorized.")


def _authorize_extras(args, account, opener):
    """Follow a mail sign-in with the one for contacts and the calendar.

    Two round trips rather than one, because neither provider will issue a
    single token for both: Microsoft mints a token per resource and IMAP and
    Graph are two, and Google's mail scope lives on a grant of its own. The
    second consent is usually a click, the browser already knowing who you
    are.

    It never fails the sign-in. The mail is authorized by the time this runs,
    and an account whose tenant refuses the wider permissions should end up
    with working mail and a note, not a failed setup.
    """
    # Usually one grant covers both -- Graph on Microsoft, DAV on Google --
    # but an account using the People API for contacts keeps the calendar on
    # a grant of its own, and both need asking for.
    wanted = []
    for chooser in (book_for, calendar_for):
        try:
            backend = chooser(account)
            if not backend.supports(account) or not backend.configured(account):
                continue
            grant = backend.grant(account)
        except Exception:
            continue
        if keyring.get_secret(grant["id"], "refresh_token"):
            continue
        if not any(g["id"] == grant["id"] for g in wanted):
            wanted.append(grant)

    for grant in wanted:
        def report(event):
            kind = event.get("event")
            # The client is watching for "authorized" to mean the account is
            # in; this second one would tell it so twice.
            if kind == "authorized":
                event = {"event": "extras_authorized"}
            opener(event)

        try:
            payload = oauth.authorize(grant, report, flow=args.flow)
            oauth.store_tokens(grant["id"], payload)
        except oauth.OAuthError as exc:
            note = ("Mail is signed in. The calendar and contacts were not: "
                    + str(exc))
            if args.stream:
                emit_event({"event": "extras_failed", "error": note})
            else:
                print("  " + note)
            return



def _open_url(url):
    for command in (["omarchy-launch-browser", url], ["xdg-open", url]):
        if shutil.which(command[0]):
            try:
                subprocess.Popen(command, stdout=subprocess.DEVNULL,
                                 stderr=subprocess.DEVNULL, start_new_session=True)
                return True
            except OSError:
                continue
    return False


def _secret_from_stdin(label):
    """A secret from stdin: typed without echo on a terminal, piped otherwise."""
    if sys.stdin.isatty():
        import getpass
        return getpass.getpass(label + ": ")
    return sys.stdin.read().rstrip("\n")


def _copy_clipboard(text):
    if not shutil.which("wl-copy"):
        return False
    try:
        subprocess.run(["wl-copy"], input=text, text=True, timeout=5, check=False)
        return True
    except (OSError, subprocess.SubprocessError):
        return False


# ----------------------------------------------------------------- mail: read

def _ordered_folders(account, folders):
    """Tag each folder with where the user dragged it, if anywhere.

    A position rather than a sorted list, because the client sorts its own
    way when nothing has been dragged -- inbox first, then the other special
    ones -- and that default is worth keeping for every folder the user has
    not had an opinion about.
    """
    wanted = [str(n) for n in (account.get("folderOrder") or [])]
    places = {name: index for index, name in enumerate(wanted)}
    chosen = account.get("folderKinds") or {}
    for folder in folders:
        folder["order"] = places.get(folder["name"], -1)
        # Worked out on the way past rather than stored, so a cache written
        # before this existed is classified too. The guess goes by name, so
        # a choice made in Settings overrules it.
        folder["guessedKind"] = mailbox.folder_kind(folder["name"])
        folder["kind"] = chosen.get(folder["name"]) or folder["guessedKind"]
    return folders


def cmd_folder_kind(args):
    """Show a folder the name-guess left out, or hide one it let in."""
    account = config.account(args.account)
    kinds = config.set_folder_kind(account["id"], args.folder, args.kind)
    emit({"ok": True, "account": account["id"], "folderKinds": kinds},
         lambda d: "Saved.")


def cmd_order(args):
    """Change the order accounts, or one account's folders, are shown in."""
    if args.folders is not None:
        account = config.account(args.account)
        names = [n.strip() for n in args.folders.split(",") if n.strip()]
        stored = config.set_folder_order(account["id"], names)
        emit({"ok": True, "account": account["id"], "folderOrder": stored},
             lambda d: "Folder order saved.")
        return

    ids = [i.strip() for i in (args.accounts or "").split(",") if i.strip()]
    if not ids:
        raise CliError("Nothing to reorder. Pass --accounts or --folders.")
    ordered = config.reorder(ids)
    emit({"ok": True, "accounts": ordered},
         lambda d: "\n".join(d["accounts"]))


def cmd_folders(args):
    account = config.account(args.account)
    conn = store.connect()
    if args.refresh:
        with mailbox.Session(account) as session:
            folders = session.list_folders()
            counts = session.status_all(folder["name"] for folder in folders)
            known = {f["name"]: f for f in store.list_folders(conn, account["id"])}
            enriched = []
            for folder in folders:
                info = {"name": folder["name"], "delimiter": folder["delimiter"],
                        "special": folder["special"]}
                previous = known.get(folder["name"]) or {}
                info.update(counts.get(folder["name"]) or {
                    key: previous.get(key, 0)
                    for key in ("total", "unseen", "uidnext", "uidvalidity")})
                enriched.append(info)
            store.save_folders(conn, account["id"], enriched)
    emit({"ok": True, "account": account["id"],
          "folders": _ordered_folders(account, store.list_folders(conn, account["id"]))},
         lambda d: "\n".join(f"{f['name']:34} {f['unseen']:>5} unread  {f['total']:>6} total"
                             for f in d["folders"]) or "No folders cached yet.")


# How many of the newest messages in a folder get their bodies fetched ahead
# of being opened, and the largest one worth fetching unasked.
PREFETCH_COUNT = 15
WATCH_PREFETCH_COUNT = 5
PREFETCH_MAX_BYTES = 2 * 1024 * 1024


def _backfill_threads(session, conn, account, folder):
    """Once per folder, fetch the threading headers old cached replies lack.

    Mail cached before References and In-Reply-To were kept threads on its
    subject until it is fetched again; this fetches just those two headers
    for the replies among it, once, instead of waiting on a full resync.
    """
    key = f"threaded:{account['id']}:{folder}"
    if store.get_state(conn, key):
        return 0
    uids = store.unthreaded_replies(conn, account["id"], folder)
    found = {}
    for index in range(0, len(uids), 200):
        found.update(session.fetch_thread_headers(uids[index:index + 200]))
    store.set_thread_headers(conn, account["id"], folder, found)
    store.set_state(conn, key, 1)
    return len(found)


def _prefetch_bodies(session, conn, account, folder, count):
    """Fetch the top of a folder's bodies while the connection is open anyway.

    Opening a message that is not cached costs a connection of its own --
    most of a second, against a tenth for one already on disk. The messages
    at the top of the folder are the ones about to be opened, and the sync
    has just paid for a connection, so they come down now in one request.

    Large messages are left for when they are asked for: an attachment-heavy
    inbox should not turn a sync into a download. And a failure here is never
    the sync's failure -- the headers are in, which is what a sync is for.
    """
    try:
        rows = conn.execute(
            "SELECT uid, size FROM messages WHERE account = ? AND folder = ? "
            "ORDER BY uid DESC LIMIT ?", (account["id"], folder, int(count))).fetchall()
        wanted = [row["uid"] for row in rows
                  if int(row["size"] or 0) <= PREFETCH_MAX_BYTES]
        missing = store.uncached_bodies(conn, account["id"], folder, wanted)
        if not missing:
            return 0
        fetched = session.fetch_messages_peek(missing)
        for uid, raw in fetched.items():
            extracted = message.extract(raw)
            _save_inline_images(raw, extracted, account["id"], folder, uid)
            store.save_body(conn, account["id"], folder, uid, extracted["text"],
                            extracted["html"], extracted["parts"], extracted["headers"])
        return len(fetched)
    except Exception:
        return 0


def _label_folders(names):
    """Proton's labels, as Bridge lists them: everything under Labels/."""
    return [n for n in names if str(n).startswith("Labels/")]


def _refresh_labels(session, conn, folders, counts, known, done):
    """Bring label folders up to date when the server says they changed.

    A Proton label is a second copy of the message in Labels/<name>, and the
    list shows a message's labels by finding those copies -- so they have to
    be fetched, or a label put on or taken off in the webmail never shows.
    Only labels whose counts moved are fetched, and rules never run on them:
    a label is the same mail again, not new mail.
    """
    refreshed = 0
    for name in _label_folders(f["name"] for f in folders):
        if name == done:
            continue
        now = counts.get(name) or {}
        before = known.get(name) or {}
        fetched = store.folder_state(conn, session.account["id"], name) != (0, 0)
        if fetched and all(now.get(k) == before.get(k) for k in ("total", "uidnext", "uidvalidity")):
            continue
        try:
            mailbox.sync_folder(session, conn, name, limit=200, apply_rules=False)
            refreshed += 1
        except (mailbox.MailError, imaplib.IMAP4.error):
            continue
    return refreshed


def cmd_sync(args):
    targets = ([config.account(args.account)] if args.account
               else [a for a in config.accounts() if a["enabled"]])
    targets = [a for a in targets if not a.get("demo")]
    if not targets:
        raise CliError("No accounts configured. Run: olook setup")

    conn = store.connect()
    results = []
    for account in targets:
        try:
            with mailbox.Session(account) as session:
                folders = session.list_folders()
                folder = args.folder or "INBOX"
                if folder in ("archive", "sent", "trash", "drafts", "junk"):
                    folder = session.resolve_role(folder, folders) or "INBOX"

                summary = mailbox.sync_folder(session, conn, folder,
                                              limit=args.limit, full=args.full)
                summary["prefetched"] = _prefetch_bodies(
                    session, conn, account, folder, PREFETCH_COUNT)
                summary["rethreaded"] = _backfill_threads(session, conn, account, folder)
                # Folder pane counts come from STATUS, fetched for every folder
                # at once where the server allows it.
                counts = session.status_all(entry["name"] for entry in folders)
                # A folder the server would not count this time is still a
                # folder: listed with the counts it had, not dropped. Leaving
                # it out left an account showing only its Inbox (#1).
                known = {f["name"]: f for f in store.list_folders(conn, account["id"])}
                enriched = []
                for entry in folders:
                    info = dict(entry)
                    previous = known.get(entry["name"]) or {}
                    info.update(counts.get(entry["name"]) or {
                        key: previous.get(key, 0)
                        for key in ("total", "unseen", "uidnext", "uidvalidity")})
                    enriched.append(info)
                if enriched:
                    store.save_folders(conn, account["id"], enriched)
                summary["labelsRefreshed"] = _refresh_labels(
                    session, conn, folders, counts, known, folder)
                # Proton's All Mail holds Trash and Spam too, which Proton's
                # own default leaves out; they are read along with it so the
                # list can do the same.
                if any(f["name"] == folder and f["special"] == "all" for f in folders):
                    for f in folders:
                        if f["special"] in ("trash", "junk"):
                            try:
                                mailbox.sync_folder(session, conn, f["name"], limit=500,
                                                    apply_rules=False)
                            except (mailbox.MailError, imaplib.IMAP4.error):
                                pass
                summary["account"] = account["id"]
                summary["ok"] = True
                results.append(summary)
        except (mailbox.MailError, oauth.OAuthError, config.ConfigError,
                imaplib.IMAP4.error, OSError) as exc:
            # A protocol error from one account's server is that account's
            # failure, reported; it must not end the sync of the others.
            results.append({"ok": False, "account": account["id"], "error": str(exc)})

    store.set_state(conn, "last_sync", int(time.time()))
    ok = any(r.get("ok") for r in results)
    emit({"ok": ok, "results": results, "syncedAt": int(time.time())},
         lambda d: "\n".join(
             f"{r['account']}: " + (f"+{r['added']} new, {r['unseen']} unread in {r['folder']}"
                                    if r.get("ok") else f"FAILED — {r['error']}")
             for r in d["results"]))


# The virtual folder that merges every account's inbox. Matches ALL_FOLDER in
# ui/Model.js; no server has a folder by this name and nothing is moved into it.
ALL_FOLDER = "__all__"


def cmd_list(args):
    conn = store.connect()
    if args.all_accounts:
        cmd_list_all(args, conn)
        return
    account = config.account(args.account)
    folder = args.folder
    if folder in ("archive", "sent", "trash", "drafts", "junk"):
        folder = _role_folder(conn, account, folder)
    messages = store.list_messages(
        conn, account["id"], folder=folder, limit=args.limit, offset=args.offset,
        unread_only=args.unread, flagged_only=args.flagged,
        query=args.query or "", sort=args.sort)
    store.attach_labels(conn, account["id"], messages)
    if any(f["name"] == folder and f["special"] == "all"
           for f in store.list_folders(conn, account["id"])):
        # All Mail without what is in Trash or Spam, as Proton shows it by
        # default. Gmail's All Mail has neither, so nothing changes there.
        binned = store.message_ids_in(conn, account["id"], [
            f["name"] for f in store.list_folders(conn, account["id"])
            if f["special"] in ("trash", "junk")])
        messages = [m for m in messages if m.get("messageId") not in binned]
    if args.conversations:
        # Your replies live in Sent; a conversation elsewhere includes them.
        sent = _role_folder(conn, account, "sent")
        related = [] if not sent or sent == folder else store.list_messages(
            conn, account["id"], folder=sent, limit=500)
        messages = store.as_conversations(messages, related)
    emit({"ok": True, "account": account["id"], "folder": folder or "",
          "messages": messages, "count": len(messages)},
         lambda d: "\n".join(
             f"{'●' if not m['seen'] else ' '} {when(m['date']):>10}  "
             f"{(m['fromName'] or m['fromAddr'])[:22]:22}  {m['subject'][:60]}"
             for m in d["messages"]) or "No messages cached. Run: olook sync")


def cmd_list_all(args, conn):
    """Every account's inbox in one list, newest first.

    Deliberately the inboxes and nothing else: a view that also mixed in Sent,
    Trash and Junk would not be "all my mail", it would be unusable. Each row
    carries the account it came from, which is what the reading pane shows and
    what a reply is sent from.
    """
    pairs = []
    for entry in config.accounts():
        if entry.get("enabled") is False:
            continue
        pairs.append((entry["id"], _inbox_folder(conn, entry)))
    messages = store.list_across(
        conn, pairs, limit=args.limit, offset=args.offset,
        unread_only=args.unread, flagged_only=args.flagged,
        query=args.query or "", sort=args.sort)
    for account_id, _ in pairs:
        store.attach_labels(conn, account_id,
                            [m for m in messages if m.get("account") == account_id])
    if args.conversations:
        messages = store.as_conversations(messages)
    emit({"ok": True, "account": "", "folder": ALL_FOLDER,
          "messages": messages, "count": len(messages)},
         lambda d: "\n".join(
             f"{'●' if not m['seen'] else ' '} {when(m['date']):>10}  "
             f"{(m['fromName'] or m['fromAddr'])[:22]:22}  {m['subject'][:60]}"
             for m in d["messages"]) or "No messages cached. Run: olook sync")


def _inbox_folder(conn, account):
    for entry in store.list_folders(conn, account["id"]):
        if entry["special"] == "inbox":
            return entry["name"]
    return "INBOX"


def _role_folder(conn, account, role):
    # All Mail stands in for Archive only where there is no Archive (Gmail);
    # see Session.resolve_role.
    folders = store.list_folders(conn, account["id"])
    for wanted in ((role, "all") if role == "archive" else (role,)):
        for entry in folders:
            if entry["special"] == wanted:
                return entry["name"]
    return (account.get("folders") or {}).get(role, role)


def cmd_markdown(args):
    """Render markdown to HTML, the same way sending it would.

    The composer's preview calls this rather than rendering it itself, so
    what is shown while writing is what actually goes out. A preview with its
    own opinion of markdown would be worse than none.
    """
    source = sys.stdin.read()
    emit({"ok": True, "html": markdown.to_html(source)},
         lambda d: d["html"])


def _run_grant(args, account, grant, what):
    """Sign in for one of the side grants and keep what comes back."""
    # Remembered on the account, because a refresh asks for the scope again
    # and has to ask for the same one. Written either way, so that signing in
    # again without --read-only puts the account back to the full set.
    read_only = bool(getattr(args, "read_only", False))
    if bool(account.get("graphReadOnly")) != read_only:
        account = dict(account)
        account["graphReadOnly"] = read_only
        config.upsert(account)
    grant = (graph if graph.supports(account) else caldav).grant(account)
    report = _auth_reporter(args)
    try:
        payload = oauth.authorize(grant, report, flow=args.flow or None)
    except oauth.OAuthError as exc:
        detail = _consent_advice(args, str(exc))
        if getattr(args, "stream", False):
            emit_event({"event": "error", "error": detail})
            sys.exit(1)
        raise CliError(detail) from exc

    oauth.store_tokens(grant["id"], payload)
    if getattr(args, "stream", False):
        emit_event({"ok": True, "event": "done", "account": account["id"]})
        return
    emit({"ok": True, "account": account["id"], "granted": what},
         lambda d: "Signed in for this account's " + what + ".")


# What Microsoft says when a tenant will not let people consent for
# themselves. The wording moves around; the codes do not.
NEEDS_APPROVAL = ("aadsts65001", "aadsts90094", "admin approval",
                  "administrator has not consented", "consent_required")


def _consent_advice(args, detail):
    """Add the one thing worth trying when a tenant withholds consent."""
    if getattr(args, "read_only", False):
        return detail
    if not any(mark in detail.lower() for mark in NEEDS_APPROVAL):
        return detail
    return (detail + "  Your organisation requires an administrator to "
            "approve this application. Two ways on: ask them to, or try "
            "again asking only for permissions that read, which some tenants "
            "allow without approval — add --read-only to the same command. "
            "Reading mail is unaffected either way.")


def _auth_reporter(args):
    """How a sign-in reports itself, the same way for every grant.

    The client wants one JSON object per line; a person at a terminal wants
    the browser to open and a sentence saying so. Getting this wrong is
    invisible until someone runs the command by hand and watches JSON scroll
    past while nothing opens.
    """
    streaming = bool(getattr(args, "stream", False))

    def report(event):
        if streaming:
            emit_event(event)
        elif event.get("event") == "device_code":
            print(f"\n  Go to {event['verification_uri']}\n"
                  f"  and enter the code:  {event['user_code']}\n")
        elif event.get("event") == "open_url":
            print("  Opening your browser to finish sign-in…")
        elif event.get("event") == "fallback":
            print("  The browser way round is not available here; "
                  "use the code below.")
        elif event.get("event") == "authorized":
            print("  Authorized.")

        url = event.get("verification_uri") if event.get("event") == "device_code" \
            else event.get("url")
        if url and not getattr(args, "no_browser", False):
            _open_url(url)
        if event.get("event") == "device_code" and event.get("user_code"):
            _copy_clipboard(event["user_code"])

    return report


def cmd_contacts_auth(args):
    """Grant the contacts application access, once."""
    account = config.account(args.account)
    if not book_for(account).supports(account):
        raise CliError("That account has no address book to read.")
    grant = book_for(account).grant(account)
    _run_grant(args, account, grant, "address book")


def cmd_contacts_sync(args, conn):
    """Pull each account's address book down, where it has one."""
    results = []
    for entry in config.accounts():
        if not entry.get("enabled") or entry.get("demo"):
            continue
        if not book_for(entry).supports(entry):
            continue
        if args.account and entry["id"] != config.account(args.account)["id"]:
            continue
        try:
            people = book_for(entry).fetch(entry)
        except BOOK_ERRORS as exc:
            results.append({"account": entry["id"], "ok": False, "error": str(exc)})
            continue
        store.replace_address_book(conn, entry["id"], people)
        refresh_avatar(conn, entry)
        results.append({"account": entry["id"], "ok": True, "contacts": len(people)})

    emit({"ok": any(r["ok"] for r in results) or not results,
          "results": results},
         lambda d: "\n".join(
             f"{r['account']}: " + (f"{r['contacts']} contacts"
                                    if r["ok"] else r["error"])
             for r in d["results"]) or "No account here keeps an address book.")


def cmd_contacts(args):
    """Everyone the cached mail has been to or from, and the address book."""
    conn = store.connect()
    if args.sync:
        cmd_contacts_sync(args, conn)
        return
    accounts = None
    if args.account:
        accounts = [config.account(args.account)["id"]]
    mine = [entry["email"] for entry in config.accounts()
            if not accounts or entry["id"] in accounts]
    people = store.contacts(conn, accounts=accounts, mine=mine,
                            query=args.query or "", limit=args.limit)
    emit({"ok": True, "contacts": people, "count": len(people)},
         lambda d: "\n".join(
             f"{(c['name'] or c['address'])[:28]:28}  {c['address'][:34]:34}  "
             f"{c['messages']:4d}"
             for c in d["contacts"]) or "No contacts yet. Run: olook sync")


# --------------------------------------------------------------- backends

# Google reaches the address book and the calendar through open protocols;
# Microsoft has neither, and goes through Graph. Which one an account is on
# is decided here and nowhere else, so every command below reads the same.

def book_for(account):
    """Which door to the address book this account goes through.

    Google has two, and CardDAV is the one the borrowed application may knock
    on, so it is the default and needs nothing set up. An account that has
    been given a contacts application of its own keeps the People API, which
    is what that application was registered for.
    """
    if graph.supports(account):
        return graph
    if carddav.supports(account) and not addressbook.configured(account):
        return carddav
    return addressbook


def calendar_for(account):
    return graph if graph.supports(account) else caldav


# An account that has not been signed in for yet raises OAuthError, which
# belongs on these lists as much as a refused request does. Left off, the
# first unsigned account aborted the whole command and took every other
# account's contacts and calendars down with it -- so one missing sign-in
# looked like nothing working anywhere.
BOOK_ERRORS = (addressbook.AddressBookError, carddav.AddressBookError,
               graph.GraphError, oauth.OAuthError)
CALENDAR_ERRORS = (caldav.CalendarError, graph.GraphError, oauth.OAuthError)


# ------------------------------------------------------------------ calendar

def _calendar_account(ident):
    """A mail account, or a calendar server standing in for one."""
    for entry in caldav.servers():
        if str(entry.get("id")) == str(ident):
            return caldav.server_account(entry)
    return config.account(ident)


def _calendar_accounts(args):
    """The accounts with a calendar this command should touch."""
    wanted = _calendar_account(args.account)["id"] if args.account else ""
    out = []
    for entry in config.accounts():
        if not entry.get("enabled") or entry.get("demo"):
            continue
        if wanted and entry["id"] != wanted:
            continue
        if calendar_for(entry).configured(entry):
            out.append(entry)
    for entry in caldav.servers():
        if not wanted or entry.get("id") == wanted:
            out.append(caldav.server_account(entry))
    return out


def cmd_calendar_server_add(args):
    """Add a CalDAV server: Nextcloud, Fastmail, iCloud and the like."""
    password = _secret_from_stdin("Password")
    if not password:
        raise CliError("A calendar server needs a password (or an app password).")
    try:
        entry, found = caldav.add_server(args.name, args.url, args.username, password)
    except caldav.CalendarError as exc:
        raise CliError(str(exc)) from exc
    conn = store.connect()
    store.replace_calendars(conn, entry["id"], found)
    emit({"ok": True, "server": entry, "calendars": found},
         lambda d: "Added %s — %d calendars." % (d["server"]["name"], len(d["calendars"])))


def cmd_calendar_server_forget(args):
    caldav.remove_server(args.id)
    conn = store.connect()
    for table in ("events", "calendars"):
        conn.execute(f"DELETE FROM {table} WHERE account = ?", (args.id,))
    conn.commit()
    emit({"ok": True, "removed": args.id}, lambda d: "Removed.")


def _day_bounds(text, fallback):
    """A YYYY-MM-DD on the command line, as the local midnight starting it."""
    if not text:
        return fallback
    try:
        day = datetime.datetime.strptime(str(text)[:10], "%Y-%m-%d")
    except ValueError:
        raise CliError(f"Not a date: {text}. Use YYYY-MM-DD.")
    return int(day.timestamp())


def _window(args):
    """The range to look at: a month around today unless told otherwise."""
    today = datetime.datetime.now().replace(hour=0, minute=0, second=0,
                                            microsecond=0)
    start = _day_bounds(getattr(args, "start", ""),
                        int((today - datetime.timedelta(days=7)).timestamp()))
    end = _day_bounds(getattr(args, "end", ""),
                      int((today + datetime.timedelta(days=45)).timestamp()))
    if end <= start:
        raise CliError("The end of the range is not after its start.")
    return start, end


LOCAL_CALENDARS = "local"


def _local_calendars():
    return [icsfeed.describe(entry) for entry in icsfeed.sources()]


def cmd_calendar_add(args):
    """Remember a calendar kept in a file or behind a link."""
    entry = icsfeed.add(args.name, args.file or args.url, args.colour)
    # Read it once now, so a bad link is a failure here rather than a
    # calendar that silently never shows anything.
    window_start = datetime.datetime.now() - datetime.timedelta(days=30)
    window_end = datetime.datetime.now() + datetime.timedelta(days=120)
    try:
        found = icsfeed.events(entry, window_start, window_end)
    except icsfeed.FeedError:
        icsfeed.remove(entry["id"])
        raise

    conn = store.connect()
    store.replace_calendars(conn, LOCAL_CALENDARS, _local_calendars())
    store.replace_events(conn, LOCAL_CALENDARS,
                         int(window_start.timestamp()),
                         int(window_end.timestamp()), found)
    emit({"ok": True, "calendar": entry, "events": len(found)},
         lambda d: "Added %s — %d events." % (d["calendar"]["name"], d["events"]))


def cmd_calendar_forget(args):
    """Stop showing a calendar that was kept in a file."""
    icsfeed.remove(args.id)
    conn = store.connect()
    conn.execute("DELETE FROM events WHERE account = ? AND calendar = ?",
                 (LOCAL_CALENDARS, str(args.id)))
    conn.commit()
    store.replace_calendars(conn, LOCAL_CALENDARS, _local_calendars())
    emit({"ok": True, "removed": args.id}, lambda d: "Removed.")


def cmd_calendar_auth(args):
    """Grant the calendar, which is a different ask from the mail."""
    account = config.account(args.account)
    backend = calendar_for(account)
    if not backend.supports(account):
        raise CliError("That account has no calendar to read.")
    grant = backend.grant(account)
    _run_grant(args, account, grant, "calendar")


def _parse_when(text, what):
    """A time on the command line: 2026-09-22T14:00, or 2026-09-22 for a day."""
    value = str(text or "").strip()
    for pattern in ("%Y-%m-%dT%H:%M", "%Y-%m-%d %H:%M", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d"):
        try:
            return int(datetime.datetime.strptime(value, pattern).timestamp())
        except ValueError:
            continue
    raise CliError(f"Not a time for {what}: {text}. Use YYYY-MM-DDTHH:MM.")


def _find_calendar(conn, account, calendar_id):
    """A calendar by id from the cache, or the account's first writable one."""
    found = store.calendars(conn, [account["id"]])
    if not found:
        found = calendar_for(account).calendars(account)
        store.replace_calendars(conn, account["id"], found)
    if calendar_id:
        for entry in found:
            if entry["id"] == calendar_id:
                return entry
        raise CliError(f"No calendar called {calendar_id} on this account.")
    writable = [entry for entry in found if not entry.get("readOnly")]
    if not writable:
        raise CliError("This account has no calendar that takes new appointments.")
    # The account's own calendar, not whichever shared one sorts first --
    # "Family" comes before "someone@gmail.com" alphabetically, and a new
    # appointment landing in the family's calendar is a surprise. Google names
    # the primary after the address; Outlook calls it Calendar or Agenda.
    own = str(account.get("email", "")).lower()
    for entry in writable:
        if entry["id"].lower() == own or entry["name"].lower() == own:
            return entry
    for entry in writable:
        if entry["name"].lower() in ("calendar", "agenda", "kalender"):
            return entry
    return writable[0]


def cmd_event_add(args):
    """Put a new appointment in a calendar."""
    account = _calendar_account(args.account)
    backend = calendar_for(account)
    if not backend.supports(account):
        raise CliError("That account has no calendar to add to.")
    start = _parse_when(args.start, "the start")
    if args.all_day and len(str(args.start).strip()) == 10:
        # A day given for an all-day appointment is a day, whatever the
        # clock here says about where it begins in UTC.
        start = int(datetime.datetime.strptime(str(args.start).strip(), "%Y-%m-%d")
                    .replace(tzinfo=datetime.timezone.utc).timestamp())
    if args.end:
        end = _parse_when(args.end, "the end")
        if args.all_day and len(str(args.end).strip()) == 10:
            end = int(datetime.datetime.strptime(str(args.end).strip(), "%Y-%m-%d")
                      .replace(tzinfo=datetime.timezone.utc).timestamp())
    else:
        end = start + (86400 if args.all_day else 3600)
    if end <= start:
        raise CliError("An appointment has to end after it starts.")

    conn = store.connect()
    calendar = _find_calendar(conn, account, args.calendar)
    if calendar.get("readOnly"):
        raise CliError(f"{calendar['name']} is read-only.")
    fields = {"summary": args.title, "start": start, "end": end,
              "allDay": bool(args.all_day), "location": args.location or "",
              "description": args.description or ""}
    try:
        uid = backend.create_event(account, calendar, fields)
    except CALENDAR_ERRORS as exc:
        raise CliError(str(exc)) from exc
    emit({"ok": True, "account": account["id"], "calendar": calendar["id"],
          "uid": uid, "start": start, "end": end},
         lambda d: "Added to %s." % calendar["name"])


def cmd_event_edit(args):
    """Change an appointment that is already in a calendar."""
    account = _calendar_account(args.account)
    backend = calendar_for(account)
    conn = store.connect()
    row = conn.execute("SELECT * FROM events WHERE account = ? AND uid = ? LIMIT 1",
                       (account["id"], args.uid)).fetchone()
    if not row:
        raise CliError("That appointment is not in the cache; sync first.")
    if row["read_only"]:
        raise CliError("That calendar is read-only.")
    if backend is caldav and row["recurring"]:
        # Over CalDAV an occurrence shares its series' resource: rewriting it
        # would replace every Tuesday with this one Tuesday.
        raise CliError("That is one of a series; change it where the series "
                       "was made. Olook does not rewrite a whole series yet.")

    all_day = bool(row["all_day"]) if args.all_day is None else args.all_day
    start = row["start"] if not args.start else _parse_when(args.start, "the start")
    end = row["end"] if not args.end else _parse_when(args.end, "the end")
    if args.start and not args.end:
        end = start + (int(row["end"]) - int(row["start"]))
    if end <= start:
        raise CliError("An appointment has to end after it starts.")
    fields = {
        "summary": args.title if args.title is not None else row["summary"],
        "start": start, "end": end, "allDay": all_day,
        "location": args.location if args.location is not None else row["location"],
        "description": args.description if args.description is not None else row["description"],
    }
    try:
        if backend is graph:
            backend.update_event(account, args.uid, fields)
        else:
            backend.update_event(account, row["url"], row["etag"], args.uid, fields)
    except CALENDAR_ERRORS as exc:
        raise CliError(str(exc)) from exc
    emit({"ok": True, "uid": args.uid, "start": start, "end": end},
         lambda d: "Changed.")


def cmd_event_remove(args):
    """Take an appointment out of its calendar."""
    account = _calendar_account(args.account)
    backend = calendar_for(account)
    conn = store.connect()
    row = conn.execute(
        "SELECT * FROM events WHERE account = ? AND uid = ? LIMIT 1",
        (account["id"], args.uid)).fetchone()
    try:
        if backend is graph:
            backend.delete_event(account, args.uid)
        else:
            url = row["url"] if row else ""
            if not url:
                raise CliError("That appointment is not in the cache; sync first.")
            backend.delete_event(account, url)
    except CALENDAR_ERRORS as exc:
        raise CliError(str(exc)) from exc
    conn.execute("DELETE FROM events WHERE account = ? AND uid = ?",
                 (account["id"], args.uid))
    conn.commit()
    emit({"ok": True, "removed": args.uid}, lambda d: "Removed.")


def cmd_calendars(args):
    """The calendars on each account, refreshed on request."""
    conn = store.connect()
    trouble = []
    if args.sync:
        for entry in _calendar_accounts(args):
            try:
                store.replace_calendars(conn, entry["id"],
                                        calendar_for(entry).calendars(entry))
            except CALENDAR_ERRORS as exc:
                trouble.append({"account": entry["id"], "error": str(exc)})

    if args.hide or args.show:
        for entry in _calendar_accounts(args):
            for name in (args.hide or []):
                store.hide_calendar(conn, entry["id"], name, True)
            for name in (args.show or []):
                store.hide_calendar(conn, entry["id"], name, False)

    if args.sync and not args.account:
        store.replace_calendars(conn, LOCAL_CALENDARS, _local_calendars())
    wanted = [e["id"] for e in _calendar_accounts(args)]
    if not args.account and icsfeed.sources():
        wanted.append(LOCAL_CALENDARS)
    found = store.calendars(conn, wanted or None)
    payload = {"ok": not trouble or bool(found), "calendars": found,
               # Named here so the client can head a server's calendars with
               # its name rather than its id.
               "servers": [{"id": e.get("id"), "name": e.get("name"),
                            "url": e.get("url"), "username": e.get("username")}
                           for e in caldav.servers()]}
    if trouble:
        payload["problems"] = trouble
    emit(payload, lambda d: "\n".join(
        f"{'  ' if c['hidden'] else '* '}{c['name'][:34]:34} {c['id'][:40]}"
        for c in d["calendars"]) or "No calendars. Run: olook calendars --sync")


_BRIEF_LIMITS = {"summary": 300, "location": 300, "organiser": 200,
                 "calendarName": 120, "description": 2000}


def _brief_event(event):
    """An appointment with its free text cut to a length a bar can show."""
    out = dict(event)
    for key, limit in _BRIEF_LIMITS.items():
        value = out.get(key)
        if isinstance(value, str) and len(value) > limit:
            out[key] = value[:limit].rstrip() + "…"
    for key, value in list(out.items()):
        if isinstance(value, str) and key not in _BRIEF_LIMITS and len(value) > 500:
            out[key] = value[:500]
    return out


def cmd_calendar(args):
    """What is on the calendar between two dates."""
    conn = store.connect()
    start, end = _window(args)
    accounts = _calendar_accounts(args)
    trouble = []

    if args.sync:
        for entry in accounts:
            try:
                found = calendar_for(entry).calendars(entry)
                store.replace_calendars(conn, entry["id"], found)
                hidden = {c["id"] for c in store.calendars(conn, [entry["id"]])
                          if c["hidden"]}
                gathered = []
                for calendar in found:
                    if calendar["id"] in hidden:
                        continue
                    gathered.extend(calendar_for(entry).events(
                        entry, calendar,
                        datetime.datetime.fromtimestamp(start),
                        datetime.datetime.fromtimestamp(end)))
                store.replace_events(conn, entry["id"], start, end, gathered)
            except CALENDAR_ERRORS as exc:
                trouble.append({"account": entry["id"], "error": str(exc)})

    if args.sync and not args.account:
        store.replace_calendars(conn, LOCAL_CALENDARS, _local_calendars())
        hidden_now = {c["id"] for c in store.calendars(conn, [LOCAL_CALENDARS])
                      if c["hidden"]}
        gathered = []
        for entry in icsfeed.sources():
            if entry.get("id") in hidden_now:
                continue
            try:
                gathered.extend(icsfeed.events(
                    entry,
                    datetime.datetime.fromtimestamp(start),
                    datetime.datetime.fromtimestamp(end)))
            except icsfeed.FeedError as exc:
                trouble.append({"account": str(entry.get("name") or entry.get("id")),
                                "error": str(exc)})
        store.replace_events(conn, LOCAL_CALENDARS, start, end, gathered)

    scope = [e["id"] for e in accounts]
    if not args.account and icsfeed.sources():
        scope.append(LOCAL_CALENDARS)
    hidden = {c["id"] for c in store.calendars(conn) if c["hidden"]}
    rows = [e for e in store.events(conn, scope or None, start, end)
            if e["calendar"] not in hidden]
    total = len(rows)
    # For a reader that must stay small -- the bar's calendar lives in the
    # shell for the whole session. Calendars come from whoever publishes them,
    # so the answer is bounded by count and by the length of each text.
    if args.max_events and args.max_events > 0:
        rows = rows[:args.max_events]
    if args.brief:
        rows = [_brief_event(e) for e in rows]
    payload = {"ok": not trouble or bool(rows), "events": rows,
               "count": len(rows), "total": total, "start": start, "end": end}
    if trouble:
        payload["problems"] = trouble
        if not rows:
            payload["error"] = trouble[0]["error"]
    emit(payload, lambda d: "\n".join(
        ("%s  %-5s  %s" % (e["day"], "all day" if e["allDay"]
                           else time.strftime("%H:%M", time.localtime(e["start"])),
                           e["summary"][:52]))
        for e in d["events"]) or "Nothing on. Run: olook calendar --sync")


def cmd_contact_save(args):
    """Add a contact, or change one that is already in the book."""
    account = config.account(args.account)
    if not book_for(account).supports(account) or not book_for(account).configured(account):
        raise CliError("That account has no address book to write to.")

    conn = store.connect()
    contact = {
        "name": args.name or "",
        "emails": args.email or [],
        "phones": args.phone or [],
        "organisation": args.organisation or "",
    }

    if args.resource:
        # Edits are whole-record: whatever is passed replaces what is there,
        # so fill the gaps from the cached copy rather than wiping a phone
        # number because this edit only touched the name.
        cached = store.contact(conn, account["id"], args.resource) or {}
        for key in ("name", "organisation"):
            if getattr(args, key) is None:
                contact[key] = cached.get(key, "")
        if args.email is None:
            contact["emails"] = cached.get("emails") or []
        if args.phone is None:
            contact["phones"] = cached.get("phones") or []
        etag = args.etag or cached.get("etag", "")
        person = book_for(account).update(account, args.resource, etag, contact)
    else:
        person = book_for(account).create(account, contact)

    store.save_contact(conn, account["id"], person)
    emit({"ok": True, "contact": person},
         lambda d: "Saved " + (d["contact"]["name"] or d["contact"]["resource"]))


def cmd_contact_remove(args):
    """Take a contact out of the account's address book."""
    account = config.account(args.account)
    if not book_for(account).supports(account) or not book_for(account).configured(account):
        raise CliError("That account has no address book to write to.")
    book_for(account).remove(account, args.resource)
    store.forget_contact(store.connect(), account["id"], args.resource)
    emit({"ok": True, "resource": args.resource}, lambda d: "Deleted.")


def cmd_body(args):
    account = config.account(args.account)
    conn = store.connect()
    folder = args.folder
    cached = None if args.refresh else store.get_body(conn, account["id"], folder, args.uid)
    mark_pending = bool(cached and args.mark_read and args.defer_cached_mark_read
                        and not account.get("demo"))

    if account.get("demo"):
        if not cached:
            raise CliError("The demo account has no server to fetch from.")
        if args.mark_read:
            store.set_flags(conn, account["id"], folder, [args.uid], seen=True)
        summary = store.get_message(conn, account["id"], folder, args.uid) or {}
        emit({"ok": True, "message": summary,
              "body": _body_payload(cached, summary, args.remote_images)},
             lambda d: d["body"]["text"])
        return

    if not cached:
        with mailbox.Session(account) as session:
            # Read-write when the message is about to be marked read: STORE
            # against a folder opened read-only is an error, and it used to
            # take the whole message down with it — you asked to read a mail
            # and got "could not be loaded" instead.
            session.select(folder, readonly=not args.mark_read)
            raw = session.fetch_message(args.uid)
            extracted = message.extract(raw)
            _save_inline_images(raw, extracted, account["id"], folder, args.uid)
            store.save_body(conn, account["id"], folder, args.uid, extracted["text"],
                            extracted["html"], extracted["parts"], extracted["headers"])
            if args.mark_read:
                # The body is already in hand; a server that will not take
                # the flag is not a reason to withhold it.
                try:
                    session.store_flags([args.uid], ["\\Seen"], add=True)
                except mailbox.MailError:
                    pass
                else:
                    store.set_flags(conn, account["id"], folder, [args.uid], seen=True)
                    _follow_copies(session, conn, account, folder, [args.uid], seen=True)
        cached = store.get_body(conn, account["id"], folder, args.uid)
    elif args.mark_read and not mark_pending:
        _mark_seen(account, conn, folder, [args.uid], True)

    summary = store.get_message(conn, account["id"], folder, args.uid) or {}
    if summary:
        store.attach_labels(conn, account["id"], [summary])
    payload = {"ok": True, "message": summary,
               "body": _body_payload(cached, summary, args.remote_images)}
    if mark_pending:
        payload["markReadPending"] = True
    emit(payload,
         lambda d: f"{d['message'].get('subject','')}\n"
                   f"From: {d['message'].get('fromName','')} <{d['message'].get('fromAddr','')}>\n"
                   f"{'-' * 60}\n{d['body']['text'][:4000]}")


def _save_inline_images(raw, extracted, account_id, folder, uid):
    """Write the images an HTML message references by cid: next to the cache.

    They are what makes a newsletter look like itself; everything remote stays
    unfetched, so this is the only picture the reading pane ever shows.
    """
    if not extracted.get("html"):
        return
    target = config.ATTACHMENT_DIR / "inline" / f"{account_id}-{_safe(folder)}-{uid}"
    for part in extracted.get("parts") or []:
        if not part.get("cid") or not str(part.get("mime", "")).startswith("image/"):
            continue
        if int(part.get("size") or 0) > 8_000_000:
            continue
        try:
            part["path"] = message.save_part(raw, part["index"], dest_dir=target,
                                             filename=part.get("filename"))
        except (OSError, ValueError):
            continue


def _safe(name):
    return "".join(c if c.isalnum() or c in "-_." else "-" for c in str(name))[:40]


def _body_payload(body, summary, forced_remote):
    """The body as the reading pane wants it, trust decided first."""
    trust = _auto_images(body, summary)
    rendered = _with_rich(body, forced_remote or trust["autoImages"])
    rendered.update(trust)
    return rendered


def _auto_images(body, summary):
    """Whether this message's pictures may load without being asked.

    Two things have to hold: the sender is one you have said yes to, and the
    message really is from them. DKIM or DMARC passing is what makes the
    second true, and is the whole reason the list is safe to keep. Without it,
    anyone could put your bank's address in a From line and inherit the
    permission you gave your bank.
    """
    account = None
    try:
        account = config.account((summary or {}).get("account") or None)
    except config.ConfigError:
        pass
    auth = message.authentication((body or {}).get("headers") or {}, account)
    sender = str((summary or {}).get("fromAddr") or "").strip().lower()
    trusted = bool(sender) and sender in config.trusted_senders()
    policy = config.image_policy()

    if policy == "never":
        auto = False
    elif policy == "trusted":
        auto = trusted
    else:
        # Signed mail, or a sender you named. The list still matters: it is
        # how a sender whose server says nothing about them gets through.
        auto = trusted or auth["verified"]

    return {
        "authentication": auth,
        "senderTrusted": trusted,
        "imagePolicy": policy,
        "autoImages": auto,
    }


def _with_rich(body, allow_remote=False):
    """Add the two renderings the reading pane can display.

    `document` is the whole message for the web view, which lays out the
    stylesheet the message came with. `rich` is the same message flattened for
    Qt's rich text, and is what a shell without the web renderer shows.
    """
    if not body:
        return body
    images = {}
    for part in body.get("parts") or []:
        if part.get("cid") and part.get("path"):
            images[part["cid"]] = part["path"]
    source = body.get("html", "")
    rendered = htmlrich.to_rich(source, images)
    body["rich"] = rendered["html"]
    body["blockedImages"] = rendered["blockedImages"]
    document = htmldoc.to_document(source, images, allow_remote)
    body["document"] = document["html"]
    if allow_remote:
        # Nothing is being withheld any more, so the reading pane has nothing
        # left to offer to load.
        body["blockedImages"] = 0
    return body


# Files that run rather than open: a sender's .desktop file or script is
# saved, never handed to whatever runs it.
_RUNNABLE = {".desktop", ".sh", ".bash", ".zsh", ".fish", ".py", ".pl", ".rb",
             ".appimage", ".run", ".bin", ".jar", ".exe", ".msi", ".bat", ".cmd",
             ".com", ".scr", ".ps1", ".vbs", ".js", ".flatpakref", ".deb", ".rpm"}


def _downloads_dir():
    """Where a saved attachment goes: the desktop's Downloads folder."""
    try:
        done = subprocess.run(["xdg-user-dir", "DOWNLOAD"], capture_output=True,
                              text=True, timeout=5)
        found = done.stdout.strip()
        if done.returncode == 0 and found and found != str(pathlib.Path.home()):
            return found
    except (OSError, subprocess.SubprocessError):
        pass
    return str(pathlib.Path.home() / "Downloads")


def cmd_attachment(args):
    """Open an attachment in its own app, or save it to Downloads.

    Opening uses a private copy in the cache and the app the desktop has
    chosen for that type (xdg-open: a PDF viewer, an image viewer) -- not the
    browser, which is for links.
    """
    account = config.account(args.account)
    with mailbox.Session(account) as session:
        session.select(args.folder, readonly=True)
        raw = session.fetch_message(args.uid)
        dest = args.dest or (None if args.open else _downloads_dir())
        try:
            path = message.save_part(raw, args.index, dest)
        except (ValueError, OSError) as exc:
            raise CliError(f"Could not save that attachment: {exc}") from exc
    opened = False
    if args.open:
        if os.path.splitext(path)[1].lower() in _RUNNABLE:
            # Kept, but not run: the user can look at it in Downloads.
            moved = message.save_part(raw, args.index, _downloads_dir())
            os.unlink(path)
            emit({"ok": True, "path": moved, "opened": False, "runnable": True},
                 lambda d: f"Not opened, as it would run: saved to {d['path']}")
            return
        if shutil.which("xdg-open"):
            subprocess.Popen(["xdg-open", path], stdout=subprocess.DEVNULL,
                             stderr=subprocess.DEVNULL, start_new_session=True)
            opened = True
    emit({"ok": True, "path": path, "opened": opened},
         lambda d: ("Opened " if d["opened"] else "Saved to ") + d["path"])


def cmd_flag(args):
    account = config.account(args.account)
    conn = store.connect()
    uids = [int(u) for u in args.uid]
    flag_map = {
        "seen": ("\\Seen", True, {"seen": True}),
        "unseen": ("\\Seen", False, {"seen": False}),
        "flagged": ("\\Flagged", True, {"flagged": True}),
        "unflagged": ("\\Flagged", False, {"flagged": False}),
        "answered": ("\\Answered", True, {"answered": True}),
    }
    if args.set not in flag_map:
        raise CliError(f"Unknown flag: {args.set}")
    flag, add, local = flag_map[args.set]
    if not account.get("demo"):
        with mailbox.Session(account) as session:
            session.select(args.folder, readonly=False)
            session.store_flags(uids, [flag], add=add)
            store.set_flags(conn, account["id"], args.folder, uids, **local)
            _follow_copies(session, conn, account, args.folder, uids, **local)
    store.set_flags(conn, account["id"], args.folder, uids, **local)
    emit({"ok": True, "uids": uids, "set": args.set}, lambda d: "Updated.")


def _mark_seen(account, conn, folder, uids, seen):
    with mailbox.Session(account) as session:
        session.select(folder, readonly=False)
        session.store_flags(uids, ["\\Seen"], add=seen)
        store.set_flags(conn, account["id"], folder, uids, seen=seen)
        _follow_copies(session, conn, account, folder, uids, seen=seen)


def _follow_copies(session, conn, account, folder, uids, **flags):
    """After a flag change, the other folders holding the same messages.

    The server sets a flag on every copy -- All Mail, the message's folder
    and labels on Proton, labels on Gmail -- so the cached copies follow,
    and those folders' unread counts are asked for again. Only these few: a
    count for every folder costs a round trip each on servers without
    LIST-STATUS, on every message opened. Best effort: the flag itself is
    already set.
    """
    others = store.copies_elsewhere(conn, account["id"], folder, uids)
    for other, copies in others.items():
        store.set_flags(conn, account["id"], other, copies, **flags)
    if "seen" not in flags:
        return
    wanted = {folder, *others}
    wanted.update(f["name"] for f in store.list_folders(conn, account["id"])
                  if f["special"] == "all")
    try:
        store.set_folder_counts(conn, account["id"], session.status_all(sorted(wanted)))
    except (mailbox.MailError, imaplib.IMAP4.error):
        pass


def cmd_move(args):
    account = config.account(args.account)
    conn = store.connect()
    uids = [int(u) for u in args.uid]
    if account.get("demo"):
        store.delete_messages(conn, account["id"], args.folder, uids)
        emit({"ok": True, "moved": uids, "to": args.to},
             lambda d: f"Moved {len(d['moved'])} to {d['to']}")
        return
    with mailbox.Session(account) as session:
        folders = session.list_folders()
        target = session.resolve_role(args.to, folders) if args.to in (
            "archive", "sent", "trash", "drafts", "junk") else args.to
        if not target:
            raise CliError(f"No folder for '{args.to}' on this account")
        session.select(args.folder, readonly=False)
        session.move(uids, target)
    store.delete_messages(conn, account["id"], args.folder, uids)
    emit({"ok": True, "moved": uids, "to": target},
         lambda d: f"Moved {len(d['moved'])} to {d['to']}")


def cmd_images(args):
    """When pictures in a message may load without being asked."""
    if not args.policy:
        emit({"ok": True, "policy": config.image_policy(),
              "choices": list(config.IMAGE_POLICIES)},
             lambda d: f"{d['policy']}  (of {', '.join(d['choices'])})")
        return
    emit({"ok": True, "policy": config.set_image_policy(args.policy)},
         lambda d: f"Images now load when: {d['policy']}")


def cmd_compose_format(args):
    """What a new message is written in: plain, markdown or html."""
    if not args.format:
        emit({"ok": True, "format": config.compose_format(),
              "choices": list(config.COMPOSE_FORMATS)},
             lambda d: f"New messages: {d['format']}  (of {', '.join(d['choices'])})")
        return
    emit({"ok": True, "format": config.set_compose_format(args.format)},
         lambda d: f"New messages now: {d['format']}")


def cmd_body_view(args):
    """Whether a message body opens formatted, or as the plain text under it."""
    if not args.view:
        emit({"ok": True, "view": config.body_view(),
              "choices": list(config.BODY_VIEWS)},
             lambda d: f"Bodies open: {d['view']}  (of {', '.join(d['choices'])})")
        return
    emit({"ok": True, "view": config.set_body_view(args.view)},
         lambda d: f"Bodies now open: {d['view']}")


def cmd_trust(args):
    """Senders whose pictures load without being asked about."""
    if args.action == "list":
        emit({"ok": True, "senders": sorted(config.trusted_senders())},
             lambda d: "\n".join(d["senders"]) or "Nobody trusted yet.")
        return
    senders = config.set_trusted(args.address, args.action == "add")
    emit({"ok": True, "senders": senders, "address": args.address},
         lambda d: ("Trusting " if args.action == "add" else "No longer trusting ")
                   + d["address"])


def cmd_rule(args):
    """List, add and remove the rules that run over newly synced mail."""
    doc = config.load()
    current = list(doc.get("rules") or [])

    if args.action == "list":
        emit({"ok": True, "rules": [
                {"index": i, "rule": r, "says": rules.describe(r)}
                for i, r in enumerate(current)]},
             lambda d: "\n".join(f"{r['index']}: {r['says']}" for r in d["rules"])
                       or "No rules yet.")
        return

    if args.action == "remove":
        if args.index is None or not 0 <= args.index < len(current):
            raise CliError("Which rule? Run: olook rule list")
        dropped = current.pop(args.index)
        doc["rules"] = current
        config.save(doc)
        emit({"ok": True, "removed": rules.describe(dropped)},
             lambda d: f"Removed: {d['removed']}")
        return

    when = {name: value for name, value in
            (("from", args.sender), ("to", args.to), ("subject", args.subject))
            if value}
    then = {}
    if args.move:
        then["move"] = args.move
    if args.category:
        then["category"] = args.category
    if args.read:
        then["read"] = True
    if not when:
        raise CliError("A rule needs something to match on.")
    if not then:
        raise CliError("A rule needs something to do.")

    rule = {"when": when, "then": then}
    current.append(rule)
    doc["rules"] = current
    config.save(doc)
    emit({"ok": True, "added": rules.describe(rule)},
         lambda d: f"Added: {d['added']}")


def cmd_category(args):
    """Put a category on messages, or take one off.

    Categories are IMAP keywords: ordinary flags that are not one of the five
    the protocol defines. Most servers keep them; Gmail shows them as labels,
    which means a category set here appears on the phone as well.
    """
    account = config.account(args.account)
    conn = store.connect()
    uids = [int(u) for u in args.uid]
    name = args.name.strip()
    if not name:
        raise CliError("A category needs a name.")
    if not account.get("demo"):
        with mailbox.Session(account) as session:
            session.select(args.folder, readonly=False)
            session.store_flags(uids, [name], add=not args.remove)
    store.set_keywords(conn, account["id"], args.folder, uids,
                       add=() if args.remove else (name,),
                       remove=(name,) if args.remove else ())
    emit({"ok": True, "uids": uids, "category": name, "removed": args.remove},
         lambda d: ("Removed " if d["removed"] else "Added ")
                   + f"{d['category']} on {len(d['uids'])} message(s)")


def cmd_unmove(args):
    """Put messages back where they came from, found by Message-ID.

    A move is a copy followed by a delete, so the uid we knew is gone the
    moment the message lands somewhere else. The id it carries is the only
    handle that survives the trip, which is what makes undo possible at all.
    """
    account = config.account(args.account)
    if account.get("demo"):
        raise CliError("The demo account has no server to put anything back on.")
    restored = []
    missing = []
    with mailbox.Session(account) as session:
        session.select(args.folder, readonly=False)
        for message_id in args.message_id:
            found = session.find_message_id(message_id)
            if not found:
                missing.append(message_id)
                continue
            session.move(found, args.to)
            restored.extend(found)
    emit({"ok": True, "restored": restored, "missing": missing, "to": args.to},
         lambda d: f"Put {len(d['restored'])} back in {d['to']}")


def cmd_delete(args):
    account = config.account(args.account)
    conn = store.connect()
    uids = [int(u) for u in args.uid]
    if account.get("demo"):
        store.delete_messages(conn, account["id"], args.folder, uids)
        emit({"ok": True, "deleted": uids, "to": "Deleted Items"},
             lambda d: f"Deleted {len(d['deleted'])}")
        return
    with mailbox.Session(account) as session:
        folders = session.list_folders()
        trash = session.resolve_role("trash", folders)
        session.select(args.folder, readonly=False)
        if args.purge or (trash and args.folder == trash) or not trash:
            session.store_flags(uids, ["\\Deleted"], add=True)
            session.expunge(uids)
            target = "(expunged)"
        else:
            session.move(uids, trash)
            target = trash
    store.delete_messages(conn, account["id"], args.folder, uids)
    emit({"ok": True, "deleted": uids, "to": target},
         lambda d: f"Deleted {len(d['deleted'])} → {d['to']}")


def cmd_search(args):
    account = config.account(args.account)
    conn = store.connect()
    if not args.server:
        messages = store.list_messages(conn, account["id"], folder=args.folder,
                                       limit=args.limit, query=args.query)
        emit({"ok": True, "messages": messages, "scope": "cache"},
             lambda d: "\n".join(f"{when(m['date']):>10}  {m['subject'][:70]}"
                                 for m in d["messages"]))
        return
    with mailbox.Session(account) as session:
        session.select(args.folder or "INBOX", readonly=True)
        # Quoted as IMAP wants it, and on one line: a line break would end the
        # command early and start another one.
        uids = session.search_text(args.query, limit=args.limit)
        rows = [mailbox.header_row(account["id"], args.folder or "INBOX", item)
                for item in session.fetch_headers(uids)]
    store.upsert_messages(conn, rows)
    messages = [m for m in (store.get_message(conn, account["id"], row["folder"], row["uid"])
                            for row in rows) if m]
    messages.sort(key=lambda m: m["date"], reverse=True)
    emit({"ok": True, "messages": messages, "scope": "server", "count": len(messages)},
         lambda d: "\n".join(f"{when(m['date']):>10}  {m['subject'][:70]}"
                             for m in d["messages"]))


# ---------------------------------------------------------------- mail: write

def cmd_send(args):
    account = config.account(args.account)
    if args.draft == "-":
        draft = json.loads(sys.stdin.read() or "{}")
    else:
        with open(args.draft, "r", encoding="utf-8") as handle:
            draft = json.load(handle)
    if args.at:
        # Send later: the outbox already holds messages until a sync can send
        # them, so a scheduled one is the same file with a time on it.
        send_at = _parse_send_at(args.at)
        path = _queue_message(account["id"], draft, send_at)
        emit({"ok": True, "queued": True, "scheduled": True, "sendAt": send_at,
              "path": str(path)},
             lambda d: f"Will be sent at {datetime.datetime.fromtimestamp(d['sendAt']):%Y-%m-%d %H:%M}.")
        return
    try:
        result = send.send(account, draft, save_to_sent=not args.no_save)
    except send.SendError as exc:
        # A server that cannot be reached is a message that has not been sent
        # yet; a server that refuses it is a message that will never go. Only
        # the first is worth keeping to try again.
        if not args.queue or not _looks_unreachable(exc):
            raise
        path = _queue_message(account["id"], draft)
        emit({"ok": True, "queued": True, "path": str(path),
              "reason": str(exc)},
             lambda d: "No connection — kept in the outbox to send later.")
        return
    emit({"ok": True, "queued": False, **result},
         lambda d: f"Sent to {', '.join(d['recipients'])}")


def _looks_unreachable(error):
    text = str(error).lower()
    return ("cannot reach" in text or "temporary failure" in text
            or "name or service not known" in text or "network" in text
            or "timed out" in text)


def _queue_message(account_id, draft, send_at=0):
    config.ensure_dirs()
    stamp = f"{int(time.time() * 1000)}-{account_id}"
    path = config.OUTBOX_DIR / f"{_safe(stamp)}.json"
    held = {"account": account_id, "draft": draft}
    if send_at:
        held["sendAt"] = int(send_at)
    path.write_text(json.dumps(held), encoding="utf-8")
    return path


def _parse_send_at(text):
    """Seconds since the epoch, or a time as the calendar commands take it."""
    value = str(text).strip()
    send_at = int(value) if value.isdigit() else _parse_when(value, "sending")
    if send_at <= time.time():
        raise CliError("That time has already passed.")
    return send_at


def _held(path):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _outbox_path(text):
    """A path from `outbox`'s own listing, and nothing outside the outbox."""
    path = pathlib.Path(text).resolve()
    if path.parent != config.OUTBOX_DIR.resolve() or not path.is_file():
        raise CliError("That message is no longer waiting in the outbox.")
    return path


def cmd_outbox(args):
    """What is waiting to go out, and a nudge to try again."""
    config.ensure_dirs()
    waiting = sorted(config.OUTBOX_DIR.glob("*.json"))
    now = time.time()

    if args.cancel:
        # Taking a message back puts it in Drafts, so what was written is
        # never lost with the schedule.
        path = _outbox_path(args.cancel)
        held = _held(path) or {}
        account = config.account(held.get("account"))
        draft = held.get("draft") or {}
        saved = None
        if not account.get("demo"):
            saved = send.save_draft(account, draft)
        path.unlink(missing_ok=True)
        emit({"ok": True, "cancelled": str(path), "draft": saved,
              "subject": draft.get("subject", "")},
             lambda d: "Moved back to Drafts." if d["draft"] else "Cancelled.")
        return

    if not args.flush:
        items = []
        for path in waiting:
            held = _held(path)
            if held is None:
                continue
            draft = held.get("draft") or {}
            items.append({"path": str(path), "account": held.get("account", ""),
                          "subject": draft.get("subject", ""),
                          "to": draft.get("to", []),
                          "sendAt": int(held.get("sendAt") or 0)})
        scheduled = sum(1 for item in items if item["sendAt"] > now)
        emit({"ok": True, "waiting": len(items) - scheduled,
              "scheduled": scheduled, "messages": items},
             lambda d: f"{d['waiting']} waiting to send, {d['scheduled']} scheduled")
        return

    # The bar and an open window both flush, so a message is claimed by
    # renaming it before it is sent: the rename succeeds for one of them and
    # the other finds the file gone. A claim left behind by a crash is
    # released once it is old enough that no send can still be running.
    for stale in config.OUTBOX_DIR.glob("*.sending"):
        if now - stale.stat().st_mtime > 900:
            stale.rename(stale.with_suffix(".json"))
            waiting.append(stale.with_suffix(".json"))

    sent, failed = [], []
    for path in sorted(set(waiting)):
        held = _held(path)
        if held is None:
            path.unlink(missing_ok=True)
            continue
        if int(held.get("sendAt") or 0) > now:
            continue
        claim = path.with_suffix(".sending")
        try:
            path.rename(claim)
        except FileNotFoundError:
            continue
        try:
            account = config.account(held.get("account"))
            send.send(account, held.get("draft") or {})
        except Exception as exc:
            # Still no connection, or an account that has since gone: leave it.
            claim.rename(path)
            failed.append({"path": str(path), "error": str(exc)})
            continue
        claim.unlink(missing_ok=True)
        sent.append(str(path))
    emit({"ok": True, "sent": len(sent), "failed": len(failed),
          "errors": failed},
         lambda d: f"Sent {d['sent']}, {d['failed']} still waiting")


def cmd_draft_save(args):
    """Store a JSON draft in the Drafts folder so it survives being closed."""
    account = config.account(args.account)
    if account.get("demo"):
        raise CliError("Demo accounts have no server to store drafts on.")
    draft = json.loads(sys.stdin.read() or "{}")
    result = send.save_draft(account, draft, replace_uid=args.replace)
    emit({"ok": True, **result},
         lambda d: f"Draft saved to {d['folder']} as uid {d['uid']}")


def cmd_draft_discard(args):
    """Drop a stored draft — what sending one, or discarding it, ends with."""
    account = config.account(args.account)
    if account.get("demo"):
        raise CliError("Demo accounts have no server to store drafts on.")
    result = send.discard_draft(account, args.uid)
    emit({"ok": True, **result}, lambda d: "Draft discarded.")


def cmd_draft(args):
    """Build a reply/forward draft from a cached message."""
    account = config.account(args.account)
    conn = store.connect()
    body = store.get_body(conn, account["id"], args.folder, args.uid)
    if not body:
        with mailbox.Session(account) as session:
            session.select(args.folder, readonly=True)
            raw = session.fetch_message(args.uid)
            extracted = message.extract(raw)
            store.save_body(conn, account["id"], args.folder, args.uid,
                            extracted["text"], extracted["html"],
                            extracted["parts"], extracted["headers"])
        body = store.get_body(conn, account["id"], args.folder, args.uid)

    original = {"headers": body["headers"]}
    if args.kind == "forward":
        draft = send.forward_draft(account, original, body["text"],
                                   body_html=body.get("html", ""))
    else:
        draft = send.reply_draft(account, original, body["text"],
                                 reply_all=(args.kind == "reply-all"),
                                 body_html=body.get("html", ""))
    emit({"ok": True, "draft": draft}, lambda d: json.dumps(d["draft"], indent=2))


# --------------------------------------------------------------------- status

def _seen_key(account_id):
    return f"seen_uid:{account_id}"


def parse_mailto(uri):
    """A mailto: link (RFC 6068) as a draft the composer can load.

    mailto:a@x.org,b@x.org?cc=c@x.org&subject=Hi%20there&body=Line%0Aline
    Addresses may also come as to=, and every header may repeat.
    """
    text = str(uri or "").strip()
    if text.lower().startswith("mailto:"):
        text = text[7:]
    path, _, query = text.partition("?")
    fields = {"to": [], "cc": [], "bcc": []}

    def addresses(value):
        return [a.strip() for a in urllib.parse.unquote(value).split(",") if a.strip()]

    fields["to"].extend(addresses(path))
    subject, body = "", ""
    for key, value in urllib.parse.parse_qsl(query, keep_blank_values=True):
        name = key.lower()
        if name in fields:
            fields[name].extend(a.strip() for a in value.split(",") if a.strip())
        elif name == "subject":
            subject = value
        elif name == "body":
            # Links write line breaks as %0D%0A; the composer wants \n.
            body = value.replace("\r\n", "\n")
    return {"to": fields["to"], "cc": fields["cc"], "bcc": fields["bcc"],
            "subject": subject, "body": body, "format": config.compose_format()}


def cmd_mailto(args):
    """Open a compose window for a mailto: link: the handler for the desktop."""
    draft = parse_mailto(args.uri)
    if args.print:
        emit({"ok": True, "draft": draft}, lambda d: json.dumps(d["draft"], indent=2))
        return
    try:
        done = subprocess.run(["omarchy-shell", "ttt.olook-window", "newMessageWith",
                               json.dumps(draft)],
                              capture_output=True, text=True, timeout=15)
    except (OSError, subprocess.SubprocessError) as exc:
        raise CliError(f"Could not reach the Omarchy shell: {exc}") from exc
    if done.returncode != 0 or "ok" not in done.stdout:
        raise CliError("The Omarchy shell did not open a compose window: "
                       + (done.stderr.strip() or done.stdout.strip() or "no answer"))
    emit({"ok": True, "draft": draft}, lambda d: "Compose window opened.")


def _describe_setup(d):
    state = d["state"]
    lines = []
    lines.append(("ok   " if state["cli"]["ok"] else "--   ") + "olook command at " + state["cli"]["path"])
    r = state["renderer"]
    if r["active"]:
        lines.append("ok   HTML renderer active")
    elif not r["built"]:
        lines.append("--   HTML renderer not built" + ("" if r["compiler"] else " (needs gcc)"))
    elif r["configured"]:
        lines.append("--   HTML renderer ready; restart the shell: omarchy restart shell")
    else:
        lines.append("--   HTML renderer built; to turn it on, "
                     + ("replace the argcshim line in" if r["stale"] else "add to")
                     + " ~/.config/hypr/hyprland.lua, then hyprctl reload && omarchy restart shell:")
        lines.append("       " + r["line"])
    m = state["mailto"]
    lines.append(("ok   " if m["ok"] else "--   ") + "mailto: links open Olook"
                 + ("" if m["ok"] else f" (now: {m['current'] or 'nothing'})"))
    if d.get("replacedMailto"):
        lines.append(f"     was {d['replacedMailto']}; to go back: "
                     f"xdg-mime default {d['replacedMailto']} x-scheme-handler/mailto")
    launcher = state.get("launcher") or {}
    lines.append(("ok   " if launcher.get("ok") else "--   ") + "Olook in the app menu")
    for problem in d.get("problems") or []:
        lines.append("!!   " + problem)
    return "\n".join(lines)


def cmd_finish_setup(args):
    """The command, the HTML renderer and the mailto: handler, outside the plugin."""
    if args.remove:
        kept = hostsetup.remove()
        payload = {"ok": True, "removed": True, "keptBecauseNotOlooks": kept}
        describe = lambda d: "\n".join(["Removed what Olook had put outside its folder."]
                                       + ["!!   " + k for k in d["keptBecauseNotOlooks"]])
        if args.text:
            print(describe(payload))
        else:
            emit(payload, describe)
        return
    if args.check:
        payload = {"ok": True, "state": hostsetup.check()}
    else:
        result = hostsetup.run()
        payload = {"ok": not result["problems"], **result}
    if args.text:
        print(_describe_setup(payload))
        return
    emit(payload, _describe_setup)


def cmd_notify(args):
    """A desktop notification whose text never touches a command line.

    notify-send takes the title and body as arguments, and a process's
    arguments are readable by every account on the machine (/proc) for as
    long as it runs -- which, waiting for a click, is minutes. So the text
    comes in on stdin as JSON ({"summary", "body", "app", "icon"}) and goes
    to the notification server over D-Bus. Prints the action when the
    notification is clicked, as `notify-send --action` does, and exits when
    it is answered, closed, or after --wait seconds.

    Without PyGObject there is no D-Bus here, and the notification says only
    which app it is from: less useful, but nothing private on display.
    """
    try:
        data = json.loads(sys.stdin.read() or "{}")
    except ValueError:
        data = {}
    app = str(data.get("app") or "Olook")
    icon = str(data.get("icon") or "")
    summary = str(data.get("summary") or app)
    body = str(data.get("body") or "")
    try:
        import gi
        gi.require_version("Gio", "2.0")
        from gi.repository import Gio, GLib
    except (ImportError, ValueError):
        done = subprocess.run(["notify-send", f"--app-name={app}", f"--icon={icon}",
                               "--action=default=Open", "--", app, "Open to see it"],
                              capture_output=True, text=True, timeout=args.wait + 5)
        if done.stdout.strip():
            print(done.stdout.strip(), flush=True)
        return

    bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
    loop = GLib.MainLoop()
    sent = {"id": None}

    def answered(_conn, _sender, _path, _iface, name, params):
        values = params.unpack()
        if values[0] != sent["id"]:
            return
        if name == "ActionInvoked":
            print(values[1], flush=True)
        loop.quit()

    # Listening before sending, so an answer cannot arrive unheard.
    for signal in ("ActionInvoked", "NotificationClosed"):
        bus.signal_subscribe(None, "org.freedesktop.Notifications", signal,
                             "/org/freedesktop/Notifications", None,
                             Gio.DBusSignalFlags.NONE, answered)
    reply = bus.call_sync(
        "org.freedesktop.Notifications", "/org/freedesktop/Notifications",
        "org.freedesktop.Notifications", "Notify",
        GLib.Variant("(susssasa{sv}i)",
                     (app, 0, icon, summary, body, ["default", "Open"], {}, -1)),
        GLib.VariantType("(u)"), Gio.DBusCallFlags.NONE, -1, None)
    sent["id"] = reply.unpack()[0]
    GLib.timeout_add_seconds(max(1, args.wait), loop.quit)
    loop.run()


def _portal_pick(title):
    """Files chosen in the desktop's own file dialog, through the XDG portal.

    Returns None when there is no portal to ask; [] when the dialog was
    cancelled.
    """
    try:
        import gi
        gi.require_version("Gio", "2.0")
        from gi.repository import Gio, GLib
        bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
    except Exception:
        return None
    token = f"olook{os.getpid()}"
    sender = bus.get_unique_name()[1:].replace(".", "_")
    handle = f"/org/freedesktop/portal/desktop/request/{sender}/{token}"
    loop = GLib.MainLoop()
    found = {"paths": None}

    def answered(_conn, _sender, _path, _iface, _name, params):
        code, results = params.unpack()
        uris = results.get("uris", []) if code == 0 else []
        found["paths"] = [urllib.parse.unquote(urllib.parse.urlparse(u).path)
                          for u in uris if str(u).startswith("file://")]
        loop.quit()

    # Listening on the request's path before asking, so the answer is heard.
    bus.signal_subscribe("org.freedesktop.portal.Desktop", "org.freedesktop.portal.Request",
                         "Response", handle, None, Gio.DBusSignalFlags.NONE, answered)
    try:
        bus.call_sync("org.freedesktop.portal.Desktop", "/org/freedesktop/portal/desktop",
                      "org.freedesktop.portal.FileChooser", "OpenFile",
                      GLib.Variant("(ssa{sv})", ("", title, {
                          "handle_token": GLib.Variant("s", token),
                          "multiple": GLib.Variant("b", True)})),
                      GLib.VariantType("(o)"), Gio.DBusCallFlags.NONE, -1, None)
    except GLib.Error:
        return None
    loop.run()
    return found["paths"] or []


def cmd_pick_files(args):
    """Ask for files to attach; prints one path per line.

    The desktop portal's dialog, which every Omarchy has; zenity where there
    is no portal. Exit 3, with a reason, when there is neither -- before,
    Attach did nothing at all on a machine without zenity.
    """
    title = "Attach files to this message"
    paths = _portal_pick(title)
    if paths is None and shutil.which("zenity"):
        done = subprocess.run(["zenity", "--file-selection", "--multiple",
                               "--separator=\n", f"--title={title}"],
                              capture_output=True, text=True)
        paths = [p for p in done.stdout.splitlines() if p.strip()]
    if paths is None:
        print("No file chooser: the desktop portal did not answer and zenity is "
              "not installed.", file=sys.stderr)
        sys.exit(3)
    for path in paths:
        print(path)


def cmd_seen(args):
    """Mark every inbox as looked at, up to the newest message in it.

    New mail is what arrived after this: a UID above the mark and still
    unread. UIDs only grow within a folder, so an old message marked unread
    again stays below the mark and is not new.
    """
    conn = store.connect()
    marked = {}
    for account in config.accounts():
        if not account["enabled"]:
            continue
        uid = store.newest_uid(conn, account["id"])
        store.set_state(conn, _seen_key(account["id"]), uid)
        marked[account["id"]] = uid
    emit({"ok": True, "marked": marked}, lambda d: "Marked as seen.")


def cmd_status(args):
    conn = store.connect()
    counts = store.unread_counts(conn)
    accounts = []
    total = 0
    fresh_total = 0
    for account in config.accounts():
        if not account["enabled"]:
            continue
        folders = counts.get(account["id"], {})
        inbox_unread = folders.get("INBOX", 0)
        total += inbox_unread
        # An account with no mark yet has seen what it holds: installing the
        # client is not an arrival of ten thousand messages.
        mark = store.get_state(conn, _seen_key(account["id"]))
        if mark is None:
            mark = store.newest_uid(conn, account["id"])
            if mark:
                store.set_state(conn, _seen_key(account["id"]), mark)
        fresh = store.unread_above(conn, account["id"], int(mark or 0))
        fresh_total += fresh
        accounts.append({
            "id": account["id"],
            "email": account["email"],
            "name": account["name"],
            "provider": account["provider"],
            "unread": inbox_unread,
            "fresh": fresh,
            "authorized": bool(account.get("demo")
                               or keyring.get_secret(account["id"], "refresh_token")
                               or keyring.get_secret(account["id"], "password")),
            "demo": bool(account.get("demo")),
        })
    latest = []
    for account in accounts:
        latest.extend(store.list_messages(conn, account["id"], folder="INBOX",
                                          limit=args.limit, unread_only=args.unread))
    latest.sort(key=lambda m: m["date"], reverse=True)
    emit({"ok": True, "unread": total, "fresh": fresh_total, "accounts": accounts,
          "messages": latest[:args.limit],
          "lastSync": int(store.get_state(conn, "last_sync", 0) or 0),
          "configured": bool(accounts)},
         lambda d: f"{d['unread']} unread across {len(d['accounts'])} account(s)")


def _die_with_parent():
    """Ask the kernel to end this process when its parent goes.

    `watch` holds an IMAP connection open for as long as it runs; one left
    behind by a shell that crashed would hold it for good, next to the one
    the new shell starts.
    """
    try:
        import ctypes
        import signal
        libc = ctypes.CDLL(None, use_errno=True)
        PR_SET_PDEATHSIG = 1
        libc.prctl(PR_SET_PDEATHSIG, signal.SIGTERM, 0, 0, 0)
        if os.getppid() == 1:   # the parent was already gone
            sys.exit(0)
    except (OSError, AttributeError):
        pass


def cmd_watch(args):
    """Long-lived IDLE loop; prints one JSON line per event."""
    _die_with_parent()
    account = config.account(args.account)
    conn = store.connect()
    folder = args.folder or "INBOX"
    backoff = 5
    while True:
        try:
            with mailbox.Session(account) as session:
                summary = mailbox.sync_folder(session, conn, folder, limit=args.limit)
                emit_event({"event": "sync", **summary})
                _prefetch_bodies(session, conn, account, folder, WATCH_PREFETCH_COUNT)
                backoff = 5
                while True:
                    session.select(folder, readonly=False)
                    events = session.idle(args.interval)
                    if events:
                        summary = mailbox.sync_folder(session, conn, folder,
                                                      limit=args.limit)
                        emit_event({"event": "sync", **summary})
                        if summary["added"]:
                            _prefetch_bodies(session, conn, account, folder, WATCH_PREFETCH_COUNT)
        except KeyboardInterrupt:
            return
        except Exception as exc:  # keep watching across network hiccups
            emit_event({"event": "error", "error": str(exc)})
            time.sleep(backoff)
            backoff = min(backoff * 2, 300)


def cmd_trust_cert(args):
    """Pin the certificate a server on this machine presents.

    Proton Mail Bridge signs its own certificate, so the ordinary check can
    never pass. Its servers run on this machine, where nothing between Olook
    and them can swap the certificate, so what they present is what Bridge
    made -- provided the user sees the fingerprint first and says yes. Without
    --fingerprint this only shows it; with it, exactly that certificate is
    pinned, so what was shown is what gets trusted even if the server changed
    in between. A remote server is refused: there the certificate on the wire
    is exactly what cannot be taken on trust, so it takes the file
    (olook set --tls-cert).
    """
    account = config.account(args.account)
    servers = [("imap", account["imap"]), ("smtp", account["smtp"])]
    for kind, settings in servers:
        if not config.is_loopback(settings.get("host")):
            raise CliError(
                f"{settings.get('host')} is not on this machine, so the certificate it "
                "presents cannot be taken on trust. Pin the server's certificate file "
                f"instead: olook set {account['id']} --tls-cert /path/to/cert.pem")
    seen = {}
    for kind, settings in servers:
        try:
            seen[kind] = tls.presented(settings["host"], int(settings["port"]), kind,
                                       bool(settings.get("ssl")),
                                       settings.get("starttls", True) is not False)
        except (OSError, ValueError, imaplib.IMAP4.error, smtplib.SMTPException) as exc:
            raise CliError(f"Cannot reach {kind.upper()} at {settings['host']}:"
                             f"{settings['port']} — {exc}. Is Bridge running?")
    if seen["imap"] != seen["smtp"]:
        raise CliError("IMAP and SMTP present different certificates, so there is no "
                         "one certificate to pin. Pin Bridge's exported file instead: "
                         f"olook set {account['id']} --tls-cert /path/to/cert.pem")
    pin = seen["imap"]
    result = {"ok": True, "account": account["id"], "fingerprint": pin,
              "pretty": tls.pretty(pin), "pinned": False}
    wanted = str(args.fingerprint or "").replace(":", "").strip().lower()
    if not wanted and sys.stdin.isatty() and sys.stdout.isatty() and not JSON_OUT:
        print(f"{account['imap']['host']} presents a certificate with SHA-256 "
              f"fingerprint\n  {tls.pretty(pin)}")
        if input("Trust exactly this certificate for this account? [y/N] ").strip().lower() \
                in ("y", "yes"):
            wanted = pin
    if wanted:
        if wanted != pin:
            raise CliError("The server now presents a different certificate from the "
                             "one you were shown; nothing was pinned.")
        account["tlsPin"] = pin
        config.upsert(account)
        result["pinned"] = True
    emit(result, lambda d: (f"Pinned {d['pretty']} for {d['account']}." if d["pinned"]
                            else f"Presented: {d['pretty']}\nNot pinned. Run again with "
                                 f"--fingerprint {d['fingerprint']} to trust it."))


def cmd_test(args):
    """Verify IMAP and SMTP both accept the stored credentials."""
    account = config.account(args.account)
    if account.get("demo"):
        emit({"ok": True, "account": account["id"],
              "imap": "skipped — demo account has no server",
              "smtp": "skipped — demo account has no server"},
             lambda d: "Demo account: nothing to connect to.")
        return
    result = {"ok": True, "account": account["id"], "imap": "", "smtp": ""}

    def unverified(exc):
        # Refused only because the server signs its own certificate, and the
        # servers are on this machine: Settings can offer trust-cert.
        cause = exc.__cause__ if exc.__cause__ is not None else exc
        return isinstance(cause, ssl.SSLCertVerificationError) and all(
            config.is_loopback(account[kind].get("host")) for kind in ("imap", "smtp"))
    try:
        with mailbox.Session(account) as session:
            info = session.status("INBOX")
            result["imap"] = f"ok — INBOX has {info['total']} messages, {info['unseen']} unread"
    except Exception as exc:
        result["ok"] = False
        result["imap"] = f"failed — {exc}"
        if unverified(exc):
            result["canTrustCertificate"] = True
    try:
        # The same connection sending opens: encryption required, a pinned
        # certificate checked. The test used to build its own, without either.
        server = send.smtp_connect(account, timeout=20)
        username = account.get("username") or account["email"]
        if account["auth"] == "oauth2":
            send._smtp_xoauth2(server, username, oauth.access_token(account))
        else:
            server.login(username, keyring.get_secret(account["id"], "password") or "")
        server.quit()
        result["smtp"] = "ok — authenticated"
    except Exception as exc:
        # An administrator switching SMTP off for the whole tenant is not a
        # broken account: Graph still sends, and that is what sending does.
        # Reporting it as a failure sent the last reader looking for a
        # password problem that does not exist.
        if send._smtp_switched_off(exc) and graph.supports(account):
            result["smtp"] = ("blocked by the provider — SMTP is switched off "
                              "for this tenant, so mail goes out through Graph "
                              "instead")
            result["sendVia"] = "graph"
        else:
            result["ok"] = False
            result["smtp"] = f"failed — {exc}"
            if unverified(exc):
                result["canTrustCertificate"] = True
    emit(result, lambda d: f"IMAP: {d['imap']}\nSMTP: {d['smtp']}")


DEMO_HTML = """<html><body style="font-family:sans-serif">
<h2>Omarchy 4.0 is out</h2>
<p>Quickshell now hosts the <b>bar</b>, notifications, and every panel in one
process. Highlights of this release:</p>
<ul>
  <li>One shell process instead of five</li>
  <li>A plugin registry with <i>hot reload</i></li>
  <li>Lua dispatchers for Hyprland</li>
</ul>
<blockquote>Upgrading is a single <code>omarchy update</code>.</blockquote>
<table border="1" cellpadding="6">
  <tr><th>Component</th><th>Status</th></tr>
  <tr><td>Bar</td><td>Rewritten</td></tr>
  <tr><td>Notifications</td><td>Rewritten</td></tr>
</table>
<p><a href="https://omarchy.org/release-notes">Read the release notes</a></p>
<img src="https://tracking.example.com/open.gif?id=42" width="1" height="1" alt="">
</body></html>"""


def cmd_demo(args):
    """Seed the cache with sample mail so the UI can be driven without a server.

    Two accounts, because that is the shape most people are in — a personal
    address and a work one — and the folder tree only makes sense with both.
    """
    conn = store.connect()
    account_id = "demo"
    work_id = "demo-work"
    if args.clear:
        for target in (account_id, work_id):
            store.purge_account(conn, target)
            config.remove(target)
        emit({"ok": True, "cleared": True}, lambda d: "Demo data cleared.")
        return

    config.upsert({
        "id": account_id, "email": "you@gmail.com", "name": "Personal",
        "provider": "demo", "auth": "none", "demo": True,
        "imap": {"host": ""}, "smtp": {"host": ""},
    })
    config.upsert({
        "id": work_id, "email": "you@company.com", "name": "Work",
        "provider": "demo", "auth": "none", "demo": True,
        "imap": {"host": ""}, "smtp": {"host": ""},
    })

    now = int(time.time())
    samples = [
        ("Ada Lovelace", "ada@analytical.engine", "Notes on the Analytical Engine",
         "The engine can arrange and combine numerical quantities as if they were letters.", 0, 0),
        ("Omarchy", "hello@omarchy.org", "Omarchy 4.0 is out",
         "Quickshell now hosts the bar, notifications, and every panel in one process.", 1, 0),
        ("Finance", "billing@example.com", "Your invoice for August",
         "Attached is the invoice for August. No action needed if already paid.", 3, 1),
        ("Kim de Vries", "kim@studio.nl", "Re: Friday's review",
         "Works for me — let's do 14:00 and keep it to half an hour.", 8, 0),
        ("GitHub", "noreply@github.com", "[omarchy/omarchy] New release 4.0.2",
         "A new release is available with fixes to the shell plugin registry.", 26, 0),
    ]
    rows = []
    for index, (name, address, subject, preview, hours, attachments) in enumerate(samples):
        rows.append({
            "account": account_id, "folder": "INBOX", "uid": 1000 + index,
            "message_id": f"<demo-{index}@omarchy>", "subject": subject,
            "from_name": name, "from_addr": address,
            "to_addrs": ["you@gmail.com"], "cc_addrs": [],
            "date": now - hours * 3600, "size": 4096 + index * 900,
            "seen": index > 1, "flagged": index == 3, "answered": False,
            "draft": False, "attachments": attachments, "preview": preview,
        })
    store.upsert_messages(conn, rows)
    for row in rows:
        # One HTML message, so the reading pane's formatted view and its
        # remote-image blocking have something to show.
        html_body = DEMO_HTML if row["uid"] == 1001 else ""
        store.save_body(conn, account_id, "INBOX", row["uid"],
                        htmltext.to_text(html_body) if html_body
                        else row["preview"] + "\n\n-- \nSent from Olook",
                        html_body,
                        [], {"From": f"{row['from_name']} <{row['from_addr']}>",
                             "Subject": row["subject"], "To": "you@gmail.com"})
    store.save_folders(conn, account_id, [
        {"name": "INBOX", "special": "inbox", "total": len(rows), "unseen": 2},
        {"name": "Archive", "special": "archive", "total": 128, "unseen": 0},
        {"name": "Sent", "special": "sent", "total": 64, "unseen": 0},
        {"name": "Drafts", "special": "drafts", "total": 2, "unseen": 0},
        {"name": "Deleted Items", "special": "trash", "total": 9, "unseen": 0},
        {"name": "Junk Email", "special": "junk", "total": 4, "unseen": 1},
    ])
    work_samples = [
        ("Priya Raman", "priya@company.com", "Q3 roadmap review",
         "Sending the deck ahead of Thursday so you can comment in advance.", 2, 1),
        ("IT Service Desk", "it@company.com", "Scheduled maintenance this weekend",
         "Mailboxes stay online; the VPN gateway restarts at 02:00 Saturday.", 5, 0),
        ("Tom Verhoeven", "tom@company.com", "Re: contract renewal",
         "Legal signed off. I'll forward the countersigned copy tomorrow.", 20, 0),
    ]
    work_rows = []
    for index, (name, address, subject, preview, hours, attachments) in enumerate(work_samples):
        work_rows.append({
            "account": work_id, "folder": "INBOX", "uid": 2000 + index,
            "message_id": f"<demo-work-{index}@omarchy>", "subject": subject,
            "from_name": name, "from_addr": address,
            "to_addrs": ["you@company.com"], "cc_addrs": [],
            "date": now - hours * 3600, "size": 7000 + index * 1200,
            "seen": index > 0, "flagged": False, "answered": index == 2,
            "draft": False, "attachments": attachments, "preview": preview,
        })
    store.upsert_messages(conn, work_rows)
    for row in work_rows:
        store.save_body(conn, work_id, "INBOX", row["uid"],
                        row["preview"] + "\n\n-- \nSent from Olook", "",
                        [], {"From": f"{row['from_name']} <{row['from_addr']}>",
                             "Subject": row["subject"], "To": "you@company.com"})
    store.save_folders(conn, work_id, [
        {"name": "INBOX", "special": "inbox", "total": len(work_rows), "unseen": 1},
        {"name": "Archive", "special": "archive", "total": 412, "unseen": 0},
        {"name": "Sent Items", "special": "sent", "total": 233, "unseen": 0},
        {"name": "Drafts", "special": "drafts", "total": 1, "unseen": 0},
        {"name": "Deleted Items", "special": "trash", "total": 27, "unseen": 0},
        {"name": "Junk Email", "special": "junk", "total": 6, "unseen": 0},
        {"name": "Projects", "special": "", "total": 88, "unseen": 0},
    ])

    store.set_state(conn, "last_sync", now)
    total = len(rows) + len(work_rows)
    emit({"ok": True, "seeded": total},
         lambda d: f"Seeded {d['seeded']} demo messages across two accounts.")


# ---------------------------------------------------------------------- setup

def cmd_setup(args):
    from .wizard import run_setup
    run_setup(args)


# ---------------------------------------------------------------------- parser

def build_parser():
    parser = argparse.ArgumentParser(
        prog="olook",
        description="Mail engine for the Omarchy Quickshell mail client.")
    parser.add_argument("--json", action="store_true", help="always print JSON")
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("accounts", help="list configured accounts")
    p.set_defaults(func=cmd_accounts)

    p = sub.add_parser("discover", help="show autodetected server settings")
    p.add_argument("email")
    p.add_argument("--offline", action="store_true")
    p.set_defaults(func=cmd_discover)

    p = sub.add_parser("add", help="add an account")
    p.add_argument("email")
    p.add_argument("--id"), p.add_argument("--name"), p.add_argument("--username")
    p.add_argument("--auth", choices=["password", "oauth2"])
    p.add_argument("--imap-host"), p.add_argument("--imap-port", type=int)
    p.add_argument("--smtp-host"), p.add_argument("--smtp-port", type=int)
    p.add_argument("--tenant", help="Microsoft tenant id (default: common)")
    p.add_argument("--client-id", help="your own OAuth client id")
    p.add_argument("--password-stdin", action="store_true")
    p.add_argument("--offline", action="store_true")
    p.set_defaults(func=cmd_add)

    p = sub.add_parser("auth", help="authorize an account (OAuth or password)")
    p.add_argument("account", nargs="?")
    p.add_argument("--flow", choices=["device", "loopback"])
    p.add_argument("--password-stdin", action="store_true")
    p.add_argument("--stream", action="store_true", help="emit JSON events per line")
    p.add_argument("--no-browser", action="store_true")
    p.add_argument("--no-extras", action="store_true",
                   help="sign in for mail only, not contacts and the calendar")
    p.set_defaults(func=cmd_auth)

    p = sub.add_parser("order", help="change the order things are shown in")
    p.add_argument("--accounts", default="",
                   help="account ids, in the order you want them")
    p.add_argument("--account", help="whose folders to reorder")
    p.add_argument("--folders",
                   help="folder names, in the order you want them")
    p.set_defaults(func=cmd_order)

    p = sub.add_parser("remove", help="remove an account and its cache")
    p.add_argument("account")
    p.set_defaults(func=cmd_remove)

    p = sub.add_parser("set", help="change settings on an existing account")
    p.add_argument("account")
    p.add_argument("--name"), p.add_argument("--username")
    p.add_argument("--client-id", help="your own OAuth application")
    # Secrets come on stdin, never as arguments: anything on the command line
    # is readable by every process on the machine through /proc.
    p.add_argument("--client-secret-stdin", action="store_true",
                   help="read your application's client secret from stdin")
    p.add_argument("--contacts-client-id",
                   help="an OAuth application of your own, for contacts only")
    p.add_argument("--contacts-client-secret-stdin", action="store_true",
                   help="read the contacts application's secret from stdin")
    p.add_argument("--contacts-scopes",
                   help="what your application may do: contacts, "
                        "contacts.readonly, calendar, calendar.readonly")
    p.add_argument("--signature")
    p.add_argument("--signature-stdin", action="store_true",
                   help="read the signature from stdin")
    p.add_argument("--enable", dest="enabled", action="store_true", default=None,
                   help="include this account when syncing")
    p.add_argument("--disable", dest="enabled", action="store_false",
                   help="leave this account out of syncs")
    p.add_argument("--imap-host"), p.add_argument("--imap-port", type=int)
    p.add_argument("--smtp-host"), p.add_argument("--smtp-port", type=int)
    p.add_argument("--tls-cert", metavar="PEM",
                   help="accept this server certificate, and only it (for a server "
                        "that signs its own, like Proton Mail Bridge)")
    p.add_argument("--forget-tls-cert", action="store_true",
                   help="go back to checking the certificate the ordinary way")
    p.add_argument("--legacy-ciphers", dest="legacy_ciphers", action="store_true",
                   default=None,
                   help="also allow older TLS ciphers without forward secrecy, for a "
                        "server that offers nothing else (the certificate is still checked)")
    p.add_argument("--no-legacy-ciphers", dest="legacy_ciphers", action="store_false",
                   help="back to Olook's default ciphers")
    p.set_defaults(func=cmd_set)

    p = sub.add_parser("trust-cert",
                       help="pin the certificate a server on this machine presents "
                            "(Proton Mail Bridge)")
    p.add_argument("account")
    p.add_argument("--fingerprint",
                   help="pin only if the server presents this SHA-256 fingerprint")
    p.set_defaults(func=cmd_trust_cert)

    p = sub.add_parser("notify", help="show a notification read from stdin as JSON "
                                      "(summary, body, app, icon); prints the action "
                                      "when clicked")
    p.add_argument("--wait", type=int, default=600,
                   help="seconds to wait for a click (default 600)")
    p.set_defaults(func=cmd_notify)

    p = sub.add_parser("pick-files", help="ask for files to attach; one path per line")
    p.set_defaults(func=cmd_pick_files)

    p = sub.add_parser("test", help="check IMAP and SMTP credentials")
    p.add_argument("account", nargs="?")
    p.set_defaults(func=cmd_test)

    p = sub.add_parser("folders", help="list folders")
    p.add_argument("--account"), p.add_argument("--refresh", action="store_true")
    p.set_defaults(func=cmd_folders)

    p = sub.add_parser("sync", help="fetch new mail into the local cache")
    p.add_argument("--account"), p.add_argument("--folder", default="INBOX")
    p.add_argument("--limit", type=int, default=200)
    p.add_argument("--full", action="store_true", help="re-fetch the whole window")
    p.set_defaults(func=cmd_sync)

    p = sub.add_parser("list", help="list cached messages")
    p.add_argument("--account"), p.add_argument("--folder", default="INBOX")
    p.add_argument("--limit", type=int, default=50)
    p.add_argument("--offset", type=int, default=0)
    p.add_argument("--unread", action="store_true")
    p.add_argument("--flagged", action="store_true")
    p.add_argument("--query", default="")
    p.add_argument("--all-accounts", action="store_true",
                   help="every account's inbox in one list")
    p.add_argument("--sort", default="date",
                   choices=["date", "sender", "subject", "size", "unread"])
    p.add_argument("--conversations", action="store_true",
                   help="one row per conversation, newest of each")
    p.set_defaults(func=cmd_list)

    p = sub.add_parser("folder-kind", help="show or hide a folder in the tree")
    p.add_argument("--account")
    p.add_argument("--folder", required=True)
    p.add_argument("--kind", required=True, choices=("mail", "other", "auto"))
    p.set_defaults(func=cmd_folder_kind)

    p = sub.add_parser("mailto", help="open a compose window for a mailto: link")
    p.add_argument("uri")
    p.add_argument("--print", action="store_true",
                   help="show the draft it would open, and open nothing")
    p.set_defaults(func=cmd_mailto)

    p = sub.add_parser("finish-setup",
                       help="link the command, build the HTML renderer, handle mailto:")
    p.add_argument("--check", action="store_true", help="only report")
    p.add_argument("--remove", action="store_true", help="undo it")
    p.add_argument("--text", action="store_true", help="plain text, for install.sh")
    p.set_defaults(func=cmd_finish_setup)

    p = sub.add_parser("seen", help="mark every inbox as looked at, for the new-mail dot")
    p.set_defaults(func=cmd_seen)

    p = sub.add_parser("outbox", help="messages waiting for a connection or a time")
    p.add_argument("--flush", action="store_true", help="send whatever is due now")
    p.add_argument("--cancel", metavar="PATH",
                   help="take a waiting message back into Drafts")
    p.set_defaults(func=cmd_outbox)

    p = sub.add_parser("markdown", help="render markdown from stdin to HTML")
    p.set_defaults(func=cmd_markdown)

    p = sub.add_parser("contacts-auth",
                       help="let your contacts application read the address book")
    p.add_argument("--account")
    p.add_argument("--flow", choices=["loopback", "device"], default="")
    p.add_argument("--stream", action="store_true",
                   help="emit JSON events per line")
    p.add_argument("--no-browser", action="store_true")
    p.add_argument("--read-only", action="store_true",
                   help="ask only for permissions that read, "
                        "which a tenant may allow without an "
                        "administrator approving the app")
    p.set_defaults(func=cmd_contacts_auth)

    p = sub.add_parser("contacts", help="people from your cached mail")
    p.add_argument("--account")
    p.add_argument("--query", default="")
    p.add_argument("--limit", type=int, default=500)
    p.add_argument("--sync", action="store_true",
                   help="fetch the account's address book first")
    p.set_defaults(func=cmd_contacts)

    p = sub.add_parser("event-add", help="put a new appointment in a calendar")
    p.add_argument("--account")
    p.add_argument("--calendar", default="", help="calendar id; the first writable one if left out")
    p.add_argument("--title", required=True)
    p.add_argument("--start", required=True, help="YYYY-MM-DDTHH:MM, or YYYY-MM-DD with --all-day")
    p.add_argument("--end", default="", help="defaults to an hour, or a day with --all-day")
    p.add_argument("--all-day", action="store_true")
    p.add_argument("--location", default="")
    p.add_argument("--description", default="")
    p.set_defaults(func=cmd_event_add)

    p = sub.add_parser("event-edit", help="change an appointment")
    p.add_argument("--account")
    p.add_argument("--uid", required=True)
    p.add_argument("--title", default=None)
    p.add_argument("--start", default="")
    p.add_argument("--end", default="")
    p.add_argument("--all-day", dest="all_day", action="store_true", default=None)
    p.add_argument("--timed", dest="all_day", action="store_false")
    p.add_argument("--location", default=None)
    p.add_argument("--description", default=None)
    p.set_defaults(func=cmd_event_edit)

    p = sub.add_parser("event-remove", help="delete an appointment")
    p.add_argument("--account")
    p.add_argument("--uid", required=True)
    p.set_defaults(func=cmd_event_remove)

    p = sub.add_parser("calendar-add",
                       help="show a calendar kept in an .ics file or behind a link")
    p.add_argument("--name", default="", help="what to call it")
    p.add_argument("--file", default="", help="path to an .ics file")
    p.add_argument("--url", default="", help="an https:// or webcal:// link")
    p.add_argument("--colour", default="", help="#rrggbb")
    p.set_defaults(func=cmd_calendar_add)

    p = sub.add_parser("calendar-forget", help="stop showing one of those")
    p.add_argument("id")
    p.set_defaults(func=cmd_calendar_forget)

    p = sub.add_parser("calendar-server-add",
                       help="add a CalDAV server (Nextcloud, Fastmail, iCloud...)")
    p.add_argument("--name", default="")
    p.add_argument("--url", required=True)
    p.add_argument("--username", required=True)
    # The password comes on stdin only; see --client-secret-stdin.
    p.set_defaults(func=cmd_calendar_server_add)

    p = sub.add_parser("calendar-server-forget", help="remove a CalDAV server")
    p.add_argument("id")
    p.set_defaults(func=cmd_calendar_server_forget)

    p = sub.add_parser("calendar-auth",
                       help="let the client read this account's calendar")
    p.add_argument("--account")
    p.add_argument("--flow", choices=["loopback", "device"], default="")
    p.add_argument("--stream", action="store_true",
                   help="emit JSON events per line")
    p.add_argument("--no-browser", action="store_true")
    p.add_argument("--read-only", action="store_true",
                   help="ask only for permissions that read, "
                        "which a tenant may allow without an "
                        "administrator approving the app")
    p.set_defaults(func=cmd_calendar_auth)

    p = sub.add_parser("calendars", help="the calendars on your accounts")
    p.add_argument("--account")
    p.add_argument("--sync", action="store_true", help="ask the accounts again")
    p.add_argument("--hide", action="append", help="stop showing one calendar")
    p.add_argument("--show", action="append", help="show it again")
    p.set_defaults(func=cmd_calendars)

    p = sub.add_parser("calendar", help="what is on the calendar")
    p.add_argument("--account")
    p.add_argument("--sync", action="store_true", help="fetch the range first")
    p.add_argument("--start", default="", help="YYYY-MM-DD, default a week ago")
    p.add_argument("--end", default="", help="YYYY-MM-DD, default six weeks out")
    p.add_argument("--max-events", type=int, default=0,
                   help="answer with at most this many appointments")
    p.add_argument("--brief", action="store_true",
                   help="cut long text fields, for the bar's calendar")
    p.set_defaults(func=cmd_calendar)

    p = sub.add_parser("contact-save",
                       help="add a contact, or change one already in the book")
    p.add_argument("--account")
    p.add_argument("--resource", default="",
                   help="the contact to change; left out, a new one is added")
    p.add_argument("--etag", default="",
                   help="the copy being edited; taken from the cache if absent")
    p.add_argument("--name")
    p.add_argument("--email", action="append",
                   help="repeat for more than one address")
    p.add_argument("--phone", action="append",
                   help="repeat for more than one number")
    p.add_argument("--organisation")
    p.set_defaults(func=cmd_contact_save)

    p = sub.add_parser("contact-remove", help="delete a contact from the book")
    p.add_argument("--account")
    p.add_argument("--resource", required=True)
    p.set_defaults(func=cmd_contact_remove)

    p = sub.add_parser("body", help="fetch one message body")
    p.add_argument("--account"), p.add_argument("--folder", default="INBOX")
    p.add_argument("--uid", type=int, required=True)
    p.add_argument("--refresh", action="store_true")
    p.add_argument("--mark-read", action="store_true")
    p.add_argument("--defer-cached-mark-read", action="store_true",
                   help="return a cached body immediately and report a pending mark-read")
    p.add_argument("--remote-images", action="store_true",
                   help="keep the images the message points at over the network")
    p.set_defaults(func=cmd_body)

    p = sub.add_parser("attachment", help="save an attachment to disk")
    p.add_argument("--account"), p.add_argument("--folder", default="INBOX")
    p.add_argument("--uid", type=int, required=True)
    p.add_argument("--index", type=int, required=True)
    p.add_argument("--dest"), p.add_argument("--open", action="store_true")
    p.set_defaults(func=cmd_attachment)

    p = sub.add_parser("flag", help="set or clear a flag")
    p.add_argument("--account"), p.add_argument("--folder", default="INBOX")
    p.add_argument("--uid", nargs="+", required=True)
    p.add_argument("--set", required=True,
                   choices=["seen", "unseen", "flagged", "unflagged", "answered"])
    p.set_defaults(func=cmd_flag)

    p = sub.add_parser("move", help="move messages to another folder")
    p.add_argument("--account"), p.add_argument("--folder", default="INBOX")
    p.add_argument("--uid", nargs="+", required=True)
    p.add_argument("--to", required=True, help="folder name or role (archive/junk/…)")
    p.set_defaults(func=cmd_move)

    p = sub.add_parser("images", help="when pictures may load by themselves")
    p.add_argument("policy", nargs="?", default="",
                   help="verified | trusted | never")
    p.set_defaults(func=cmd_images)

    p = sub.add_parser("compose-format",
                       help="what new messages are written in")
    p.add_argument("format", nargs="?", default="", help="plain | markdown | html")
    p.set_defaults(func=cmd_compose_format)

    p = sub.add_parser("body-view",
                       help="whether message bodies open formatted or plain")
    p.add_argument("view", nargs="?", default="",
                   help="formatted | plain")
    p.set_defaults(func=cmd_body_view)

    p = sub.add_parser("trust", help="senders whose images load by themselves")
    p.add_argument("action", choices=["list", "add", "remove"])
    p.add_argument("address", nargs="?", default="")
    p.set_defaults(func=cmd_trust)

    p = sub.add_parser("rule", help="what to do with mail as it arrives")
    p.add_argument("action", choices=["list", "add", "remove"])
    p.add_argument("--index", type=int, help="which rule, for remove")
    p.add_argument("--from", dest="sender", help="match the sender")
    p.add_argument("--to", help="match a recipient")
    p.add_argument("--subject", help="match the subject")
    p.add_argument("--move", help="move it to this folder or role")
    p.add_argument("--category", help="put this category on it")
    p.add_argument("--read", action="store_true", help="mark it read")
    p.set_defaults(func=cmd_rule)

    p = sub.add_parser("category", help="add or remove a category (IMAP keyword)")
    p.add_argument("--account"), p.add_argument("--folder", default="INBOX")
    p.add_argument("--uid", nargs="+", required=True)
    p.add_argument("--name", required=True)
    p.add_argument("--remove", action="store_true")
    p.set_defaults(func=cmd_category)

    p = sub.add_parser("unmove", help="put moved messages back, by Message-ID")
    p.add_argument("--account")
    p.add_argument("--folder", required=True, help="where they are now")
    p.add_argument("--to", required=True, help="where they should go back to")
    p.add_argument("--message-id", nargs="+", required=True)
    p.set_defaults(func=cmd_unmove)

    p = sub.add_parser("delete", help="move messages to trash (or purge)")
    p.add_argument("--account"), p.add_argument("--folder", default="INBOX")
    p.add_argument("--uid", nargs="+", required=True)
    p.add_argument("--purge", action="store_true")
    p.set_defaults(func=cmd_delete)

    p = sub.add_parser("search", help="search cached mail, or the server")
    p.add_argument("--account"), p.add_argument("--folder", default="INBOX")
    p.add_argument("--query", required=True)
    p.add_argument("--limit", type=int, default=50)
    p.add_argument("--server", action="store_true")
    p.set_defaults(func=cmd_search)

    p = sub.add_parser("send", help="send a JSON draft")
    p.add_argument("--account")
    p.add_argument("--draft", default="-", help="draft JSON file, or - for stdin")
    p.add_argument("--no-save", action="store_true", help="skip the Sent copy")
    p.add_argument("--queue", action="store_true",
                   help="keep it in the outbox if the server cannot be reached")
    p.add_argument("--at", help="send later: YYYY-MM-DDTHH:MM, or epoch seconds")
    p.set_defaults(func=cmd_send)

    p = sub.add_parser("draft-save", help="store a JSON draft in Drafts")
    p.add_argument("--account")
    p.add_argument("--replace", type=int, default=0,
                   help="uid of the earlier copy this one supersedes")
    p.set_defaults(func=cmd_draft_save)

    p = sub.add_parser("draft-discard", help="remove a stored draft")
    p.add_argument("--account")
    p.add_argument("--uid", type=int, required=True)
    p.set_defaults(func=cmd_draft_discard)

    p = sub.add_parser("draft", help="build a reply or forward draft")
    p.add_argument("--account"), p.add_argument("--folder", default="INBOX")
    p.add_argument("--uid", type=int, required=True)
    p.add_argument("--kind", choices=["reply", "reply-all", "forward"], default="reply")
    p.set_defaults(func=cmd_draft)

    p = sub.add_parser("status", help="unread counts and recent mail")
    p.add_argument("--limit", type=int, default=10)
    p.add_argument("--unread", action="store_true")
    p.set_defaults(func=cmd_status)

    p = sub.add_parser("watch", help="IDLE and print events as mail arrives")
    p.add_argument("--account"), p.add_argument("--folder", default="INBOX")
    p.add_argument("--limit", type=int, default=200)
    p.add_argument("--interval", type=int, default=1500)
    p.set_defaults(func=cmd_watch)

    p = sub.add_parser("demo", help="seed sample mail for trying the UI")
    p.add_argument("--clear", action="store_true")
    p.set_defaults(func=cmd_demo)

    p = sub.add_parser("setup", help="interactive account setup")
    p.add_argument("--email"), p.add_argument("--name")
    p.set_defaults(func=cmd_setup)
    return parser


def _value_options(parser):
    """Every --option, in any command, that takes a value."""
    found = set()
    for action in parser._actions:
        if isinstance(action, argparse._SubParsersAction):
            for sub in action.choices.values():
                found |= _value_options(sub)
        elif action.nargs != 0 and action.option_strings:
            found.update(o for o in action.option_strings if o.startswith("--"))
    return found


def _glue(argv, value_options):
    """Join `--folder -x` into `--folder=-x`.

    Folder names, search text and appointment UIDs come from other people,
    and argparse takes a value that starts with a dash for an option: the
    command then fails, so that folder could not be opened or that
    appointment changed. Attached with "=" it is only ever a value.
    """
    out = []
    items = list(argv)
    i = 0
    while i < len(items):
        token = items[i]
        if token in value_options and i + 1 < len(items) \
                and str(items[i + 1]).startswith("-"):
            out.append(f"{token}={items[i + 1]}")
            i += 2
            continue
        out.append(token)
        i += 1
    return out


def main(argv=None):
    global JSON_OUT
    parser = build_parser()
    argv = sys.argv[1:] if argv is None else argv
    # The window's way in: the arguments as a JSON array on stdin's first
    # line, the command's own input after it. What it passes -- a search, an
    # appointment's title, a contact's address -- would otherwise sit in
    # /proc/<pid>/cmdline, readable by every account on the machine.
    if argv == ["--argv-stdin"]:
        try:
            argv = json.loads(sys.stdin.readline())
        except ValueError:
            argv = None
        if not isinstance(argv, list) or not all(isinstance(a, str) for a in argv):
            fail(CliError("--argv-stdin wants a JSON array of strings on the first line"))
    args = parser.parse_args(_glue(argv, _value_options(parser)))
    JSON_OUT = bool(getattr(args, "json", False))
    os.umask(0o077)
    try:
        args.func(args)
    except (CliError, config.ConfigError, mailbox.MailError, oauth.OAuthError,
            send.SendError) as exc:
        fail(exc)
    except KeyboardInterrupt:
        sys.exit(130)
    except BrokenPipeError:
        sys.exit(0)
