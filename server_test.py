"""Unit tests for server.py — the MCP tools with IMAP/SMTP fully mocked.

No network: FakeIMAP stands in for imaplib.IMAP4_SSL and FakeSMTP for
smtplib.SMTP; canned responses mirror imaplib's real data shape (literals
arrive as (line, literal_bytes) tuples, `* N FETCH` framing is stripped).

Usage:
    python server_test.py
"""
import os
import re
import sys
import imaplib
from contextlib import contextmanager
sys.path.insert(0, ".")

import server
from mail_helpers import parse_label_list


# ── Canned IMAP data ───────────────────────────────────────────────────────────

LIST_LINES = [
    b'() "/" "INBOX"',
    b'(\\HasNoChildren) "/" "Sent Messages"',
    b'(\\HasNoChildren) "/" "Drafts"',
    b'(\\HasNoChildren) "/" "Junk"',
]


def build_fetch_data(entries):
    """Build imaplib-shaped FETCH data (list of bytes / (line, literal) tuples).

    imaplib strips the `* N FETCH` framing and the CRLFs, and splits each
    literal into a (line, literal_bytes) tuple — this mirrors that shape.

    entries: list of (seq, uid, flags, header_bytes, text_bytes)
    """
    data = []
    for seq, uid, flags, hdr, txt in entries:
        flags_str = " ".join(flags)
        data.append((f"{seq} (UID {uid} FLAGS ({flags_str}) BODY[HEADER] {{{len(hdr)}}}".encode(), hdr))
        data.append((f" BODY[TEXT]<0:500> {{{len(txt)}}}".encode(), txt))
        data.append(b")")
    return data


def build_fetch_data_dot(entries):
    """Like build_fetch_data, but the partial-fetch item is echoed back as
    BODY[TEXT]<0> — the shape iCloud sends for the dot syntax."""
    data = []
    for seq, uid, flags, hdr, txt in entries:
        flags_str = " ".join(flags)
        data.append((f"{seq} (UID {uid} FLAGS ({flags_str}) BODY[HEADER] {{{len(hdr)}}}".encode(), hdr))
        data.append((f" BODY[TEXT]<0> {{{len(txt)}}}".encode(), txt))
        data.append(b")")
    return data


HDR = {
    105: b"From: alice@example.com\r\nSubject: Hello\r\nDate: Mon, 01 Jun 2026 10:00:00 +0000\r\nMessage-Id: <m105@example.com>\r\n",
    106: b"From: bob@example.com\r\nSubject: World\r\nDate: Tue, 02 Jun 2026 11:00:00 +0000\r\n",
    107: b"From: carol@example.com\r\nSubject: =?UTF-8?B?Q29uZmVyZW5jZSBpbnZpdGU?=\r\nDate: Wed, 03 Jun 2026 09:00:00 +0000\r\n",
}

LIST_DATA = build_fetch_data([
    (1, 105, ["\\Seen"], HDR[105], b"Old body one."),
    (2, 106, ["\\Flagged"], HDR[106], b"Body two " * 40),  # long -> snippet truncated
    (3, 107, [], HDR[107], b"Body three"),
])

# ── read_message canned data ──────────────────────────────────────────────────
# The top-level header block, as BODY[HEADER] returns it.
TOP_HDR = (
    b"From: alice@example.com\r\n"
    b"Subject: Hello\r\n"
    b"Date: Mon, 01 Jun 2026 10:00:00 +0000\r\n"
    b"Message-Id: <m105@example.com>\r\n"
    b"MIME-Version: 1.0\r\n"
    b'Content-Type: multipart/mixed; boundary="B1"\r\n'
)
# A capped body fetch: the multipart body (part headers + content).
CAPPED_BODY = (
    b"--B1\r\n"
    b"Content-Type: text/plain; charset=us-ascii\r\n"
    b"Content-Transfer-Encoding: quoted-printable\r\n"
    b"\r\n"
    b"Hello, plain=20body.\r\n"
    b"--B1\r\n"
    b"Content-Type: text/html; charset=us-ascii\r\n"
    b"\r\n"
    b"<html><body><p>Hi <b>there</b></p></body></html>\r\n"
    b"--B1\r\n"
    b'Content-Type: application/pdf; name="report.pdf"\r\n'
    b'Content-Disposition: attachment; filename="report.pdf"\r\n'
    b"Content-Transfer-Encoding: base64\r\n"
    b"\r\n"
    b"JVBERi0xLjQ=\r\n"
    b"--B1--\r\n"
)
COMBO_DATA = [
    (f"1 (UID 105 FLAGS () BODY[HEADER] {{{len(TOP_HDR)}}}".encode(), TOP_HDR),
    (f" BODY[TEXT]<0> {{{len(CAPPED_BODY)}}}".encode(), CAPPED_BODY),
    b")",
]
# iCloud's part fetch: the part's content only, CTE-encoded, no part headers.
PART_1_RAW = b"Hello, plain=20body.\r\n"
PART_DATA = [
    (f"1 (UID 105 BODY[1] {{{len(PART_1_RAW)}}}".encode(), PART_1_RAW),
    b")",
]
# Multipart with only an HTML text part.
TOP_HDR_HTML = TOP_HDR.replace(b"mixed; boundary=\"B1\"", b"alternative; boundary=\"B2\"")
CAPPED_BODY_HTML = (
    b"--B2\r\n"
    b"Content-Type: text/html; charset=us-ascii\r\n"
    b"\r\n"
    b"<html><body><p>Hi <b>there</b></p></body></html>\r\n"
    b"--B2\r\n"
    b'Content-Type: application/pdf; name="x.pdf"\r\n'
    b"\r\n"
    b"PDFDATA\r\n"
    b"--B2--\r\n"
)
COMBO_HTML_DATA = [
    (f"1 (UID 105 FLAGS () BODY[HEADER] {{{len(TOP_HDR_HTML)}}}".encode(), TOP_HDR_HTML),
    (f" BODY[TEXT]<0> {{{len(CAPPED_BODY_HTML)}}}".encode(), CAPPED_BODY_HTML),
    b")",
]
PART_1_HTML_RAW = b"<html><body><p>Hi <b>there</b></p></body></html>\r\n"
PART_HTML_DATA = [
    (f"1 (UID 105 BODY[1] {{{len(PART_1_HTML_RAW)}}}".encode(), PART_1_HTML_RAW),
    b")",
]
# Nested: multipart/related (html + image) as part 1, pdf as part 2.
TOP_HDR_NESTED = TOP_HDR.replace(b"mixed; boundary=\"B1\"", b"mixed; boundary=\"B3\"")
CAPPED_BODY_NESTED = (
    b"--B3\r\n"
    b'Content-Type: multipart/related; boundary="B4"\r\n'
    b"\r\n"
    b"--B4\r\n"
    b"Content-Type: text/html; charset=us-ascii\r\n"
    b"\r\n"
    b"<html><body><p>Hi <b>there</b></p></body></html>\r\n"
    b"--B4\r\n"
    b'Content-Type: image/png; name="img.png"\r\n'
    b"\r\n"
    b"PNGDATA\r\n"
    b"--B4--\r\n"
    b"--B3\r\n"
    b'Content-Type: application/pdf; name="report.pdf"\r\n'
    b"\r\n"
    b"PDFDATA\r\n"
    b"--B3--\r\n"
)
COMBO_NESTED_DATA = [
    (f"1 (UID 105 FLAGS () BODY[HEADER] {{{len(TOP_HDR_NESTED)}}}".encode(), TOP_HDR_NESTED),
    (f" BODY[TEXT]<0> {{{len(CAPPED_BODY_NESTED)}}}".encode(), CAPPED_BODY_NESTED),
    b")",
]
PART_1_1_RAW = b"<html><body><p>Hi <b>there</b></p></body></html>\r\n"
PART_NESTED_DATA = [
    (f"1 (UID 105 BODY[1.1] {{{len(PART_1_1_RAW)}}}".encode(), PART_1_1_RAW),
    b")",
]
# Simple text message (top-level text/*).
TOP_HDR_SIMPLE = (
    b"From: dave@example.com\r\n"
    b"Subject: Simple\r\n"
    b"Date: Thu, 04 Jun 2026 08:00:00 +0000\r\n"
    b"Message-Id: <m108@example.com>\r\n"
    b"Content-Type: text/plain; charset=us-ascii\r\n"
    b"Content-Transfer-Encoding: quoted-printable\r\n"
)
SIMPLE_BODY = b"Simple=20body text.\r\n"
COMBO_SIMPLE_DATA = [
    (f"1 (UID 108 FLAGS () BODY[HEADER] {{{len(TOP_HDR_SIMPLE)}}}".encode(), TOP_HDR_SIMPLE),
    (f" BODY[TEXT]<0> {{{len(SIMPLE_BODY)}}}".encode(), SIMPLE_BODY),
    b")",
]
# Truncated structure: the capped body cuts part 1's header, so no text part
# is visible; the full-body fallback carries it.
TOP_HDR_TRUNC = TOP_HDR.replace(b"mixed; boundary=\"B1\"", b"mixed; boundary=\"B5\"")
CAPPED_TRUNC = b"--B5\r\nContent-Type: application/p"
FULL_BODY_TRUNC = (
    b"--B5\r\n"
    b'Content-Type: application/pdf; name="big.pdf"\r\n'
    b"\r\n"
    b"PDFDATA\r\n"
    b"--B5\r\n"
    b"Content-Type: text/plain; charset=us-ascii\r\n"
    b"\r\n"
    b"Full body text.\r\n"
    b"--B5--\r\n"
)
COMBO_TRUNC_DATA = [
    (f"1 (UID 105 FLAGS () BODY[HEADER] {{{len(TOP_HDR_TRUNC)}}}".encode(), TOP_HDR_TRUNC),
    (f" BODY[TEXT]<0> {{{len(CAPPED_TRUNC)}}}".encode(), CAPPED_TRUNC),
    b")",
]
FULL_BODY_DATA = [
    (f"1 (UID 105 BODY[TEXT] {{{len(FULL_BODY_TRUNC)}}}".encode(), FULL_BODY_TRUNC),
    b")",
]


