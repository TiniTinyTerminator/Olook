# Changelog

## 1.2.16

- Use Omarchy 4.6's shell IPC registry for the bar panel and mail window.
- Reload plugin code when reinstalling from a checkout and preserve the
  widget's placement if it is already in the bar.
- Show cached unread messages while read status updates in the background.
  The inbox watcher prefetches up to five recent message bodies at startup
  and after new mail arrives.
- Group the Formatted / Plain text toggle in the top toolbar of both
  message readers.

## 1.2.15

**The message view**
- Resizing the reading pane or a message window fits the message again: a
  wide newsletter grows back to full size when there is room, and is scaled
  down instead of cut off when there is not. It was fitted once, when the
  message opened.
- The card is as tall as the message, also after the pane gets wider or a
  shorter message follows a longer one; it used to keep the tallest height
  it had had, leaving empty space below.
- A message opened while its window was still appearing could stay shrunk
  to 40% with a large empty card; it now waits for a real width.
- A very long message or thread scrolls inside the view instead of being cut
  off at 24,000 pixels.
- Switching messages no longer collapses the view before the next one lays
  out.

## 1.2.14

- Spectrum / Roadrunner (rr.com) accounts work: setup finds mail.twc.com,
  whose IMAP only offers older TLS ciphers without forward secrecy, and
  allows those for that account; the certificate is still checked. Any
  account can opt in with `olook set ACCOUNT --legacy-ciphers`, and a
  connection reset during the handshake now says so. (thanks @grininmonkey, #6)
- Searching the server for text with accents or other non-ASCII letters
  (café, über, 日本) failed with an encoding error; it is sent as UTF-8 now.
- Saving an attachment that is no longer in the message says so instead of
  failing with an internal error.

## 1.2.13

- Fixed: the shell could crash when a message was opened, most often from a
  notification. 1.2.12 declared the message view's private profile through
  Qt's newer WebEngineProfilePrototype, whose instance() was sometimes still
  empty when the view was built, and WebEngine crashed on the empty profile.
  Back to the WebEngineProfile that worked: off the record, no cache, no
  cookies kept. Qt logs a deprecation warning for it, which is harmless.

## 1.2.12

**Attachments**
- Clicking an attachment opens it in the app your desktop uses for that kind
  of file (a PDF viewer, an image viewer), from the main window and from a
  message in its own window. It went to the browser, or nowhere.
- The download icon on an attachment saves it to your Downloads folder, and
  says where under the attachments. Saving used to put it in a hidden cache.
- A file that would run rather than open (a .desktop file, a script, a
  program) is saved to Downloads and never opened.

**Security**
- New-mail notifications say only that mail arrived, unless you choose
  otherwise (Settings → Bar widget → Show sender and subject in
  notifications): Omarchy's notification service currently passes every
  notification's text to a short-lived process other accounts could read.
- Undo found the messages to put back with an IMAP search on Message-ID,
  which matches substrings: a message with an id like "@" could make Undo
  move others. Only an exact match is moved now, and the search text is
  quoted properly on one line.
- An attachment is never written through a file or symlink already at its
  name.

**Fixed** (thanks @jbsot17, #5)
- A binding loop in the menus logged thousands of warnings.
- "Cannot call method 'destroy' of null" after an engine process ended.
- Finish setup offered to restore a mailto: handler that no longer worked.
- The message view uses Qt 6.9's WebEngineProfilePrototype, which Qt warned
  the old profile type would be removed for. Still off the record, no cache,
  no cookies kept.
- A stale comment in argcshim.c pointed at a Hyprland file Omarchy 4 no
  longer uses.

## 1.2.11

**Security**
- Nothing the window asks of the engine is on a command line any more:
  searches, appointments being added or edited, contacts being saved, mail
  rules and account addresses were engine arguments, readable by every
  account on the machine through /proc while the engine ran. Every call now
  passes `--argv-stdin` and its arguments as a JSON line on stdin, including
  the IMAP watchers and sign-ins, which run for minutes.

## 1.2.10

- Clicking a new-mail notification opens that message in a window of its
  own, as clicking it in the bar's panel does, instead of the whole client.

## 1.2.9

- Outlook's way of choosing a format: **Settings → General → Compose
  messages in** sets what new messages, replies and mailto: links are
  written in (`olook compose-format`). In the composer, the "Write in" row
  and its dropdown are gone; the formats are buttons at the start of the
  formatting line, so it is one line instead of two.

## 1.2.8

From the Proton reports on #1:

- Starting a new message no longer replaces the previous draft. Closing a
  message saves it on the way out; when the next one was started before
  that save answered, the answer gave the new message the old draft's uid.
- Reading a message clears its unread mark everywhere it is: in All Mail,
  its folder and its labels too, not only where it was opened.
- Attach works without zenity, which Omarchy does not ship: the desktop's
  own file dialog (the XDG portal) is asked first. Before, Attach did nothing.
- All Mail leaves out what is in Trash or Spam, as Proton does by default.
- A sync no longer forgets a folder's role (Sent, Trash, All Mail) until the
  next full folder listing.
- The **Formatted** / **Plain text** toggle over a message body is
  remembered. It went back to formatted for every message, so choosing plain
  text meant choosing it again for the next one, in every window, for as long
  as the client stayed open. How you like to read mail is one decision, so it
  is now kept by the engine: `olook body-view [formatted|plain]` sets it
  outside the client too. Remote pictures stay per message, on purpose.
  (thanks @nagualcode, #4)

## 1.2.7

**Security**
- New-mail notifications no longer carry the sender and subject on a
  command line, where every account on the machine could read them through
  /proc while the notification waited for a click. `olook notify` takes the
  text on stdin and hands it to the notification server over D-Bus (with
  PyGObject, which Omarchy ships; without it, the notification only says
  which app it is from).
- An appointment opened from Olook Calendar 1.0.7 is named by its uid and
  day, and read from Olook's own cache, instead of arriving with its title,
  place and notes on the command line.

## 1.2.6

Proton Mail, from the reports on #1:

- Proton labels show on messages, in the list and above a message: a label
  is a copy of the message in Labels/<name>, so the labels whose contents
  changed are fetched along with the inbox, and only those.
- A label taken off in the webmail goes in Olook too. A sync dropped
  removed messages only above the oldest one it looked at, so the oldest of
  a short folder stayed forever; and the window fetched a folder only once
  per session, and not at all while its inbox watcher ran.
- A sent message shows in Sent: Sent is fetched again after sending.
- Conversations (View → Conversations) include the replies you sent, from
  Sent, in the conversation they answer.

## 1.2.5

- Settings → **Bar widget** and **Calendar** change the bar widgets'
  settings: how often to check for mail, notifications, the badge, and for
  Olook Calendar the clock format, agenda length and reminders. Omarchy no
  longer has a settings page for a plugin, so these were out of reach; they
  are read live from Omarchy's shell.json and saved with `omarchy bar set`.
- A summon can open a page of Settings: `{"view":"settings","section":"calendar"}`.
- Sync keeps a folder the server would not count this time instead of
  dropping it, and a server error on one account no longer ends the sync of
  the others (#1).

## 1.2.4

- Folders are shown as a tree: subfolders indented under their parent,
  for every IMAP account.
- Proton Mail's folders and labels are kept apart, under **Folders** and
  **Labels** headings, instead of mixed at the top; labels have a tag icon.
  ([#1](https://github.com/TiniTinyTerminator/Olook/issues/1))
- All Mail is called All Mail where there is also an Archive, and Archive
  moves mail into the Archive -- on Proton it could pick All Mail, where a
  moved message goes nowhere. Gmail, which has no Archive, still archives
  into All Mail.
- Starred and Important sit with the other system folders.
- `olook setup` no longer crashes at the first question with gum 2.0, and
  Settings opens it in your own terminal, not always Alacritty (thanks
  @nagualcode, #2 and #3).

## 1.2.3

- Proton Mail works: Bridge signs its own certificate, which the ordinary
  check turns down. An account can now pin one certificate -- that exact
  certificate, by its SHA-256 fingerprint, and no other. **Trust this
  certificate** in Settings (or `olook trust-cert`) shows the fingerprint
  first and is only offered for servers on this machine; any server can be
  pinned from its certificate file with `olook set ACCOUNT --tls-cert`.
  ([#1](https://github.com/TiniTinyTerminator/Olook/issues/1))
- The connection test opened its own SMTP connection, without the refusal to
  send a password unencrypted; it now uses the same connection as sending.

## 1.2.2

- Olook is in the app menu: Finish setup installs a launcher entry and an
  icon, with **New message** among its actions.
- Finish setup and uninstall only touch files that are still Olook's. The
  command link, the mailto: and app-menu entries and the icon used to be
  overwritten and deleted whatever was there; now each is fingerprinted when
  written, and a file of yours, one you edited, or a symlink is left alone and
  reported.
- `olook calendar --max-events N --brief` answers with a bounded number of
  appointments and cuts long text fields, for readers that must stay small,
  like the bar's calendar.

## 1.2.1

**Security**
- Credentials follow a redirect only to the same origin: the same host and
  port, never onto plain http. 1.2.0 kept them within "the same site", judged
  by the last two labels of the host name, which made separate tenants of a
  shared host (alice.github.io and attacker.github.io) one site and ignored a
  change of port. iCloud's hand-off between its own CalDAV hosts is the one
  named exception.
- The same looseness is gone from sender verification: a DKIM signature
  vouches for the From address only when it is from that domain or a parent
  of it, and a server Olook does not know is believed only when its verdict
  carries the IMAP server's own name -- otherwise nothing is claimed either way.
- Mail notifications are bounded: at most three wait for a click at once, the
  oldest letting go first, and each lets go after ten minutes.

## 1.2.0

**Security.** Three reviews of everything that handles mail from other
people; each finding was reproduced before it was fixed.

- Credentials no longer follow a redirect to another site. A bearer token or
  CalDAV password was sent wherever a server redirected, even onto plain http.
- "Verified sender" now means DMARC passed, or DKIM passed for the From
  address's own domain, as judged by your provider. Before, any valid
  signature counted, so mail signed by one domain could be shown as verified
  while claiming to be from another -- and its pictures loaded by themselves.
- No password or token over an unencrypted connection: a server with neither
  SSL nor STARTTLS is refused unless it runs on this machine; CalDAV must be
  https.
- Message links open only when they are http, https or mailto; the rewritten
  HTML keeps nothing that points at a file on your computer; the message view
  can no longer be navigated away from the message.
- Names, subjects and folder names can no longer be read as HTML, which let an
  `<img>` in a subject fetch a tracking pixel in the message list.
- Secrets are never command-line arguments; CLI output cannot drive the
  terminal; notifications escape what they show; invisible direction
  overrides are stripped from names and attachment names; background mail
  watchers end with the shell.

**Fixed**
- Gmail contacts sync again: Google stopped answering the address-book query,
  so cards are now listed and fetched by address.
- The message's own controls (Formatted, Show images, ...) have a line of
  their own and no longer cover the first lines of a message in a narrow pane.
- A folder, search or appointment whose name starts with "-" works.
- Replying to a message whose subject hid a line break works.

**New**
- The window can be summoned into People, Settings or a calendar view.
- SECURITY.md: how to report a vulnerability.

## 1.1.0

- Installs with `omarchy plugin add`; **Settings → General → Finish setup**
  links the `olook` command, builds the HTML renderer library and registers
  the `mailto:` handler (`olook finish-setup` from a terminal).
- `mailto:` links open a compose window, filled in from the link.
- The bar icon shows a dot when new mail arrives -- by message, so an old
  message marked unread does not count and a shell restart does not forget
  it -- or the unread count if you choose it.
- The clock-and-calendar widget moves to its own repository,
  [olook-calendar](https://github.com/TiniTinyTerminator/Olook-calendar).

## 1.0.0

The first release.

**Mail**
- Gmail, Outlook.com and Microsoft 365 over OAuth2, and any IMAP/SMTP server
  with a password; servers discovered from the address alone.
- Several accounts side by side, dragged into the order you want, with their
  folders dragged within them and any folder shown or hidden.
- Push mail over IMAP IDLE, with a notification that opens the message.
- HTML mail with remote pictures held back unless the sender is known.
- Conversations threaded on References and In-Reply-To, expanding in the list.
- Rules for arriving mail, managed in Settings.
- Plain text, Markdown or HTML, with formatting buttons and a live preview;
  drafts autosaved; send later; an outbox for mail written offline.
- Sending through Microsoft Graph when a tenant has switched SMTP off.

**Calendar**
- Day, work week, week and month views.
- Google over CalDAV, Microsoft over Graph, any CalDAV server (Nextcloud,
  Fastmail, iCloud), and `.ics` files and links with their recurrence expanded.
- Appointments added, changed and deleted; each opens in a window of its own.

**People**
- Google contacts over CardDAV and Microsoft's over Graph, added, edited and
  removed, with their pictures.

**Bar**
- `ttt.olook`: unread count and the newest mail across every account.
- `ttt.olook-calendar`: a clock that stands in for Omarchy's, laid out like
  its popup -- the date, the year's progress, a month with ISO week numbers --
  with the days you have something on marked, the coming week listed, and a
  reminder before each appointment.

What is still missing, and what cannot be built from here, is in
[docs/MISSING.md](docs/MISSING.md).
