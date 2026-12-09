"""Unit tests for server.py — the five MCP tools with IMAP/SMTP fully mocked.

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

# Structure: multipart/mixed — part 1 text/plain, part 2 text/html, part 3 pdf.
STRUCT_WIRE = (
    b'"(HEADER (CONTENT-TYPE (MULTIPART (MIXED)))) '
    b'(TEXT (PLAIN (CHARSET US-ASCII))) '
    b'(TEXT (HTML (CHARSET US-ASCII))) '
    b'(APPLICATION (PDF (NAME \\"report.pdf\\")))"'
)
STRUCT_DATA = [
    (f"1 (UID 105 FLAGS () BODY[HEADER] {{{len(HDR[105])}}}".encode(), HDR[105]),
    b" BODY[STRUCTURE] " + STRUCT_WIRE + b")",
]
PLAIN_BODY = b"Hello, plain body.\r\n"
PART_DATA = [
    (f"1 (UID 105 BODY[1] {{{len(PLAIN_BODY)}}}".encode(), PLAIN_BODY),
    b")",
]
# Structure with only an HTML text part.
STRUCT_HTML_WIRE = (
    b'"(HEADER (CONTENT-TYPE (MULTIPART (MIXED)))) '
    b'(TEXT (HTML (CHARSET US-ASCII))) '
    b'(APPLICATION (PDF (NAME \\"x.pdf\\")))"'
)
STRUCT_HTML_DATA = [
    (f"1 (UID 105 FLAGS () BODY[HEADER] {{{len(HDR[105])}}}".encode(), HDR[105]),
    b" BODY[STRUCTURE] " + STRUCT_HTML_WIRE + b")",
]
HTML_BODY = b"<html><body><p>Hi <b>there</b></p></body></html>"
PART_HTML_DATA = [
    (f"1 (UID 105 BODY[1] {{{len(HTML_BODY)}}}".encode(), HTML_BODY),
    b")",
]
# Nested: multipart/related (html + image) as part 1, pdf as part 2.
STRUCT_NESTED_WIRE = (
    b'"(HEADER (CONTENT-TYPE (MULTIPART (RELATED)))) '
    b'(MULTIPART (RELATED) (TEXT (HTML (CHARSET US-ASCII))) '
    b'(IMAGE (PNG (NAME \\"img.png\\")))) '
    b'(APPLICATION (PDF (NAME \\"report.pdf\\")))"'
)
STRUCT_NESTED_DATA = [
    (f"1 (UID 105 FLAGS () BODY[HEADER] {{{len(HDR[105])}}}".encode(), HDR[105]),
    b" BODY[STRUCTURE] " + STRUCT_NESTED_WIRE + b")",
]
PART_NESTED_DATA = [
    (f"1 (UID 105 BODY[1.1] {{{len(HTML_BODY)}}}".encode(), HTML_BODY),
    b")",
]


class FakeIMAP:
    """Stands in for imaplib.IMAP4_SSL; records every command it gets."""

    def __init__(self, uids=(), list_lines=LIST_LINES, unseen=None,
                 structure=STRUCT_DATA, part=PART_DATA, list_data=LIST_DATA,
                 reject_colon_snippet=False):
        self.uids = list(uids)
        self.list_lines = list(list_lines)
        self.unseen = unseen or {}
        self.structure = structure
        self.part = part
        self.list_data = list_data
        self.reject_colon_snippet = reject_colon_snippet
        self.commands = []

    def select(self, folder, readonly=False):
        self.commands.append(("select", folder, readonly))
        return ("OK", [b"1"])

    def list(self):
        self.commands.append(("list",))
        return ("OK", self.list_lines)

    def status(self, name, items):
        self.commands.append(("status", name, items))
        return ("OK", [f"(UNSEEN {self.unseen.get(name, 0)})".encode()])

    def uid(self, cmd, *args):
        self.commands.append(("uid", cmd) + args)
        cmd = cmd.upper()
        if cmd == "SEARCH":
            return ("OK", [b" ".join(str(u).encode() for u in self.uids)])
        if cmd == "FETCH":
            spec = args[1]
            if "STRUCTURE" in spec:
                return ("OK", self.structure)
            if re.match(r"BODY\.PEEK\[[\d.]+\]", spec):
                return ("OK", self.part)
            if "<0.500>" in spec:
                return ("OK", build_fetch_data_dot([
                    (1, 105, ["\\Seen"], HDR[105], b"Old body one."),
                    (2, 106, ["\\Flagged"], HDR[106], b"Body two " * 40),
                    (3, 107, [], HDR[107], b"Body three"),
                ]))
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

    def __init__(self, folders=None):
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

    def uid(self, cmd, *args):
        self.commands.append(("uid", cmd) + args)
        cmd = cmd.upper()
        msgs = self.folders.get(self.selected, [])
        if cmd == "SEARCH":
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
            m = next((x for x in msgs if x["uid"] == uid), None)
            if m is None:
                return ("NO", [b"[NONEXISTENT] no such message"])
            m["deleted"] = True
            return ("OK", [f"1 (UID {uid} FLAGS (\\Deleted))".encode()])
        raise AssertionError(f"unexpected uid command: {cmd} {args}")

    def expunge(self):
        self.commands.append(("expunge",))
        self.folders[self.selected] = [
            m for m in self.folders.get(self.selected, []) if not m.get("deleted")
        ]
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

    # ── read_message ──
    print("\nread_message:")
    fake = FakeIMAP()
    with with_fake(fake) as f:
        msg = server.read_message(105)
    assert_eq("uid", msg["uid"], 105)
    assert_eq("subject", msg["subject"], "Hello")
    assert_eq("from", msg["from"], "alice@example.com")
    assert_eq("message_id", msg["message_id"], "<m105@example.com>")
    assert_eq("body (plain preferred)", msg["body"], "Hello, plain body.\r\n")
    assert_eq("is_html", msg["is_html"], False)
    assert_eq("attachment names", msg["attachments"], ["report.pdf"])
    # Fetched the structure, then only the text part — never the pdf.
    specs = [c[3] for c in f.commands if c[0] == "uid" and c[1] == "FETCH"]
    assert_eq("fetch specs", specs,
              ["(UID FLAGS BODY.PEEK[HEADER] BODY.PEEK[STRUCTURE])", "BODY.PEEK[1]"])

    # HTML-only message: tags stripped, is_html True.
    fake = FakeIMAP(structure=STRUCT_HTML_DATA, part=PART_HTML_DATA)
    with with_fake(fake):
        msg = server.read_message(105)
    assert_true("html body has no tags", "<" not in msg["body"])
    assert_true("html text kept", "Hi" in msg["body"] and "there" in msg["body"])
    assert_true("paragraph break kept", "\n" in msg["body"])
    assert_eq("html is_html", msg["is_html"], True)
    assert_eq("html attachment", msg["attachments"], ["x.pdf"])

    # Nested multipart/related: the text part is 1.1 (html), fetched dotted.
    fake = FakeIMAP(structure=STRUCT_NESTED_DATA, part=PART_NESTED_DATA)
    with with_fake(fake) as f:
        msg = server.read_message(105)
    assert_eq("nested part fetched dotted",
              [c[3] for c in f.commands if c[0] == "uid" and c[1] == "FETCH"][1],
              "BODY.PEEK[1.1]")
    assert_eq("nested is_html", msg["is_html"], True)
    assert_true("nested text kept", "Hi" in msg["body"])
    assert_eq("nested attachments", msg["attachments"], ["img.png", "report.pdf"])

    # Not found: imaplib returns [None] when a FETCH matches no messages.
    fake = FakeIMAP(structure=[None], part=[None])
    with with_fake(fake):
        try:
            server.read_message(999)
            assert_eq("not found raises", "no error", "RuntimeError")
        except RuntimeError as e:
            assert_eq("not found raises", "RuntimeError", "RuntimeError")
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

    # _account_creds: default = env vars; config override merges; unknown errors.
    orig_accounts = server.ACCOUNTS
    server.ACCOUNTS = {"work": {"imap_user": "w@icloud.com", "imap_password": "wpw"}}
    try:
        c = server._account_creds("default")
        assert_eq("default creds from env", (c["imap_user"], c["imap_password"]),
                  (server.IMAP_USER, server.IMAP_PASSWORD))
        c = server._account_creds("work")
        assert_eq("work user overridden", c["imap_user"], "w@icloud.com")
        assert_eq("work smtp falls back to env", c["smtp_user"], server.SMTP_USER)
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
        try:
            server._resolve_account("default")
            assert_eq("token: unauthorized raises", "no error", "PermissionError")
        except PermissionError as e:
            assert_eq("token: unauthorized raises", "PermissionError", "PermissionError")
            assert_true("error names the account", "default" in str(e))
        try:
            server._resolve_account(None)  # no account param -> default -> denied
            assert_eq("token: missing account denied", "no error", "PermissionError")
        except PermissionError:
            assert_eq("token: missing account denied", "PermissionError", "PermissionError")
        set_auth(frozenset())  # unknown token: authorized for nothing
        try:
            server._resolve_account("work")
            assert_eq("unknown token: nothing authorized", "no error", "PermissionError")
        except PermissionError:
            assert_eq("unknown token: nothing authorized", "PermissionError", "PermissionError")
    finally:
        set_auth(None)

    # TokenAuthMiddleware: maps the Bearer token onto the ContextVar.
    import asyncio

    async def probe(scope_headers):
        seen = []
        async def inner(scope, receive, send):
            seen.append(server.authorized_accounts.get())
        app = server.TokenAuthMiddleware(inner)
        scope = {"type": "http", "headers": scope_headers}
        await app(scope, None, None)
        return seen[0]

    orig_tokens = server.TOKENS
    server.TOKENS = {"tok-a": frozenset({"work"})}
    try:
        set_auth(None)
        got = asyncio.run(probe([(b"authorization", b"Bearer tok-a")]))
        assert_eq("known token -> authorized set", got, frozenset({"work"}))
        got = asyncio.run(probe([(b"authorization", b"bearer TOK-A")]))
        assert_true("case-insensitive scheme, exact token", got == frozenset())
        got = asyncio.run(probe([(b"authorization", b"Bearer nope")]))
        assert_eq("unknown token -> empty set", got, frozenset())
        got = asyncio.run(probe([]))
        assert_eq("no Authorization -> open (None)", got, None)
        got = asyncio.run(probe([(b"authorization", b"Basic abc")]))
        assert_eq("non-Bearer scheme -> open (None)", got, None)
    finally:
        server.TOKENS = orig_tokens
        set_auth(None)

    # Tools honor the gate before touching IMAP.
    with with_fake(FakeIMAP(uids=[105])) as f:
        set_auth(frozenset({"work"}))
        try:
            server.list_messages()
            assert_eq("gated tool raises", "no error", "PermissionError")
        except PermissionError:
            assert_eq("gated tool raises", "PermissionError", "PermissionError")
        assert_true("no IMAP command issued", f.commands == [])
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
    server.ACCOUNTS = {"work": {"smtp_user": "w@icloud.com", "smtp_password": "wpw"}}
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

    # ── tool registration ──
    print("\ntool registration:")
    tools = sorted(t.name for t in server.mcp._tool_manager.list_tools())
    assert_eq("twelve tools", tools,
              ["add_labels", "archive_message", "create_folder", "delete_folder",
               "list_folders", "list_messages", "move_message", "move_to_junk",
               "read_message", "remove_labels", "search_messages", "send_message"])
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