class FakeIMAP:
    """Stands in for imaplib.IMAP4_SSL; records every command it gets."""

    def __init__(self, uids=(), list_lines=LIST_LINES, unseen=None,
                 combo=COMBO_DATA, part=PART_DATA, full_body=None,
                 list_data=LIST_DATA, reject_colon_snippet=False,
                 exists=None, transient_searches=0):
        self.uids = list(uids)
        self.list_lines = list(list_lines)
        self.unseen = unseen or {}
        self.combo = combo
        self.part = part
        self.full_body = full_body
        self.list_data = list_data
        self.reject_colon_snippet = reject_colon_snippet
        self.exists = exists or {}
        self.transient_searches_left = transient_searches
        self.commands = []

    def select(self, folder, readonly=False):
        self.commands.append(("select", folder, readonly))
        # The SELECT response carries the folder's EXISTS count (the server
        # reads it from here for the settle logic).
        count = self.exists.get(folder, len(self.uids))
        return ("OK", [str(count).encode()])

    def list(self):
        self.commands.append(("list",))
        return ("OK", self.list_lines)

    def status(self, name, items):
        self.commands.append(("status", name, items))
        parts = []
        if name in self.exists:
            parts.append(f"EXISTS {self.exists[name]}")
        parts.append(f"UNSEEN {self.unseen.get(name, 0)}")
        return ("OK", [f"({ ' '.join(parts) })".encode()])

    def uid(self, cmd, *args):
        self.commands.append(("uid", cmd) + args)
        cmd = cmd.upper()
        if cmd == "SEARCH":
            if self.transient_searches_left > 0:
                self.transient_searches_left -= 1
                return ("OK", [None])  # iCloud's transient empty result
            return ("OK", [b" ".join(str(u).encode() for u in self.uids)])
        if cmd == "FETCH":
            spec = args[1]
            if re.match(r"BODY\.PEEK\[[\d.]+\]$", spec):
                return ("OK", self.part)
            if spec == "BODY.PEEK[TEXT]":
                if self.full_body is None:
                    raise AssertionError("unexpected full-body fetch")
                return ("OK", self.full_body)
            if "<0.500>" in spec:
                return ("OK", build_fetch_data_dot([
                    (1, 105, ["\\Seen"], HDR[105], b"Old body one."),
                    (2, 106, ["\\Flagged"], HDR[106], b"Body two " * 40),
                    (3, 107, [], HDR[107], b"Body three"),
                ]))
            if "BODY.PEEK[TEXT]<0." in spec:
                return ("OK", self.combo)
            if self.reject_colon_snippet:
                raise imaplib.IMAP4.error(
                    "UID command error: BAD [b'Parse Error']")
            return ("OK", self.list_data)
        raise AssertionError(f"unexpected uid command: {cmd} {args}")

    def logout(self):
        self.commands.append(("logout",))


class FakeIMAPStore:
    """Stateful IMAP fake for the write tools: folders hold message dicts.

    message = {"uid": int, "message_id": str, "subject": str}
    Mirrors iCloud's verified behavior: select/create/delete return NO
    (they do not raise) for missing / ALREADYEXISTS; _simple_command
    raises on BAD; COPY/MOVE arrive via _simple_command with a quoted
    target mailbox (imaplib's uid() would not quote it); STORE \\Deleted
    + EXPUNGE remove the message; SEARCH HEADER Message-ID is the
    cross-folder identity (iCloud has no SEARCH MESSAGEID).
    """

    def __init__(self, folders=None, transient_searches=0):
        if folders is None:
            folders = {
                "INBOX": [
                    {"uid": 105, "message_id": "<m105@example.com>", "subject": "Hello"},
                    {"uid": 106, "message_id": "<m106@example.com>", "subject": "World"},
                ],
                "Sent Messages": [
                    {"uid": 201, "message_id": "<s201@example.com>", "subject": "Sent one"},
                ],
                "Junk": [],
                "Archive": [],
                "Taxes": [
                    {"uid": 301, "message_id": "<t301@example.com>", "subject": "Tax doc"},
                ],
            }
        self.folders = folders
        self.selected = None
        self.transient_searches_left = transient_searches
        self.commands = []

    # ── imaplib plumbing the server relies on ──

    def _quote(self, arg):
        if isinstance(arg, str):
            arg = arg.encode()
        arg = arg.replace(b"\\", b"\\\\").replace(b'"', b'\\"')
        return b'"' + arg + b'"'

    def _unquote(self, arg):
        s = arg.decode()
        if s.startswith('"') and s.endswith('"'):
            s = s[1:-1].replace('\\"', '"').replace("\\\\", "\\")
        return s

    def _simple_command(self, name, *args):
        """Mirror imaplib: dispatch, raise on BAD, return (typ, data) on NO."""
        if name.upper() == "UID" and args[0].upper() in ("COPY", "MOVE"):
            return self._uid_copy_move(args[0].upper(), args[1], args[2])
        raise AssertionError(f"unexpected _simple_command: {name} {args}")

    def _uid_copy_move(self, sub, uid, quoted_target):
        self.commands.append(("uid", sub, uid, self._unquote(quoted_target)))
        uid = int(uid)
        target = self._unquote(quoted_target)
        if self.selected is None or self.selected not in self.folders:
            raise AssertionError(f"{sub} issued with no selected folder")
        src = self.folders[self.selected]
        msg = next((m for m in src if m["uid"] == uid), None)
        if msg is None:
            return ("NO", [b"[NONEXISTENT] no such message"])
        if target not in self.folders:
            return ("NO", [b"[NONEXISTENT] Mailbox does not exist"])
        new_uid = max((m["uid"] for m in self.folders[target]), default=0) + 1
        self.folders[target].append({**msg, "uid": new_uid})
        if sub == "MOVE":
            src.remove(msg)
        return ("OK", [None])

    # ── imaplib API ──

    def select(self, folder, readonly=False):
        self.commands.append(("select", folder, readonly))
        if folder not in self.folders:
            self.selected = None
            return ("NO", [b"[NONEXISTENT] Mailbox does not exist"])
        self.selected = folder
        return ("OK", [str(len(self.folders[folder])).encode()])

    def list(self):
        self.commands.append(("list",))
        lines = []
        for name in self.folders:
            q = name.replace("\\", "\\\\").replace('"', '\\"')
            lines.append(f'() "/" "{q}"'.encode())
        return ("OK", lines)

    def create(self, name):
        self.commands.append(("create", name))
        if name in self.folders:
            return ("NO", [b"[ALREADYEXISTS] Mailbox already exists"])
        self.folders[name] = []
        return ("OK", [b"CREATE completed"])

    def delete(self, name):
        self.commands.append(("delete", name))
        if name not in self.folders:
            return ("NO", [b"[NONEXISTENT] Mailbox does not exist"])
        del self.folders[name]
        return ("OK", [b"DELETE completed"])

    def status(self, name, items):
        self.commands.append(("status", name, items))
        n = len(self.folders.get(name, []))
        return ("OK", [f"(EXISTS {n} UNSEEN 0)".encode()])

    def uid(self, cmd, *args):
        self.commands.append(("uid", cmd) + args)
        cmd = cmd.upper()
        msgs = self.folders.get(self.selected, [])
        if cmd == "SEARCH":
            if self.transient_searches_left > 0:
                self.transient_searches_left -= 1
                return ("OK", [None])  # iCloud's transient empty result
            criteria = args[1:]
            if "HEADER" in criteria:
                i = criteria.index("HEADER")
                field = criteria[i + 1].lower().replace("-", "_")
                value = criteria[i + 2].strip('"')
                matches = [m["uid"] for m in msgs if m.get(field) == value]
            elif criteria[-1] == "ALL":
                matches = [m["uid"] for m in msgs]
            else:
                raise AssertionError(f"unsupported SEARCH criteria: {criteria}")
            return ("OK", [b" ".join(str(u).encode() for u in matches)] if matches else [None])
        if cmd == "FETCH":
            uid = int(args[0])
            spec = args[1]
            m = next((x for x in msgs if x["uid"] == uid), None)
            if m is None:
                return ("OK", [None])
            if "BODY" not in spec:
                return ("OK", [(f"1 (UID {uid} FLAGS ())".encode(), b"")])
            hdr = (f"From: sender@example.com\r\nSubject: {m['subject']}\r\n"
                   f"Message-Id: {m['message_id']}\r\n").encode()
            return ("OK", [(f"1 (UID {uid} FLAGS () BODY[HEADER] {{{len(hdr)}}}".encode(), hdr), b")"])
        if cmd == "STORE":
            uid = int(args[0])
            op, flags = args[1], args[2]
            m = next((x for x in msgs if x["uid"] == uid), None)
            if m is None:
                return ("NO", [b"[NONEXISTENT] no such message"])
            flag = flags.strip("() ")
            if flag == "\\Deleted":
                m["deleted"] = True
            elif flag == "\\Seen":
                m["seen"] = (op == "+FLAGS")
            elif flag == "\\Flagged":
                m["flagged"] = (op == "+FLAGS")
            else:
                raise AssertionError(f"unsupported STORE flag: {flags!r}")
            new_flags = []
            if m.get("seen"):
                new_flags.append("\\Seen")
            if m.get("flagged"):
                new_flags.append("\\Flagged")
            if m.get("deleted"):
                new_flags.append("\\Deleted")
            return ("OK", [f"1 (UID {uid} FLAGS ({' '.join(new_flags)}))".encode()])
        raise AssertionError(f"unexpected uid command: {cmd} {args}")

    def expunge(self):
        self.commands.append(("expunge",))
        self.folders[self.selected] = [
            m for m in self.folders.get(self.selected, []) if not m.get("deleted")
        ]
        return ("OK", [None])

    def logout(self):
        self.commands.append(("logout",))


class FakeGmailStore:
    """Stateful IMAP fake modeling Gmail: one message pool, labels as folders.

    message = {"uid": int, "message_id": str, "subject": str, "text": str,
               "labels": set[str], "seen": bool, "flagged": bool}
    - UIDs are stable across labels (Gmail quirk: the same uid in every
      label the message carries) — unlike FakeIMAPStore's per-folder uids.
    - Folders: INBOX + [Gmail] system folders + user labels;
      "[Gmail] All Mail" holds every message but is not a label.
    - X-GM-LABELS reports system labels as special-use flags
      (\\Inbox, \\Sent, \\Drafts, \\Junk, \\Trash) and user labels by name
      (quoted when they contain spaces).
    - STORE ±X-GM-LABELS adds/removes labels; COPY/MOVE add/remove the
      target/source label (uid kept); DELETE removes the label everywhere.
    """
    SYSTEM = {
        "INBOX": "\\Inbox",
        "[Gmail] Sent": "\\Sent",
        "[Gmail] Drafts": "\\Drafts",
        "[Gmail] Spam": "\\Junk",
        "[Gmail] Trash": "\\Trash",
    }
    ALL_MAIL = "[Gmail] All Mail"

    def __init__(self, messages=None, user_labels=None):
        if messages is None:
            messages = {
                105: {"uid": 105, "message_id": "<m105@example.com>", "subject": "Hello",
                      "text": "Hello body.", "labels": {"INBOX"},
                      "seen": False, "flagged": False},
                106: {"uid": 106, "message_id": "<m106@example.com>", "subject": "World",
                      "text": "World body.", "labels": {"INBOX", "Taxes"},
                      "seen": False, "flagged": False},
                107: {"uid": 107, "message_id": "<m107@example.com>", "subject": "Tax doc",
                      "text": "Tax body.", "labels": {"Taxes"},
                      "seen": False, "flagged": False},
            }
        if user_labels is None:
            user_labels = {"Taxes"}
        self.messages = messages
        self.user_labels = set(user_labels)
        self.selected = None
        self.commands = []

    # ── helpers ──

    def _folders(self):
        return set(self.SYSTEM) | self.user_labels | {self.ALL_MAIL}

    def _msgs(self):
        if self.selected == self.ALL_MAIL:
            return list(self.messages.values())
        if self.selected is None:
            return []
        return [m for m in self.messages.values() if self.selected in m["labels"]]

    def _find(self, uid):
        return next((m for m in self._msgs() if m["uid"] == uid), None)

    def _flags_of(self, m):
        flags = []
        if m.get("seen"):
            flags.append("\\Seen")
        if m.get("flagged"):
            flags.append("\\Flagged")
        return flags

    def _header_of(self, m):
        return (f"From: sender@example.com\r\nSubject: {m['subject']}\r\n"
                f"Message-Id: {m['message_id']}\r\n").encode()

    def _read_header_of(self, m):
        return (f"From: sender@example.com\r\nSubject: {m['subject']}\r\n"
                f"Message-Id: {m['message_id']}\r\n"
                f"Content-Type: text/plain; charset=us-ascii\r\n").encode()

    def _label_astings(self, m):
        out = []
        for label in sorted(m["labels"]):
            if label in self.SYSTEM:
                out.append(self.SYSTEM[label])
            elif " " in label:
                out.append(self._quote(label).decode())
            else:
                out.append(label)
        return out

    def _label_to_folder(self, label):
        for folder, flag in self.SYSTEM.items():
            if flag == label:
                return folder
        return label

    def _quote(self, arg):
        if isinstance(arg, str):
            arg = arg.encode()
        arg = arg.replace(b"\\", b"\\\\").replace(b'"', b'\\"')
        return b'"' + arg + b'"'

    def _unquote(self, arg):
        s = arg.decode() if isinstance(arg, bytes) else arg
        if s.startswith('"') and s.endswith('"'):
            s = s[1:-1].replace('\\"', '"').replace("\\\\", "\\")
        return s

    # ── imaplib plumbing the server relies on ──

    def _simple_command(self, name, *args):
        if name.upper() == "UID" and args[0].upper() in ("COPY", "MOVE"):
            return self._uid_copy_move(args[0].upper(), args[1], args[2])
        raise AssertionError(f"unexpected _simple_command: {name} {args}")

    def _uid_copy_move(self, sub, uid, quoted_target):
        self.commands.append(("uid", sub, uid, self._unquote(quoted_target)))
        uid = int(uid)
        target = self._unquote(quoted_target)
        if self.selected is None:
            raise AssertionError(f"{sub} issued with no selected folder")
        msg = self._find(uid)
        if msg is None:
            return ("NO", [b"[NONEXISTENT] no such message"])
        if target not in self._folders():
            return ("NO", [b"[NONEXISTENT] Mailbox does not exist"])
        msg["labels"].add(target)
        if sub == "MOVE":
            msg["labels"].discard(self.selected)
        return ("OK", [None])

    # ── imaplib API ──

    def select(self, folder, readonly=False):
        self.commands.append(("select", folder, readonly))
        if folder not in self._folders():
            self.selected = None
            return ("NO", [b"[NONEXISTENT] Mailbox does not exist"])
        self.selected = folder
        return ("OK", [str(len(self._msgs())).encode()])

    def list(self):
        self.commands.append(("list",))
        names = list(self.SYSTEM.keys()) + [self.ALL_MAIL] + sorted(self.user_labels)
        lines = []
        for name in names:
            q = name.replace("\\", "\\\\").replace('"', '\\"')
            lines.append(f'() "/" "{q}"'.encode())
        return ("OK", lines)

    def create(self, name):
        self.commands.append(("create", name))
        if name in self._folders():
            return ("NO", [b"[ALREADYEXISTS] Mailbox already exists"])
        self.user_labels.add(name)
        return ("OK", [b"CREATE completed"])

    def delete(self, name):
        self.commands.append(("delete", name))
        if name not in self.user_labels:
            return ("NO", [b"[NONEXISTENT] Mailbox does not exist"])
        self.user_labels.discard(name)
        for m in self.messages.values():
            m["labels"].discard(name)
        return ("OK", [b"DELETE completed"])

    def status(self, name, items):
        self.commands.append(("status", name, items))
        if name == self.ALL_MAIL:
            n = len(self.messages)
        elif name in self._folders():
            n = len([m for m in self.messages.values() if name in m["labels"]])
        else:
            n = 0
        return ("OK", [f"(EXISTS {n} UNSEEN 0)".encode()])

    def uid(self, cmd, *args):
        cmd = cmd.upper()
        if cmd == "STORE" and len(args) >= 3 and args[1] in ("+X-GM-LABELS", "-X-GM-LABELS"):
            self.commands.append(("uid", "STORE", args[0], args[1], args[2][1:-1]))
        else:
            self.commands.append(("uid", cmd) + args)
        if cmd == "SEARCH":
            criteria = args[1:]
            msgs = self._msgs()
            if "HEADER" in criteria:
                i = criteria.index("HEADER")
                field = criteria[i + 1].lower().replace("-", "_")
                value = criteria[i + 2].strip('"')
                matches = [m["uid"] for m in msgs if m.get(field) == value]
            elif criteria[-1] == "ALL":
                matches = [m["uid"] for m in msgs]
            else:
                raise AssertionError(f"unsupported SEARCH criteria: {criteria}")
            return ("OK", [b" ".join(str(u).encode() for u in matches)] if matches else [None])
        uid = int(args[0])
        if cmd == "FETCH":
            spec = args[1]
            m = self._find(uid)
            if spec == "(UID)":
                if m is None:
                    return ("OK", [None])
                return ("OK", [f"1 (UID {uid} FLAGS ({' '.join(self._flags_of(m))}))".encode()])
            if spec == "X-GM-LABELS":
                if m is None:
                    return ("OK", [None])
                astings = " ".join(self._label_astings(m))
                return ("OK", [f"1 (UID {uid} X-GM-LABELS ({astings}))".encode()])
            if spec == "BODY.PEEK[HEADER]":
                if m is None:
                    return ("OK", [None])
                hdr = self._header_of(m)
                return ("OK", [(f"1 (UID {uid} FLAGS () BODY[HEADER] {{{len(hdr)}}}".encode(), hdr), b")"])
            if "<0.500>" in spec or "<0:500>" in spec:
                entries = [(i + 1, mm["uid"], self._flags_of(mm), self._header_of(mm),
                            mm["text"].encode()) for i, mm in enumerate(self._msgs())]
                return ("OK", build_fetch_data(entries))
            if "BODY.PEEK[TEXT]<0." in spec:
                if m is None:
                    return ("OK", [None])
                hdr = self._read_header_of(m)
                txt = m["text"].encode()
                return ("OK", [
                    (f"1 (UID {uid} FLAGS () BODY[HEADER] {{{len(hdr)}}}".encode(), hdr),
                    (f" BODY[TEXT]<0> {{{len(txt)}}}".encode(), txt),
                    b")",
                ])
            raise AssertionError(f"unexpected FETCH spec: {spec!r}")
        if cmd == "STORE":
            op, flags = args[1], args[2]
            m = self._find(uid)
            if m is None:
                return ("NO", [b"[NONEXISTENT] no such message"])
            if op in ("+FLAGS", "-FLAGS"):
                flag = flags.strip("() ")
                if flag == "\\Seen":
                    m["seen"] = (op == "+FLAGS")
                elif flag == "\\Flagged":
                    m["flagged"] = (op == "+FLAGS")
                else:
                    raise AssertionError(f"unsupported STORE flag: {flags!r}")
                return ("OK", [f"1 (UID {uid} FLAGS ({' '.join(self._flags_of(m))}))".encode()])
            if op in ("+X-GM-LABELS", "-X-GM-LABELS"):
                # The label set is an ASTRING list: parse it (a quoted label
                # may contain spaces) instead of splitting on whitespace.
                for name in parse_label_list(flags[1:-1]):
                    folder = self._label_to_folder(name)
                    if op == "+X-GM-LABELS":
                        m["labels"].add(folder)
                    else:
                        m["labels"].discard(folder)
                return ("OK", [None])
            raise AssertionError(f"unexpected STORE op: {op!r}")
        raise AssertionError(f"unexpected uid command: {cmd} {args}")

    def expunge(self):
        self.commands.append(("expunge",))
        return ("OK", [None])

    def logout(self):
        self.commands.append(("logout",))


class FakeSMTP:
    def __init__(self, host, port, timeout=None):
        self.host, self.port = host, port
        self.tls = False
        self.logged_in = None
        self.sent = None
        self.quit_called = False
        FakeSMTP.last = self

    def starttls(self):
        self.tls = True

    def login(self, user, password):
        self.logged_in = (user, password)

    def send_message(self, msg, from_addr=None, to_addrs=None):
        self.sent = (msg, from_addr, to_addrs)

    def quit(self):
        self.quit_called = True


# ── Test harness ───────────────────────────────────────────────────────────────

def run_tests():
    passed = 0
    failed = 0

    def assert_eq(label, actual, expected):
        nonlocal passed, failed
        if actual == expected:
            print(f"  ✓ {label}")
            passed += 1
        else:
            print(f"  ✗ {label}: got {actual!r}, expected {expected!r}")
            failed += 1

    def assert_true(label, cond):
        assert_eq(label, bool(cond), True)

    @contextmanager
    def with_fake(fake):
        """Point server.get_client at fake for the duration of the call."""
        orig = server.get_client
        server.get_client = lambda *a, **k: fake
        try:
            yield fake
        finally:
            server.get_client = orig

    # ── list_folders ──
    print("list_folders:")
    fake = FakeIMAP(unseen={"INBOX": 3, "Drafts": 1})
    with with_fake(fake) as f:
        folders = server.list_folders()
    assert_eq("four folders", [x["name"] for x in folders],
              ["INBOX", "Sent Messages", "Drafts", "Junk"])
    assert_eq("INBOX unread", folders[0]["unread"], 3)
    assert_eq("Sent Messages unread (none reported)", folders[1]["unread"], 0)
    assert_eq("Drafts unread", folders[2]["unread"], 1)
    assert_true("status called per folder",
                sum(1 for c in f.commands if c[0] == "status") == 4)
    assert_eq("logged out", f.commands[-1], ("logout",))

    # ── list_messages ──
    print("\nlist_messages:")
    fake = FakeIMAP(uids=[105, 106, 107])
    with with_fake(fake) as f:
        msgs = server.list_messages()
    assert_eq("three messages", len(msgs), 3)
    assert_eq("newest first", [m["uid"] for m in msgs], [107, 106, 105])
    assert_eq("subject decoded", msgs[0]["subject"], "Conference invite")
    assert_eq("from", msgs[0]["from"], "carol@example.com")
    assert_eq("date", msgs[0]["date"], "Wed, 03 Jun 2026 09:00:00 +0000")
    assert_eq("unread (no \\Seen)", msgs[0]["unread"], True)
    assert_eq("seen", msgs[2]["unread"], False)
    assert_eq("flagged", msgs[1]["flagged"], True)
    assert_eq("not flagged", msgs[0]["flagged"], False)
    assert_eq("snippet short", msgs[0]["snippet"], "Body three")
    assert_eq("snippet truncated", len(msgs[1]["snippet"]), 301)
    # Command contract: readonly select, one SEARCH ALL, one range FETCH.
    assert_eq("select readonly", f.commands[0], ("select", "INBOX", True))
    assert_eq("search ALL", f.commands[1], ("uid", "SEARCH", None, "ALL"))
    fetch_cmd = f.commands[2]
    assert_eq("fetch range", fetch_cmd[2], "105:107")
    assert_eq("fetch spec", fetch_cmd[3],
              "(UID FLAGS BODY.PEEK[HEADER] BODY.PEEK[TEXT]<0:500>)")

    # limit cap: 150 uids, limit=500 -> range 51:150
    fake = FakeIMAP(uids=list(range(1, 151)))
    with with_fake(fake) as f:
        server.list_messages(limit=500)
    assert_eq("limit capped at 100", f.commands[2][2], "51:150")

    # empty folder -> no fetch at all
    fake = FakeIMAP(uids=[])
    with with_fake(fake) as f:
        msgs = server.list_messages()
    assert_eq("empty folder", msgs, [])
    assert_true("no FETCH issued", not any(c[0] == "uid" and c[1] == "FETCH" for c in f.commands))

    # iCloud's eventual consistency: right after a burst of moves, SEARCH
    # can transiently report an empty mailbox even though the folder still
    # holds messages. The EXISTS count comes from the SELECT response
    # (iCloud rejects STATUS with an EXISTS item); settle + one retry
    # returns the real list.
    sleeps = []
    orig_sleep = server.time.sleep
    server.time.sleep = lambda s: sleeps.append(s)
    try:
        fake = FakeIMAP(uids=[105, 106, 107], transient_searches=1,
                        exists={"INBOX": 930})
        with with_fake(fake) as f:
            msgs = server.list_messages()
        assert_eq("transient empty: retry returns the real list",
                  [m["uid"] for m in msgs], [107, 106, 105])
        searches = [c for c in f.commands if c[0] == "uid" and c[1] == "SEARCH"]
        assert_eq("transient empty: two searches", len(searches), 2)
        assert_true("transient empty: no STATUS (EXISTS comes from SELECT)",
                    not any(c[0] == "status" for c in f.commands))
        assert_eq("settled for SETTLE_DELAY", sleeps, [server.SETTLE_DELAY])

        # A genuinely empty folder (EXISTS 0) is returned as-is: no retry.
        fake = FakeIMAP(uids=[], exists={"INBOX": 0})
        with with_fake(fake) as f:
            msgs = server.list_messages()
        assert_eq("genuinely empty: no messages", msgs, [])
        searches = [c for c in f.commands if c[0] == "uid" and c[1] == "SEARCH"]
        assert_eq("genuinely empty: one search, no retry", len(searches), 1)

        # The retry is bounded: still empty after the settle -> empty
        # result, exactly one retry (no polling loop).
        fake = FakeIMAP(uids=[], transient_searches=5, exists={"INBOX": 930})
        with with_fake(fake) as f:
            msgs = server.list_messages()
        assert_eq("still empty after settle: empty result", msgs, [])
        searches = [c for c in f.commands if c[0] == "uid" and c[1] == "SEARCH"]
        assert_eq("still empty: exactly one retry", len(searches), 2)
    finally:
        server.time.sleep = orig_sleep

    # iCloud syntax fallback: the server rejects the colon partial-fetch
    # and accepts the dot; the tool still works and both attempts are recorded.
    fake = FakeIMAP(uids=[105, 106, 107], reject_colon_snippet=True)
    with with_fake(fake) as f:
        msgs = server.list_messages()
    assert_eq("fallback: three messages", len(msgs), 3)
    assert_eq("fallback: snippet from dot syntax", msgs[0]["snippet"], "Body three")
    assert_eq("fallback: both specs attempted",
              [c[3] for c in f.commands if c[0] == "uid" and c[1] == "FETCH"],
              ["(UID FLAGS BODY.PEEK[HEADER] BODY.PEEK[TEXT]<0:500>)",
               "(UID FLAGS BODY.PEEK[HEADER] BODY.PEEK[TEXT]<0.500>)"])

    # ── search_messages ──
    print("\nsearch_messages:")
    fake = FakeIMAP(uids=[105, 106])
    with with_fake(fake) as f:
        server.search_messages(from_="alice@example.com", subject="invoice",
                               since="2026-06-01", before="2026-07-01",
                               unread=True, limit=5)
        results = server.search_messages(limit=5)
    assert_eq("criteria order + quoting", f.commands[1],
              ("uid", "SEARCH", None, "FROM", '"alice@example.com"',
               "SUBJECT", '"invoice"', "SINCE", "2026-06-01",
               "BEFORE", "2026-07-01", "UNSEEN"))
    assert_eq("results newest first", [m["uid"] for m in results], [106, 105])

    fake = FakeIMAP(uids=[105])
    with with_fake(fake) as f:
        server.search_messages()
    assert_eq("no criteria -> ALL", f.commands[1], ("uid", "SEARCH", None, "ALL"))

    # Transient empty on a non-empty folder: settle + retry returns the
    # real matches.
    sleeps = []
    orig_sleep = server.time.sleep
    server.time.sleep = lambda s: sleeps.append(s)
    try:
        fake = FakeIMAP(uids=[105, 106], transient_searches=1,
                        exists={"INBOX": 930})
        with with_fake(fake) as f:
            results = server.search_messages(subject="invoice")
        assert_eq("search retry returns the real list",
                  [m["uid"] for m in results], [106, 105])
        searches = [c for c in f.commands if c[0] == "uid" and c[1] == "SEARCH"]
        assert_eq("search: two searches", len(searches), 2)
        assert_eq("search: settled", sleeps, [server.SETTLE_DELAY])
    finally:
        server.time.sleep = orig_sleep

    # ── read_message ──
    print("\nread_message:")
    cap_spec = f"(UID FLAGS BODY.PEEK[HEADER] BODY.PEEK[TEXT]<0.{server.READ_BODY_CAP}>)"
    fake = FakeIMAP()
    with with_fake(fake) as f:
        msg = server.read_message(105)
    assert_eq("uid", msg["uid"], 105)
    assert_eq("subject", msg["subject"], "Hello")
    assert_eq("from", msg["from"], "alice@example.com")
    assert_eq("message_id", msg["message_id"], "<m105@example.com>")
    assert_eq("body (plain preferred, CTE decoded)", msg["body"],
              "Hello, plain body.\r\n")
    assert_eq("is_html", msg["is_html"], False)
    assert_eq("attachment names", msg["attachments"], ["report.pdf"])
    # One combined fetch (headers + capped body), then only the text part —
    # never the pdf.
    specs = [c[3] for c in f.commands if c[0] == "uid" and c[1] == "FETCH"]
    assert_eq("fetch specs", specs, [cap_spec, "BODY.PEEK[1]"])

    # HTML-only message: tags stripped, is_html True.
    fake = FakeIMAP(combo=COMBO_HTML_DATA, part=PART_HTML_DATA)
    with with_fake(fake):
        msg = server.read_message(105)
    assert_true("html body has no tags", "<" not in msg["body"])
    assert_true("html text kept", "Hi" in msg["body"] and "there" in msg["body"])
    assert_true("paragraph break kept", "\n" in msg["body"])
    assert_eq("html is_html", msg["is_html"], True)
    assert_eq("html attachment", msg["attachments"], ["x.pdf"])

    # Nested multipart/related: the text part is 1.1 (html), fetched dotted.
    fake = FakeIMAP(combo=COMBO_NESTED_DATA, part=PART_NESTED_DATA)
    with with_fake(fake) as f:
        msg = server.read_message(105)
    assert_eq("nested part fetched dotted",
              [c[3] for c in f.commands if c[0] == "uid" and c[1] == "FETCH"][1],
              "BODY.PEEK[1.1]")
    assert_eq("nested is_html", msg["is_html"], True)
    assert_true("nested text kept", "Hi" in msg["body"])
    assert_eq("nested attachments", msg["attachments"], ["img.png", "report.pdf"])

    # Simple text message: the capped body is the whole body; no part fetch.
    fake = FakeIMAP(combo=COMBO_SIMPLE_DATA)
    with with_fake(fake) as f:
        msg = server.read_message(108)
    assert_eq("simple body (CTE decoded)", msg["body"], "Simple body text.\r\n")
    assert_eq("simple from", msg["from"], "dave@example.com")
    assert_eq("simple is_html", msg["is_html"], False)
    assert_eq("simple no attachments", msg["attachments"], [])
    specs = [c[3] for c in f.commands if c[0] == "uid" and c[1] == "FETCH"]
    assert_eq("simple: one fetch, no part fetch", specs, [cap_spec])

    # Truncated structure: no text part in the capped body -> the full-body
    # fallback is fetched and parsed.
    orig_cap = server.READ_BODY_CAP
    server.READ_BODY_CAP = len(CAPPED_TRUNC)
    try:
        fake = FakeIMAP(combo=COMBO_TRUNC_DATA, full_body=FULL_BODY_DATA)
        with with_fake(fake) as f:
            msg = server.read_message(105)
        assert_eq("fallback: body from full fetch", msg["body"], "Full body text.")
        assert_eq("fallback: attachment listed", msg["attachments"], ["big.pdf"])
        specs = [c[3] for c in f.commands if c[0] == "uid" and c[1] == "FETCH"]
        assert_true("fallback: full-body fetch issued", "BODY.PEEK[TEXT]" in specs)
    finally:
        server.READ_BODY_CAP = orig_cap

    # Not found: imaplib returns [None] when a FETCH matches no messages.
    fake = FakeIMAP(combo=[None])
    with with_fake(fake):
        try:
            server.read_message(999)
            assert_eq("not found raises", "no error", "RuntimeError")
        except RuntimeError as e:
            assert_eq("not found raises", "RuntimeError", "RuntimeError")
            assert_true("error names the uid", "999" in str(e))

    # ── mark_read / star ──
    print("\nmark_read / star:")
    fake = FakeIMAPStore()
    with with_fake(fake) as f:
        out = server.mark_read(105)
    assert_eq("result", out, {"uid": 105, "folder": "INBOX", "read": True})
    assert_true("seen set", fake.folders["INBOX"][0]["seen"])
    assert_eq("writable select", f.commands[0], ("select", "INBOX", False))
    assert_eq("existence check", f.commands[1], ("uid", "FETCH", "105", "(UID)"))
    assert_eq("store +FLAGS", f.commands[2],
              ("uid", "STORE", "105", "+FLAGS", "(\\Seen)"))

    fake = FakeIMAPStore()
    with with_fake(fake) as f:
        out = server.mark_read(105, unread=True)
    assert_eq("unread result", out, {"uid": 105, "folder": "INBOX", "read": False})
    assert_eq("seen cleared", fake.folders["INBOX"][0]["seen"], False)
    assert_eq("store -FLAGS", f.commands[2],
              ("uid", "STORE", "105", "-FLAGS", "(\\Seen)"))

    fake = FakeIMAPStore()
    with with_fake(fake) as f:
        out = server.star(105)
    assert_eq("star result", out, {"uid": 105, "folder": "INBOX", "starred": True})
    assert_true("flagged set", fake.folders["INBOX"][0]["flagged"])
    assert_eq("store +FLAGS flagged", f.commands[2],
              ("uid", "STORE", "105", "+FLAGS", "(\\Flagged)"))

    fake = FakeIMAPStore()
    with with_fake(fake) as f:
        out = server.star(105, starred=False)
    assert_eq("unstar result", out, {"uid": 105, "folder": "INBOX", "starred": False})
    assert_eq("flagged cleared", fake.folders["INBOX"][0]["flagged"], False)
    assert_eq("store -FLAGS flagged", f.commands[2],
              ("uid", "STORE", "105", "-FLAGS", "(\\Flagged)"))

    fake = FakeIMAPStore()
    with with_fake(fake):
        try:
            server.mark_read(999)
            assert_eq("missing message raises", "no error", "RuntimeError")
        except RuntimeError as e:
            assert_eq("missing message raises", "RuntimeError", "RuntimeError")
            assert_true("error names the uid", "999" in str(e))

    # ── send_message ──
    print("\nsend_message:")
    orig_smtp = server.smtplib.SMTP
    orig_user, orig_pass = server.SMTP_USER, server.SMTP_PASSWORD
    server.smtplib.SMTP = FakeSMTP
    server.SMTP_USER = "me@icloud.com"
    server.SMTP_PASSWORD = "app-pw"
    try:
        with with_fake(FakeIMAP()):
            out = server.send_message(to=["a@example.com"], subject="Hi",
                                      body="Hello", cc=["c@example.com"],
                                      bcc=["b@example.com"])
        fake_smtp = FakeSMTP.last
        assert_eq("tls started", fake_smtp.tls, True)
        assert_eq("logged in", fake_smtp.logged_in, ("me@icloud.com", "app-pw"))
        assert_eq("recipients incl cc+bcc", fake_smtp.sent[2],
                  ["a@example.com", "c@example.com", "b@example.com"])
        sent_msg = fake_smtp.sent[0]
        assert_eq("To header", sent_msg["To"], "a@example.com")
        assert_eq("Cc header", sent_msg["Cc"], "c@example.com")
        assert_true("no Bcc header", "Bcc" not in sent_msg)
        assert_true("message-id set", sent_msg["Message-ID"])
        assert_true("message-id domain", "@icloud.com>" in sent_msg["Message-ID"])
        assert_eq("result sent", out["sent"], True)
        assert_eq("result message_id", out["message_id"], sent_msg["Message-ID"])
        assert_eq("result to", out["to"], ["a@example.com"])
        assert_eq("quit called", fake_smtp.quit_called, True)

        with with_fake(FakeIMAP()):
            try:
                server.send_message(to=[], subject="x", body="y")
                assert_eq("empty to raises", "no error", "ValueError")
            except ValueError:
                assert_eq("empty to raises", "ValueError", "ValueError")
    finally:
        server.smtplib.SMTP = orig_smtp
        server.SMTP_USER, server.SMTP_PASSWORD = orig_user, orig_pass

    # ── connect_check ──
    print("\nconnect_check:")
    orig_user, orig_pass = server.IMAP_USER, server.IMAP_PASSWORD
    try:
        server.IMAP_USER, server.IMAP_PASSWORD = "", ""
        try:
            server.connect_check()
            assert_eq("missing creds raises", "no error", "RuntimeError")
        except RuntimeError as e:
            assert_eq("missing creds raises", "RuntimeError", "RuntimeError")
            assert_true("error is clear", "IMAP_USER" in str(e))

        fake = FakeIMAP()
        server.IMAP_USER, server.IMAP_PASSWORD = "me@icloud.com", "app-pw"
        orig_gc = server.get_client
        server.get_client = lambda *a, **k: fake
        try:
            server.connect_check()
            assert_eq("login verified, logged out", fake.commands[-1], ("logout",))
        finally:
            server.get_client = orig_gc
    finally:
        server.IMAP_USER, server.IMAP_PASSWORD = orig_user, orig_pass

    # ── mail config & token auth ──
    print("\nmail config & token auth:")
    import json as _json
    from unittest import mock

    # load_mail_config: no env -> empty; inline JSON; file path.
    saved_env = {k: os.environ.pop(k, None) for k in ("MAIL_CONFIG_FILE", "MAIL_CONFIG")}
    try:
        accounts, tokens = server.load_mail_config()
        assert_eq("no config -> empty", (accounts, tokens), ({}, {}))
    finally:
        for k, v in saved_env.items():
            if v is not None:
                os.environ[k] = v
    cfg = {"accounts": {"work": {"imap_user": "w@icloud.com"}},
           "tokens": {"tok-a": ["work"], "tok-b": ["work", "personal"]}}
    with mock.patch.dict("os.environ", {"MAIL_CONFIG": _json.dumps(cfg)}):
        accounts, tokens = server.load_mail_config()
        assert_eq("inline accounts", accounts, {"work": {"imap_user": "w@icloud.com"}})
        assert_eq("inline tokens", tokens, {"tok-a": frozenset({"work"}),
                                            "tok-b": frozenset({"work", "personal"})})
    import tempfile
    with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as tf:
        _json.dump(cfg, tf)
        tf_path = tf.name
    try:
        with mock.patch.dict("os.environ", {"MAIL_CONFIG_FILE": tf_path, "MAIL_CONFIG": ""}):
            accounts, _ = server.load_mail_config()
            assert_eq("file accounts", accounts, {"work": {"imap_user": "w@icloud.com"}})
    finally:
        os.unlink(tf_path)

    # _account_creds: default = env vars; non-default accounts must set all
    # credential fields; unknown errors.
    orig_accounts = server.ACCOUNTS
    server.ACCOUNTS = {
        "work": {"imap_user": "w@icloud.com", "imap_password": "wpw",
                 "smtp_user": "w@icloud.com", "smtp_password": "wpw"},
    }
    try:
        c = server._account_creds("default")
        assert_eq("default creds from env", (c["imap_user"], c["imap_password"]),
                  (server.IMAP_USER, server.IMAP_PASSWORD))
        c = server._account_creds("work")
        assert_eq("work user overridden", c["imap_user"], "w@icloud.com")
        assert_eq("work smtp from entry", c["smtp_user"], "w@icloud.com")
        assert_eq("work smtp host falls back to env", c["smtp_host"], server.SMTP_HOST)
        # A non-default account missing a credential field fails naming the
        # field — no silent fallback to the default account's login.
        server.ACCOUNTS["work"] = {"imap_user": "w@icloud.com", "imap_password": "wpw"}
        try:
            server._account_creds("work")
            assert_eq("missing smtp_user raises", "no error", "ValueError")
        except ValueError as e:
            assert_eq("missing smtp_user raises", "ValueError", "ValueError")
            assert_true("error names the account", "work" in str(e))
            assert_true("error names the field", "smtp_user" in str(e))
        # Live config shape: both accounts fully specified still loads.
        server.ACCOUNTS = {
            "brandt": {"imap_user": "b@icloud.com", "imap_password": "bpw",
                       "smtp_user": "b@icloud.com", "smtp_password": "bpw"},
            "gmail": {"imap_user": "g@gmail.com", "imap_password": "gpw",
                      "imap_host": "imap.gmail.com", "smtp_host": "smtp.gmail.com",
                      "smtp_user": "g@gmail.com", "smtp_password": "gpw"},
        }
        c = server._account_creds("brandt")
        assert_eq("live shape: brandt loads", c["imap_user"], "b@icloud.com")
        c = server._account_creds("gmail")
        assert_eq("live shape: gmail loads", c["smtp_host"], "smtp.gmail.com")
        # A "default" entry keeps the env-var fallback (it overrides the
        # env-var account, not a second one).
        server.ACCOUNTS = {"default": {"imap_user": "d@icloud.com"}}
        c = server._account_creds("default")
        assert_eq("default entry overrides user", c["imap_user"], "d@icloud.com")
        assert_eq("default entry keeps env password", c["imap_password"],
                  server.IMAP_PASSWORD)
        try:
            server._account_creds("nope")
            assert_eq("unknown account raises", "no error", "ValueError")
        except ValueError as e:
            assert_eq("unknown account raises", "ValueError", "ValueError")
            assert_true("error names the account", "nope" in str(e))
    finally:
        server.ACCOUNTS = orig_accounts

    # _resolve_account: no token = open; token gates; unknown token = nothing.
    def set_auth(value):
        server.authorized_accounts.set(value)

    try:
        set_auth(None)
        assert_eq("no token: default open", server._resolve_account(None), "default")
        assert_eq("no token: any account open", server._resolve_account("work"), "work")
        set_auth(frozenset({"work"}))
        assert_eq("token: authorized account ok", server._resolve_account("work"), "work")
        # No account param + a token that authorizes exactly one account
        # resolves to that account, so the user never has to name it.
        assert_eq("token: no param -> single authorized account",
                  server._resolve_account(None), "work")
        try:
            server._resolve_account("default")
            assert_eq("token: unauthorized raises", "no error", "PermissionError")
        except PermissionError as e:
            assert_eq("token: unauthorized raises", "PermissionError", "PermissionError")
            assert_true("error names the account", "default" in str(e))
        # No account param + a token authorizing several accounts falls back
        # to "default", which is not authorized -> denied.
        set_auth(frozenset({"work", "other"}))
        try:
            server._resolve_account(None)
            assert_eq("token: no param, multi-account -> default denied",
                      "no error", "PermissionError")
        except PermissionError:
            assert_eq("token: no param, multi-account -> default denied",
                      "PermissionError", "PermissionError")
        set_auth(frozenset())  # unknown token: authorized for nothing
        try:
            server._resolve_account("work")
            assert_eq("unknown token: nothing authorized", "no error", "PermissionError")
        except PermissionError:
            assert_eq("unknown token: nothing authorized", "PermissionError", "PermissionError")
        try:
            server._resolve_account(None)  # no param -> default -> denied
            assert_eq("unknown token: no param denied", "no error", "PermissionError")
        except PermissionError:
            assert_eq("unknown token: no param denied", "PermissionError", "PermissionError")
    finally:
        set_auth(None)

    # TokenAuthMiddleware: maps the Bearer token onto the ContextVar; when a
    # token config is set, a request without a Bearer token gets a 401 and
    # the app is never reached.
    import asyncio

    async def probe(scope_headers):
        seen = []
        sent = []
        async def inner(scope, receive, send):
            seen.append(server.authorized_accounts.get())
        async def send(message):
            sent.append(message)
        app = server.TokenAuthMiddleware(inner)
        scope = {"type": "http", "headers": scope_headers}
        await app(scope, None, send)
        status = next((m["status"] for m in sent if m["type"] == "http.response.start"), None)
        return (seen[0] if seen else None), status

    orig_tokens = server.TOKENS
    server.TOKENS = {"tok-a": frozenset({"work"})}
    try:
        set_auth(None)
        got = asyncio.run(probe([(b"authorization", b"Bearer tok-a")]))
        assert_eq("known token -> authorized set", got, (frozenset({"work"}), None))
        got = asyncio.run(probe([(b"authorization", b"bearer TOK-A")]))
        assert_true("case-insensitive scheme, exact token",
                    got == (frozenset(), None))
        got = asyncio.run(probe([(b"authorization", b"Bearer nope")]))
        assert_eq("unknown token -> empty set", got, (frozenset(), None))
        got = asyncio.run(probe([]))
        assert_eq("no Authorization -> 401, app not reached", got, (None, 401))
        got = asyncio.run(probe([(b"authorization", b"Basic abc")]))
        assert_eq("non-Bearer scheme -> 401, app not reached", got, (None, 401))
    finally:
        server.TOKENS = orig_tokens
        set_auth(None)

    # No token config: token-less requests stay open access.
    server.TOKENS = {}
    try:
        set_auth(None)
        got = asyncio.run(probe([]))
        assert_eq("no config, no Authorization -> open (None)", got, (None, None))
    finally:
        server.TOKENS = orig_tokens
        set_auth(None)

    # Tools honor the gate before touching IMAP.
    with with_fake(FakeIMAP(uids=[105])) as f:
        # No account param + a multi-account token -> falls back to "default",
        # which is not authorized: the gate fires before any IMAP command.
        set_auth(frozenset({"work", "other"}))
        try:
            server.list_messages()
            assert_eq("gated tool raises", "no error", "PermissionError")
        except PermissionError:
            assert_eq("gated tool raises", "PermissionError", "PermissionError")
        assert_true("no IMAP command issued", f.commands == [])
        # No account param + a token authorizing exactly one account resolves
        # to that account and reaches IMAP.
        orig_accounts3 = server.ACCOUNTS
        server.ACCOUNTS = {"work": {"imap_user": "w@icloud.com", "imap_password": "wpw",
                                    "smtp_user": "w@icloud.com", "smtp_password": "wpw"}}
        try:
            set_auth(frozenset({"work"}))
            msgs = server.list_messages()
            assert_eq("no param -> single authorized account", len(msgs), 1)
        finally:
            server.ACCOUNTS = orig_accounts3
        set_auth(None)
        msgs = server.list_messages(account="default")
        assert_eq("open access works with account param", len(msgs), 1)
        set_auth(frozenset({"default"}))
        msgs = server.read_message(105, account="default")
        assert_eq("authorized account passes through", msgs["uid"], 105)
        set_auth(None)

    # send_message uses the account's SMTP creds.
    orig_smtp2 = server.smtplib.SMTP
    orig_accounts2 = server.ACCOUNTS
    server.smtplib.SMTP = FakeSMTP
    server.ACCOUNTS = {"work": {"imap_user": "w@icloud.com", "imap_password": "wpw",
                                "smtp_user": "w@icloud.com", "smtp_password": "wpw"}}
    try:
        server.send_message(to=["a@example.com"], subject="Hi", body="x", account="work")
        fake_smtp = FakeSMTP.last
        assert_eq("smtp login with account creds", fake_smtp.logged_in, ("w@icloud.com", "wpw"))
        assert_eq("From header from account", fake_smtp.sent[0]["From"], "w@icloud.com")
    finally:
        server.smtplib.SMTP = orig_smtp2
        server.ACCOUNTS = orig_accounts

    # ── add_labels ──
    print("\nadd_labels:")
    fake = FakeIMAPStore()
    with with_fake(fake) as f:
        out = server.add_labels(105, ["Notes"])
    assert_eq("result", out, {"uid": 105, "folder": "INBOX",
                              "added": ["Notes"], "already_labeled": []})
    assert_true("label mailbox created", "Notes" in f.folders)
    copy = f.folders["Notes"][-1]
    assert_eq("copy carries the Message-ID", copy["message_id"], "<m105@example.com>")
    assert_true("copy got a fresh uid", copy["uid"] != 105)
    assert_eq("original still in INBOX", [m["uid"] for m in f.folders["INBOX"]], [105, 106])
    # Command contract: readonly select + header fetch for the Message-ID,
    # LIST, CREATE, readonly select of the label, HEADER search, then a
    # writable select of the source and a COPY (target unquoted in the
    # recorded command: the fake unquotes it).
    assert_eq("readonly select first", f.commands[0], ("select", "INBOX", True))
    assert_eq("fetch the header", f.commands[1],
              ("uid", "FETCH", "105", "BODY.PEEK[HEADER]"))
    assert_true("LIST before create", f.commands[2][0] == "list")
    assert_eq("create the label", f.commands[3], ("create", "Notes"))
    assert_eq("search by Message-ID header",
              [c for c in f.commands if c[0] == "uid" and c[1] == "SEARCH"],
              [("uid", "SEARCH", None, "HEADER", "Message-ID", "\"<m105@example.com>\"")])
    assert_eq("copy from a writable select",
              f.commands[-3], ("select", "INBOX", False))
    assert_eq("copy target", f.commands[-2], ("uid", "COPY", "105", "Notes"))

    # Existing label mailbox: no CREATE; multiple labels at once.
    fake = FakeIMAPStore()
    with with_fake(fake) as f:
        out = server.add_labels(105, ["Taxes", "HomeCare"])
    assert_eq("added both", out["added"], ["Taxes", "HomeCare"])
    assert_true("no create for existing label",
                not any(c == ("create", "Taxes") for c in f.commands))
    assert_eq("created the missing one", [c for c in f.commands if c[0] == "create"],
              [("create", "HomeCare")])
    assert_eq("copy into Taxes", f.folders["Taxes"][-1]["message_id"], "<m105@example.com>")
    assert_eq("copy into HomeCare", f.folders["HomeCare"][-1]["message_id"], "<m105@example.com>")

    # Idempotent: the label the message already has is not re-copied.
    fake = FakeIMAPStore()
    with with_fake(fake):
        server.add_labels(105, ["Taxes"])
        out = server.add_labels(105, ["Taxes"])
    assert_eq("second add is a no-op", out, {"uid": 105, "folder": "INBOX",
                                             "added": [], "already_labeled": ["Taxes"]})
    assert_eq("no duplicate copy", len(fake.folders["Taxes"]), 2)

    # Errors: empty labels, bad names, missing message.
    fake = FakeIMAPStore()
    with with_fake(fake):
        try:
            server.add_labels(105, [])
            assert_eq("empty labels raises", "no error", "ValueError")
        except ValueError:
            assert_eq("empty labels raises", "ValueError", "ValueError")
        try:
            server.add_labels(105, ["a/b"])
            assert_eq("slash in label raises", "no error", "ValueError")
        except ValueError:
            assert_eq("slash in label raises", "ValueError", "ValueError")
        try:
            server.add_labels(999, ["Notes"])
            assert_eq("missing message raises", "no error", "RuntimeError")
        except RuntimeError as e:
            assert_eq("missing message raises", "RuntimeError", "RuntimeError")
            assert_true("error names the uid", "999" in str(e))

    # ── remove_labels ──
    print("\nremove_labels:")
    fake = FakeIMAPStore()
    with with_fake(fake):
        server.add_labels(105, ["Taxes", "Notes"])
        out = server.remove_labels(105, ["Taxes", "Notes"])
    assert_eq("result", out, {"uid": 105, "folder": "INBOX",
                              "removed": ["Taxes", "Notes"], "not_labeled": []})
    assert_eq("Taxes back to its original content",
              [m["uid"] for m in fake.folders["Taxes"]], [301])
    assert_eq("Notes empty", fake.folders["Notes"], [])
    assert_eq("original untouched", [m["uid"] for m in fake.folders["INBOX"]], [105, 106])
    # Command contract: writable select of the label, HEADER search,
    # STORE +FLAGS (\\Deleted), EXPUNGE.
    assert_true("writable select of the label",
                ("select", "Taxes", False) in fake.commands)
    assert_true("store deleted flag",
                any(c[0] == "uid" and c[1] == "STORE" and c[3] == "+FLAGS"
                    and c[4] == "(\\Deleted)" for c in fake.commands))
    assert_true("expunged", any(c == ("expunge",) for c in fake.commands))

    # Label not present / mailbox missing: reported, nothing touched.
    fake = FakeIMAPStore()
    with with_fake(fake):
        out = server.remove_labels(105, ["Taxes", "Nope"])
    assert_eq("not_labeled", out["not_labeled"], ["Taxes", "Nope"])
    assert_eq("removed", out["removed"], [])
    assert_eq("Taxes untouched", [m["uid"] for m in fake.folders["Taxes"]], [301])

    # All copies removed when the label mailbox holds several.
    fake = FakeIMAPStore()
    with with_fake(fake):
        server.add_labels(105, ["Notes"])
        fake.folders["Notes"].append({"uid": 999, "message_id": "<m105@example.com>",
                                     "subject": "Hello"})  # a duplicate copy
        out = server.remove_labels(105, ["Notes"])
    assert_eq("both copies gone", out["removed"], ["Notes"])
    assert_eq("Notes empty", fake.folders["Notes"], [])

    # Errors: empty labels, missing message.
    fake = FakeIMAPStore()
    with with_fake(fake):
        try:
            server.remove_labels(105, [])
            assert_eq("empty labels raises", "no error", "ValueError")
        except ValueError:
            assert_eq("empty labels raises", "ValueError", "ValueError")
        try:
            server.remove_labels(999, ["Taxes"])
            assert_eq("missing message raises", "no error", "RuntimeError")
        except RuntimeError:
            assert_eq("missing message raises", "RuntimeError", "RuntimeError")

    # ── move_message ──
    print("\nmove_message:")
    fake = FakeIMAPStore()
    with with_fake(fake) as f:
        out = server.move_message(105, "Sent Messages")
    assert_eq("result", out, {"moved": True, "uid": 105, "from": "INBOX",
                              "to": "Sent Messages"})
    assert_eq("gone from INBOX", [m["uid"] for m in f.folders["INBOX"]], [106])
    moved = f.folders["Sent Messages"][-1]
    assert_eq("landed in Sent Messages", moved["message_id"], "<m105@example.com>")
    assert_true("fresh uid in the target", moved["uid"] != 105)
    assert_eq("writable select of the source", f.commands[0], ("select", "INBOX", False))
    assert_eq("existence check", f.commands[1], ("uid", "FETCH", "105", "(UID)"))
    assert_eq("move issued (target unquoted in the record)", f.commands[-2],
              ("uid", "MOVE", "105", "Sent Messages"))

    # Move back, and move out of a non-INBOX folder. UIDs are per-folder:
    # the moved message has a fresh uid in the target.
    fake = FakeIMAPStore()
    with with_fake(fake):
        server.move_message(105, "Junk")
        junk_uid = fake.folders["Junk"][-1]["uid"]
        assert_true("fresh uid in Junk", junk_uid != 105)
        out = server.move_message(junk_uid, "INBOX", folder="Junk")
    assert_eq("back in INBOX", out["to"], "INBOX")
    assert_true("INBOX has it again (fresh uid, same Message-ID)",
                any(m["message_id"] == "<m105@example.com>" for m in fake.folders["INBOX"]))
    assert_eq("Junk empty", fake.folders["Junk"], [])

    # Errors: same folder, missing target, missing message, bad name.
    fake = FakeIMAPStore()
    with with_fake(fake):
        try:
            server.move_message(105, "INBOX")
            assert_eq("same folder raises", "no error", "ValueError")
        except ValueError:
            assert_eq("same folder raises", "ValueError", "ValueError")
        try:
            server.move_message(105, "NoSuchFolder")
            assert_eq("missing target raises", "no error", "RuntimeError")
        except RuntimeError as e:
            assert_eq("missing target raises", "RuntimeError", "RuntimeError")
            assert_true("error names the target", "NoSuchFolder" in str(e))
        try:
            server.move_message(999, "Junk")
            assert_eq("missing message raises", "no error", "RuntimeError")
        except RuntimeError as e:
            assert_eq("missing message raises", "RuntimeError", "RuntimeError")
            assert_true("error names the uid", "999" in str(e))
        try:
            server.move_message(105, "a/b")
            assert_eq("bad target name raises", "no error", "ValueError")
        except ValueError:
            assert_eq("bad target name raises", "ValueError", "ValueError")

    # ── archive_message ──
    print("\narchive_message:")
    fake = FakeIMAPStore()  # default folders include an empty Archive
    with with_fake(fake):
        out = server.archive_message(105)
    assert_eq("result", out, {"moved": True, "uid": 105, "from": "INBOX", "to": "Archive"})
    assert_eq("in Archive", fake.folders["Archive"][-1]["message_id"], "<m105@example.com>")
    assert_eq("gone from INBOX", [m["uid"] for m in fake.folders["INBOX"]], [106])

    # Archive created when the account has none.
    fake = FakeIMAPStore(folders={"INBOX": [
        {"uid": 105, "message_id": "<m105@example.com>", "subject": "Hello"}]})
    with with_fake(fake) as f:
        server.archive_message(105)
    assert_true("Archive created", "Archive" in fake.folders)
    assert_true("created via CREATE", ("create", "Archive") in f.commands)

    # ── move_to_junk ──
    print("\nmove_to_junk:")
    fake = FakeIMAPStore()
    with with_fake(fake):
        out = server.move_to_junk(106)
    assert_eq("result", out, {"moved": True, "uid": 106, "from": "INBOX", "to": "Junk"})
    assert_eq("in Junk", fake.folders["Junk"][-1]["message_id"], "<m106@example.com>")
    assert_eq("gone from INBOX", [m["uid"] for m in fake.folders["INBOX"]], [105])

    # ── create_folder / delete_folder ──
    print("\ncreate_folder / delete_folder:")
    fake = FakeIMAPStore()
    with with_fake(fake):
        out = server.create_folder("New Folder")
    assert_eq("created", out, {"created": "New Folder"})
    assert_true("in the store", "New Folder" in fake.folders)

    fake = FakeIMAPStore()
    with with_fake(fake):
        try:
            server.create_folder("Junk")
            assert_eq("existing folder raises", "no error", "RuntimeError")
        except RuntimeError as e:
            assert_eq("existing folder raises", "RuntimeError", "RuntimeError")
            assert_true("error names the folder", "Junk" in str(e))
        try:
            server.create_folder("a/b")
            assert_eq("bad name raises", "no error", "ValueError")
        except ValueError:
            assert_eq("bad name raises", "ValueError", "ValueError")

    fake = FakeIMAPStore()
    with with_fake(fake):
        server.create_folder("Scratch")
        out = server.delete_folder("Scratch")
    assert_eq("deleted", out, {"deleted": "Scratch"})
    assert_true("gone from the store", "Scratch" not in fake.folders)

    fake = FakeIMAPStore()
    with with_fake(fake):
        try:
            server.delete_folder("Taxes")  # holds a message
            assert_eq("non-empty raises", "no error", "RuntimeError")
        except RuntimeError as e:
            assert_eq("non-empty raises", "RuntimeError", "RuntimeError")
            assert_true("error says not empty", "not empty" in str(e))
        try:
            server.delete_folder("INBOX")
            assert_eq("INBOX raises", "no error", "ValueError")
        except ValueError:
            assert_eq("INBOX raises", "ValueError", "ValueError")
        try:
            server.delete_folder("NoSuchFolder")
            assert_eq("missing folder raises", "no error", "RuntimeError")
        except RuntimeError:
            assert_eq("missing folder raises", "RuntimeError", "RuntimeError")

    # The guard survives iCloud's transient empty SEARCH: a non-empty
    # folder whose first SEARCH lies is not deleted.
    fake = FakeIMAPStore(transient_searches=1)
    with with_fake(fake):
        try:
            server.delete_folder("Taxes")
            assert_eq("transient empty: non-empty folder survives", "no error", "RuntimeError")
        except RuntimeError as e:
            assert_eq("transient empty: non-empty folder survives", "RuntimeError", "RuntimeError")
            assert_true("error says not empty", "not empty" in str(e))
    assert_true("guard consumed the transient search", fake.transient_searches_left == 0)

    # ── Gmail dialect ──
    print("\nGmail dialect:")

    # 1. provider detection
    assert_eq("provider: gmail host", server._provider("imap.gmail.com"), "gmail")
    assert_eq("provider: case-insensitive", server._provider("IMAP.GMAIL.COM"), "gmail")
    assert_eq("provider: icloud host", server._provider("imap.mail.me.com"), "default")
    assert_eq("provider: empty host", server._provider(""), "default")

    # 2. account composition
    orig_accounts_g = server.ACCOUNTS
    server.ACCOUNTS = {"gmail": {"imap_host": "imap.gmail.com", "imap_user": "me@gmail.com",
                                 "imap_password": "gpw", "smtp_user": "me@gmail.com",
                                 "smtp_password": "gpw"}}
    try:
        assert_eq("composition: gmail", 
                  server._provider(server._account_creds("gmail")["imap_host"]), "gmail")
        assert_eq("composition: default stays default",
                  server._provider(server._account_creds("default")["imap_host"]), "default")
    finally:
        server.ACCOUNTS = orig_accounts_g

    # 3-7: write tools against a Gmail account (the default account's host is
    # Gmail's, so the dialect is active).
    orig_host_g = server.IMAP_HOST
    server.IMAP_HOST = "imap.gmail.com"
    try:
        # ── add_labels ──
        print("\nGmail add_labels:")
        fake = FakeGmailStore()
        with with_fake(fake) as f:
            out = server.add_labels(105, ["Notes"])
        assert_eq("result", out, {"uid": 105, "folder": "INBOX",
                                  "added": ["Notes"], "already_labeled": []})
        assert_true("105 carries Notes", "Notes" in fake.messages[105]["labels"])
        assert_true("Notes is a user label", "Notes" in fake.user_labels)
        assert_eq("uid kept", fake.messages[105]["uid"], 105)
        assert_true("105 still in INBOX", "INBOX" in fake.messages[105]["labels"])
        assert_eq("command contract", f.commands, [
            ("select", "INBOX", False),
            ("uid", "FETCH", "105", "(UID)"),
            ("uid", "FETCH", "105", "X-GM-LABELS"),
            ("list",),
            ("create", "Notes"),
            ("uid", "STORE", "105", "+X-GM-LABELS", '"Notes"'),
            ("logout",),
        ])

        # Idempotent: pre-labeled -> already, no STORE.
        fake = FakeGmailStore(messages={
            105: {"uid": 105, "message_id": "<m105@example.com>", "subject": "Hello",
                  "text": "Hello body.", "labels": {"INBOX", "Notes"},
                  "seen": False, "flagged": False},
        }, user_labels={"Notes"})
        with with_fake(fake) as f:
            out = server.add_labels(105, ["Notes"])
        assert_eq("idempotent result", out, {"uid": 105, "folder": "INBOX",
                                             "added": [], "already_labeled": ["Notes"]})
        assert_true("idempotent: no STORE",
                    not any(c[0] == "uid" and c[1] == "STORE" for c in f.commands))

        # Multi: one already, one new.
        fake = FakeGmailStore()
        with with_fake(fake):
            out = server.add_labels(106, ["Taxes", "Notes"])
        assert_eq("multi already", out["already_labeled"], ["Taxes"])
        assert_eq("multi added", out["added"], ["Notes"])
        assert_true("106 carries both", {"Taxes", "Notes"} <= fake.messages[106]["labels"])

        # INBOX mapping: INBOX -> \Inbox, no CREATE.
        fake = FakeGmailStore()
        with with_fake(fake) as f:
            out = server.add_labels(107, ["INBOX"], folder="Taxes")
        assert_eq("INBOX mapping added", out["added"], ["INBOX"])
        assert_true("INBOX mapping: no CREATE",
                    not any(c[0] == "create" for c in f.commands))
        assert_true("INBOX mapping: STORE \Inbox",
                    any(c == ("uid", "STORE", "107", "+X-GM-LABELS", '"\\\\Inbox"')
                        for c in f.commands))
        assert_true("107 gains INBOX", "INBOX" in fake.messages[107]["labels"])

        # Spaced label: the quoted ASTRING round trip (FETCH parses it back
        # into the label set; STORE parses the quoted name in the fake).
        fake = FakeGmailStore(messages={
            108: {"uid": 108, "message_id": "<m108@example.com>", "subject": "Muy",
                  "text": "Muy body.", "labels": {"INBOX", "Muy Importante"},
                  "seen": False, "flagged": False},
        }, user_labels={"Muy Importante"})
        with with_fake(fake):
            out = server.remove_labels(108, ["Muy Importante"])
        assert_eq("spaced label removed", out["removed"], ["Muy Importante"])
        assert_true("spaced label gone", "Muy Importante" not in fake.messages[108]["labels"])

        fake = FakeGmailStore()
        with with_fake(fake):
            out = server.add_labels(105, ["Home Care"])
        assert_eq("spaced label added", out["added"], ["Home Care"])
        assert_true("spaced label created", "Home Care" in fake.user_labels)
        assert_true("spaced label on message", "Home Care" in fake.messages[105]["labels"])

        # Non-ASCII label survives the quote/decode round trip.
        fake = FakeGmailStore()
        with with_fake(fake):
            out = server.add_labels(105, ["Café"])
        assert_eq("unicode label added", out["added"], ["Café"])
        assert_true("unicode label on message", "Café" in fake.messages[105]["labels"])

        # Gmail-managed label names are refused before any IMAP command.
        fake = FakeGmailStore()
        with with_fake(fake):
            try:
                server.add_labels(105, ["[Gmail] Spam"])
                assert_eq("add reserved label raises", "no error", "ValueError")
            except ValueError:
                assert_eq("add reserved label raises", "ValueError", "ValueError")
        assert_true("reserved label: no IMAP command", fake.commands == [])

        # Missing message.
        fake = FakeGmailStore()
        with with_fake(fake):
            try:
                server.add_labels(999, ["Notes"])
                assert_eq("add_labels missing raises", "no error", "RuntimeError")
            except RuntimeError as e:
                assert_eq("add_labels missing raises", "RuntimeError", "RuntimeError")
                assert_true("error names the uid", "999" in str(e))

        # ── remove_labels ──
        print("\nGmail remove_labels:")
        fake = FakeGmailStore()
        with with_fake(fake) as f:
            out = server.remove_labels(106, ["Taxes", "Nope"])
        assert_eq("result", out, {"uid": 106, "folder": "INBOX",
                                  "removed": ["Taxes"], "not_labeled": ["Nope"]})
        assert_true("106 loses Taxes", "Taxes" not in fake.messages[106]["labels"])
        assert_true("no expunge", not any(c == ("expunge",) for c in f.commands))
        assert_true("106 still in INBOX", "INBOX" in fake.messages[106]["labels"])

        fake = FakeGmailStore()
        with with_fake(fake):
            try:
                server.remove_labels(999, ["Taxes"])
                assert_eq("remove_labels missing raises", "no error", "RuntimeError")
            except RuntimeError as e:
                assert_eq("remove_labels missing raises", "RuntimeError", "RuntimeError")
                assert_true("error names the uid", "999" in str(e))

        # ── move_to_junk ──
        print("\nGmail move_to_junk:")
        fake = FakeGmailStore()
        with with_fake(fake) as f:
            out = server.move_to_junk(105)
        assert_eq("result", out, {"moved": True, "uid": 105, "from": "INBOX",
                                  "to": "[Gmail] Spam"})
        assert_eq("105 labels", fake.messages[105]["labels"], {"[Gmail] Spam"})
        assert_true("no create", not any(c[0] == "create" for c in f.commands))
        assert_true("no list (target always exists)",
                    not any(c == ("list",) for c in f.commands))
        assert_eq("command contract", f.commands, [
            ("select", "INBOX", False),
            ("uid", "FETCH", "105", "(UID)"),
            ("uid", "MOVE", "105", "[Gmail] Spam"),
            ("logout",),
        ])

        # ── archive_message ──
        print("\nGmail archive_message:")
        fake = FakeGmailStore()
        with with_fake(fake) as f:
            out = server.archive_message(105)
        assert_eq("result", out, {"moved": True, "uid": 105, "from": "INBOX",
                                  "to": "[Gmail] All Mail"})
        assert_true("105 loses INBOX", "INBOX" not in fake.messages[105]["labels"])
        assert_true("STORE -X-GM-LABELS \Inbox",
                    any(c == ("uid", "STORE", "105", "-X-GM-LABELS", '"\\\\Inbox"')
                        for c in f.commands))
        assert_true("no create", not any(c[0] == "create" for c in f.commands))

        # Not in INBOX.
        fake = FakeGmailStore()
        with with_fake(fake) as f:
            out = server.archive_message(107, folder="Taxes")
        assert_eq("not in inbox result", out, {"moved": False, "uid": 107,
                                               "from": "Taxes", "to": "Taxes",
                                               "reason": "message is not in [Gmail] Inbox; nothing to archive"})
        assert_true("no STORE", not any(c[0] == "uid" and c[1] == "STORE" for c in f.commands))

        # Keeps other labels.
        fake = FakeGmailStore()
        with with_fake(fake):
            out = server.archive_message(106)
        assert_eq("keeps other: moved", out["moved"], True)
        assert_true("keeps Taxes", "Taxes" in fake.messages[106]["labels"])
        assert_true("loses INBOX", "INBOX" not in fake.messages[106]["labels"])

        # ── create_folder / delete_folder ──
        print("\nGmail create_folder / delete_folder:")
        fake = FakeGmailStore()
        with with_fake(fake):
            try:
                server.create_folder("[Gmail] Foo")
                assert_eq("create [Gmail] raises", "no error", "ValueError")
            except ValueError:
                assert_eq("create [Gmail] raises", "ValueError", "ValueError")
            try:
                server.create_folder("[GoogleMail] X")
                assert_eq("create [GoogleMail] raises", "no error", "ValueError")
            except ValueError:
                assert_eq("create [GoogleMail] raises", "ValueError", "ValueError")
            try:
                server.delete_folder("[Gmail] Spam")
                assert_eq("delete [Gmail] Spam raises", "no error", "ValueError")
            except ValueError:
                assert_eq("delete [Gmail] Spam raises", "ValueError", "ValueError")
            try:
                server.delete_folder("INBOX")
                assert_eq("delete INBOX raises", "no error", "ValueError")
            except ValueError:
                assert_eq("delete INBOX raises", "ValueError", "ValueError")

        fake = FakeGmailStore()
        with with_fake(fake):
            server.create_folder("Scratch")
            out = server.delete_folder("Scratch")
        assert_eq("create+delete Scratch", out, {"deleted": "Scratch"})

        fake = FakeGmailStore()
        with with_fake(fake):
            try:
                server.delete_folder("Taxes")  # holds 106 and 107
                assert_eq("non-empty raises", "no error", "RuntimeError")
            except RuntimeError as e:
                assert_eq("non-empty raises", "RuntimeError", "RuntimeError")
                assert_true("error says not empty", "not empty" in str(e))
    finally:
        server.IMAP_HOST = orig_host_g

    # 8. read path against the [Gmail] tree (no code changes — coverage only)
    print("\nGmail read path:")
    GMAIL_LIST_LINES = [b'() "/" "INBOX"', b'() "/" "[Gmail] Sent"',
                        b'() "/" "[Gmail] Drafts"', b'() "/" "[Gmail] Spam"',
                        b'() "/" "[Gmail] Trash"', b'() "/" "[Gmail] All Mail"',
                        b'() "/" "Taxes"']
    fake = FakeIMAP(list_lines=GMAIL_LIST_LINES, unseen={"INBOX": 2})
    with with_fake(fake):
        folders = server.list_folders()
    assert_eq("seven folders", len(folders), 7)
    assert_true("includes All Mail", "[Gmail] All Mail" in [x["name"] for x in folders])
    assert_eq("INBOX unread",
              next(x["unread"] for x in folders if x["name"] == "INBOX"), 2)

    fake = FakeIMAP(uids=[105, 106, 107])
    with with_fake(fake):
        msgs = server.list_messages()
    assert_eq("list_messages uids", [m["uid"] for m in msgs], [107, 106, 105])

    fake = FakeIMAP(uids=[105, 106])
    with with_fake(fake):
        results = server.search_messages(subject="invoice")
    assert_eq("search_messages uids", [m["uid"] for m in results], [106, 105])

    fake = FakeIMAP()
    with with_fake(fake):
        msg = server.read_message(105)
    assert_eq("read_message uid", msg["uid"], 105)
    assert_eq("read_message subject", msg["subject"], "Hello")
    assert_true("read_message body", "plain body" in msg["body"])

    fake = FakeIMAPStore(folders={"INBOX": [
        {"uid": 105, "message_id": "<m105@example.com>", "subject": "Hello"}],
        "[Gmail] Spam": [
            {"uid": 501, "message_id": "<s501@example.com>", "subject": "Spam"}]})
    with with_fake(fake):
        out = server.mark_read(501, folder="[Gmail] Spam")
    assert_eq("mark_read in bracket folder",
              out, {"uid": 501, "folder": "[Gmail] Spam", "read": True})
    assert_true("flag set on bracket-folder message", fake.folders["[Gmail] Spam"][0]["seen"])

    fake = FakeIMAPStore(folders={"INBOX": [
        {"uid": 105, "message_id": "<m105@example.com>", "subject": "Hello"}],
        "[Gmail] Spam": [
            {"uid": 501, "message_id": "<s501@example.com>", "subject": "Spam"}]})
    with with_fake(fake):
        out = server.star(501, folder="[Gmail] Spam")
    assert_eq("star in bracket folder",
              out, {"uid": 501, "folder": "[Gmail] Spam", "starred": True})
    assert_true("flag set on bracket-folder message", fake.folders["[Gmail] Spam"][0]["flagged"])

    # send_message with a Gmail account's SMTP creds.
    orig_smtp_g = server.smtplib.SMTP
    orig_accounts_g2 = server.ACCOUNTS
    server.smtplib.SMTP = FakeSMTP
    server.ACCOUNTS = {"gmail": {"imap_user": "me@gmail.com", "imap_password": "gpw",
                                 "smtp_user": "me@gmail.com", "smtp_password": "gmpw"}}
    try:
        with with_fake(FakeIMAP()):
            server.send_message(to=["a@example.com"], subject="Hi", body="x", account="gmail")
        fake_smtp = FakeSMTP.last
        assert_eq("gmail smtp login", fake_smtp.logged_in, ("me@gmail.com", "gmpw"))
    finally:
        server.smtplib.SMTP = orig_smtp_g
        server.ACCOUNTS = orig_accounts_g2

    # ── tool registration ──
    print("\ntool registration:")
    tools = sorted(t.name for t in server.mcp._tool_manager.list_tools())
    assert_eq("fourteen tools", tools,
              ["add_labels", "archive_message", "create_folder", "delete_folder",
               "list_folders", "list_messages", "mark_read", "move_message",
               "move_to_junk", "read_message", "remove_labels", "search_messages",
               "send_message", "star"])
    for t in server.mcp._tool_manager.list_tools():
        acc = t.parameters.get("properties", {}).get("account", {})
        assert_true(f"{t.name} has optional account param",
                    {"type": "string"} in acc.get("anyOf", [])
                    and acc.get("default") is None
                    and "account" not in t.parameters.get("required", []))

    print(f"\nResults: {passed} passed, {failed} failed")
    return failed == 0


if __name__ == "__main__":
    if run_tests():
        sys.exit(0)
    else:
        sys.exit(1)
