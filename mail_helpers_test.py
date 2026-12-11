"""Unit tests for mail_helpers.py.

No network — IMAP responses are hand-built byte streams.

Usage:
    python mail_helpers_test.py
"""
import sys
sys.path.insert(0, ".")

from mail_helpers import (
    parse_list_line,
    parse_status_unseen,
    parse_fetch_stream,
    parse_fetch_payload,
    parse_label_list,
    rebuild_fetch_stream,
    parse_headers,
    make_snippet,
    decode_body,
    strip_html,
    parse_structure,
    text_part_index,
    text_part_subtype,
    text_part_charset,
    attachment_names,
    decode_cte,
    walk_parts,
    preferred_text_part,
    attachment_fnames,
    part_content,
)


def build_fetch_data(entries):
    """Build imaplib-shaped FETCH data: (line, literal) tuples + trailer bytes.

    entries: list of (seq, uid, flags, header_bytes, text_bytes)
    """
    data = []
    for seq, uid, flags, hdr, txt in entries:
        flags_str = " ".join(flags)
        data.append((f"{seq} (UID {uid} FLAGS ({flags_str}) BODY[HEADER] {{{len(hdr)}}}".encode(), hdr))
        data.append((f" BODY[TEXT]<0:500> {{{len(txt)}}}".encode(), txt))
        data.append(b")")
    return data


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

    # ── parse_list_line ──
    print("parse_list_line:")
    d = parse_list_line(b'() "/" "INBOX"')
    assert_eq("INBOX name", d["name"], "INBOX")
    assert_eq("INBOX flags", d["flags"], [])
    assert_eq("delimiter", d["delimiter"], "/")

    d = parse_list_line(b'(\\HasNoChildren) "/" "Sent Messages"')
    assert_eq("quoted name with space", d["name"], "Sent Messages")
    assert_eq("flags parsed", d["flags"], ["\\HasNoChildren"])

    d = parse_list_line(b'(\\Noselect) "/" "Archive"')
    assert_eq("Noselect flag", d["flags"], ["\\Noselect"])

    d = parse_list_line(b'() "/" "Old\\"Folder"')
    assert_eq("escaped quote in name", d["name"], 'Old"Folder')

    # ── parse_status_unseen ──
    print("\nparse_status_unseen:")
    assert_eq("unseen 5", parse_status_unseen(b"(UNSEEN 5)"), 5)
    assert_eq("unseen 0", parse_status_unseen(b"(UNSEEN 0)"), 0)
    assert_eq("no unseen", parse_status_unseen(b"(MESSAGES 100)"), None)

    # ── rebuild_fetch_stream + parse_fetch_stream + parse_fetch_payload ──
    print("\nrebuild_fetch_stream / parse_fetch_stream / parse_fetch_payload:")
    hdr1 = b"From: a@example.com\r\nSubject: Hello\r\nDate: Mon, 1 Jun 2026 10:00:00 +0000\r\n"
    hdr2 = b"From: b@example.com\r\nSubject: World\r\n"
    txt1 = b"Hello there\nThis is the body."
    txt2 = b"Second body"
    data = build_fetch_data([
        (3, 105, ["\\Seen"], hdr1, txt1),
        (4, 106, [], hdr2, txt2),
    ])
    stream = rebuild_fetch_stream(data)
    records = parse_fetch_stream(stream)
    assert_eq("two records", len(records), 2)
    assert_eq("message numbers", [r["message_no"] for r in records], [3, 4])

    p1 = parse_fetch_payload(records[0]["payload"])
    assert_eq("uid 1", p1["uid"], 105)
    assert_eq("flags 1", p1["flags"], ["\\Seen"])
    assert_eq("header 1", p1["items"]["BODY[HEADER]"], hdr1)
    assert_eq("text 1", p1["items"]["BODY[TEXT]<0:500>"], txt1)

    p2 = parse_fetch_payload(records[1]["payload"])
    assert_eq("uid 2", p2["uid"], 106)
    assert_eq("flags 2 (empty)", p2["flags"], [])
    assert_eq("text 2", p2["items"]["BODY[TEXT]<0:500>"], txt2)

    # A body containing a fake FETCH record must not confuse the parser.
    evil = b"* 99 FETCH (UID 777 FLAGS () BODY[HEADER] {5}\r\nfake)\r\n"
    stream2 = rebuild_fetch_stream(build_fetch_data([(1, 10, [], b"Subject: x\r\n", evil)]))
    records2 = parse_fetch_stream(stream2)
    assert_eq("evil literal: one record", len(records2), 1)
    p = parse_fetch_payload(records2[0]["payload"])
    assert_eq("evil literal: uid", p["uid"], 10)
    assert_eq("evil literal: body intact", p["items"]["BODY[TEXT]<0:500>"], evil)

    # A literal spanning the 500-byte cap boundary and containing CRLF.
    big = b"x\r\n" * 250  # 750 bytes
    stream3 = rebuild_fetch_stream(build_fetch_data([(1, 1, [], b"Subject: y\r\n", big)]))
    p3 = parse_fetch_payload(parse_fetch_stream(stream3)[0]["payload"])
    assert_eq("big literal length", len(p3["items"]["BODY[TEXT]<0:500>"]), 750)
    assert_eq("big literal content", p3["items"]["BODY[TEXT]<0:500>"], big)

    # Raw wire form (with `* N FETCH` framing) still parses.
    raw = b"* 7 FETCH (UID 42 FLAGS () BODY[HEADER] {5}\r\nhello)\r\n"
    praw = parse_fetch_payload(parse_fetch_stream(raw)[0]["payload"])
    assert_eq("raw wire form uid", praw["uid"], 42)
    assert_eq("raw wire form header", praw["items"]["BODY[HEADER]"], b"hello")

    # No literals at all (FLAGS-only fetch).
    flags_only = [b"1 (UID 9 FLAGS (\\Seen))"]
    pfo = parse_fetch_payload(parse_fetch_stream(rebuild_fetch_stream(flags_only))[0]["payload"])
    assert_eq("flags-only uid", pfo["uid"], 9)
    assert_eq("flags-only flags", pfo["flags"], ["\\Seen"])

    # ── parse_label_list ──
    print("\nparse_label_list:")
    assert_eq("atoms", parse_label_list(b"\\Inbox Important"),
              ["\\Inbox", "Important"])
    assert_eq("quoted with space", parse_label_list(b'"Muy Importante" foo'),
              ["Muy Importante", "foo"])
    assert_eq("escaped quote", parse_label_list(b'"a\\"b"'), ['a"b'])
    assert_eq("escaped backslash", parse_label_list(b'"a\\\\b"'), ["a\\b"])
    assert_eq("empty -> []", parse_label_list(b""), [])
    assert_eq("whitespace-only -> []", parse_label_list(b"   "), [])
    assert_eq("whitespace-padded", parse_label_list(b"  \\Inbox  foo  "),
              ["\\Inbox", "foo"])
    assert_eq("str input", parse_label_list('\\Inbox "Muy Importante"'),
              ["\\Inbox", "Muy Importante"])

    # ── parse_headers ──
    print("\nparse_headers:")
    h = parse_headers(
        b"From: Alice <alice@example.com>\r\n"
        b"To: bob@example.com\r\n"
        b"Cc: carol@example.com\r\n"
        b"Subject: =?UTF-8?B?TWVldGluZyBub3RlcyDigJQgUTM?=\r\n"
        b"Date: Mon, 1 Jun 2026 10:00:00 +0000\r\n"
        b"Message-Id: <abc123@example.com>\r\n"
    )
    assert_eq("from", h["From"], "Alice <alice@example.com>")
    assert_eq("to", h["To"], "bob@example.com")
    assert_eq("cc", h["Cc"], "carol@example.com")
    assert_eq("encoded subject decoded", h["Subject"], "Meeting notes — Q3")
    assert_eq("date", h["Date"], "Mon, 1 Jun 2026 10:00:00 +0000")
    assert_eq("message-id", h["Message-Id"], "<abc123@example.com>")
    assert_eq("empty headers", parse_headers(b""), {})

    # ── make_snippet ──
    print("\nmake_snippet:")
    assert_eq("short", make_snippet("Hi there"), "Hi there")
    assert_eq("whitespace collapsed", make_snippet("a\n\n  b\t\nc"), "a b c")
    long = "a" * 400
    s = make_snippet(long)
    assert_eq("truncated length", len(s), 301)  # 300 + ellipsis
    assert_eq("ends with ellipsis", s.endswith("…"), True)
    assert_eq("empty", make_snippet(""), "")

    # ── decode_body ──
    print("\ndecode_body:")
    assert_eq("utf-8", decode_body("héllo".encode()), "héllo")
    assert_eq("latin-1 fallback", decode_body(b"caf\xe9"), "café")
    assert_eq("charset param", decode_body("héllo".encode("latin-1"), "latin-1"), "héllo")
    assert_eq("unknown charset falls through", decode_body(b"\xff\xfe", "no-such-charset"), "\u00ff\u00fe")

    # ── strip_html ──
    print("\nstrip_html:")
    out = strip_html("<html><head><style>p{color:red}</style></head><body>"
                     "<script>evil()</script><p>Hello <b>world</b></p><br/>Line two</body></html>")
    assert_eq("script dropped", "evil" in out, False)
    assert_eq("style dropped", "color:red" in out, False)
    assert_eq("tags stripped", "<" in out, False)
    assert_eq("text kept", "Hello" in out and "world" in out and "Line two" in out, True)
    assert_eq("br becomes newline", strip_html("a<br/>b"), "a\nb")
    assert_eq("entities", strip_html("&amp; &lt;"), "& <")
    assert_eq("empty", strip_html(""), "")

    # ── parse_structure ──
    print("\nparse_structure:")
    struct = b'"(HEADER (CONTENT-TYPE (TEXT (PLAIN (CHARSET US-ASCII))))) ' \
             b'(TEXT (PLAIN (CHARSET US-ASCII))) ' \
             b'(APPLICATION (PDF (NAME \\"report.pdf\\")))"'
    parts = parse_structure(struct)
    assert_eq("three parts", len(parts), 3)
    assert_eq("part 0 is HEADER", parts[0].startswith("(HEADER"), True)
    assert_eq("part 1 is TEXT", parts[1].startswith("(TEXT"), True)
    assert_eq("part 2 is APPLICATION", parts[2].startswith("(APPLICATION"), True)
    assert_eq("escaped name unescaped", 'NAME "report.pdf"' in parts[2], True)

    # No HEADER pseudo-part (defensive).
    parts2 = parse_structure(b'"(TEXT (PLAIN))"')
    assert_eq("no HEADER part", len(parts2), 1)

    # ── text_part_index / subtype / charset ──
    print("\ntext_part_index / text_part_subtype / text_part_charset:")
    s_plain = b'"(HEADER (...)) (TEXT (PLAIN (CHARSET UTF-8))) (APPLICATION (PDF (NAME "a.pdf")))"'
    assert_eq("plain only -> part 1", text_part_index(s_plain), "1")
    assert_eq("plain subtype", text_part_subtype(s_plain, "1"), "plain")
    assert_eq("plain charset", text_part_charset(s_plain, "1"), "UTF-8")

    s_mixed = b'"(HEADER (...)) (TEXT (HTML (CHARSET US-ASCII))) (TEXT (PLAIN (CHARSET ISO-8859-1)))"'
    assert_eq("mixed -> prefer plain (part 2)", text_part_index(s_mixed), "2")
    assert_eq("html subtype", text_part_subtype(s_mixed, "1"), "html")
    assert_eq("plain charset 2", text_part_charset(s_mixed, "2"), "ISO-8859-1")

    s_html = b'"(HEADER (...)) (TEXT (HTML)) (APPLICATION (PDF))"'
    assert_eq("html only -> part 1", text_part_index(s_html), "1")

    s_no_text = b'"(HEADER (...)) (APPLICATION (PDF (NAME "x.pdf"))) (IMAGE (PNG))"'
    assert_eq("no text part -> None", text_part_index(s_no_text), None)

    # Nested: multipart/related (html + image) — the text part is 1.1.
    s_related = (
        b'"(HEADER (CONTENT-TYPE (MULTIPART (RELATED)))) '
        b'(MULTIPART (RELATED) (TEXT (HTML (CHARSET US-ASCII))) '
        b'(IMAGE (PNG (NAME \\"img.png\\"))))"'
    )
    assert_eq("related -> nested html 1.1", text_part_index(s_related), "1.1")
    assert_eq("related nested subtype", text_part_subtype(s_related, "1.1"), "html")
    assert_eq("related nested charset", text_part_charset(s_related, "1.1"), "US-ASCII")

    # Nested: mixed > alternative (html, plain) — prefer the plain 1.2.
    s_alt = (
        b'"(HEADER (...)) (MULTIPART (MIXED) (TEXT (HTML)) '
        b'(TEXT (PLAIN (CHARSET UTF-8))))"'
    )
    assert_eq("alternative -> prefer plain 1.2", text_part_index(s_alt), "1.2")
    assert_eq("alternative nested charset", text_part_charset(s_alt, "1.2"), "UTF-8")

    # ── attachment_names ──
    print("\nattachment_names:")
    assert_eq("one attachment", attachment_names(s_plain), ["a.pdf"])
    assert_eq("two attachments",
              attachment_names(b'"(HEADER (...)) (TEXT (PLAIN)) (APPLICATION (PDF (NAME "a.pdf"))) (APPLICATION (OCTET-STREAM (NAME b.bin)))"'),
              ["a.pdf", "b.bin"])
    assert_eq("no attachments", attachment_names(s_mixed), [])
    assert_eq("empty structure", attachment_names(b""), [])
    assert_eq("nested attachments", attachment_names(s_related), ["img.png"])

    # Unbalanced paren inside a quoted filename must not break the split.
    s_paren = (
        b'"(HEADER (...)) (APPLICATION (PDF (NAME \\"file (draft.pdf\\"))) '
        b'(TEXT (PLAIN))"'
    )
    assert_eq("paren filename: parts split", len(parse_structure(s_paren)), 3)
    assert_eq("paren filename: name", attachment_names(s_paren), ["file (draft.pdf"])
    assert_eq("paren filename: text part still found", text_part_index(s_paren), "2")

    # Two such attachments: both names survive.
    s_paren2 = (
        b'"(HEADER (...)) (APPLICATION (PDF (NAME \\"a (1).pdf\\"))) '
        b'(APPLICATION (PDF (NAME \\"b (2).pdf\\")))"'
    )
    assert_eq("two paren filenames", attachment_names(s_paren2), ["a (1).pdf", "b (2).pdf"])

    # ── decode_cte ──
    print("\ndecode_cte:")
    assert_eq("qp decode", decode_cte(b"Hello=20world\r\n", "quoted-printable"),
              b"Hello world\r\n")
    assert_eq("qp soft line break", decode_cte(b"abc=\r\ndef", "quoted-printable"),
              b"abcdef")
    assert_eq("b64 decode", decode_cte(b"SGVsbG8=", "base64"), b"Hello")
    assert_eq("b64 with newline", decode_cte(b"SGVsbG8=\n", "base64"), b"Hello")
    assert_eq("7bit passthrough", decode_cte(b"raw", "7bit"), b"raw")
    assert_eq("none passthrough", decode_cte(b"raw", None), b"raw")

    # ── walk_parts / preferred_text_part / attachment_fnames ──
    print("\nwalk_parts / preferred_text_part / attachment_fnames:")
    from email import message_from_bytes
    sample = (
        b"Subject: s\r\n"
        b"MIME-Version: 1.0\r\n"
        b'Content-Type: multipart/mixed; boundary="B"\r\n'
        b"\r\n"
        b"--B\r\n"
        b"Content-Type: text/html; charset=utf-8\r\n"
        b"\r\n"
        b"<p>one</p>\r\n"
        b"--B\r\n"
        b"Content-Type: text/plain; charset=us-ascii\r\n"
        b"\r\n"
        b"two\r\n"
        b"--B\r\n"
        b'Content-Type: application/pdf; name="a.pdf"\r\n'
        b"\r\n"
        b"%PDF\r\n"
        b"--B--\r\n"
    )
    msg = message_from_bytes(sample)
    parts = walk_parts(msg)
    assert_eq("three leaf parts", [no for no, _ in parts], ["1", "2", "3"])
    pref = preferred_text_part(msg)
    assert_eq("prefers plain over html", pref.get_payload(), "two")
    assert_eq("attachment names", attachment_fnames(msg), ["a.pdf"])

    # Nested multipart/related: numbers follow the MIME tree.
    nested = (
        b"MIME-Version: 1.0\r\n"
        b'Content-Type: multipart/alternative; boundary="A"\r\n'
        b"\r\n"
        b"--A\r\n"
        b'Content-Type: multipart/related; boundary="R"\r\n'
        b"\r\n"
        b"--R\r\n"
        b"Content-Type: text/html\r\n"
        b"\r\n"
        b"<p>h</p>\r\n"
        b"--R\r\n"
        b'Content-Type: image/png; name="img.png"\r\n'
        b"\r\n"
        b"PNG\r\n"
        b"--R--\r\n"
        b"--A\r\n"
        b"Content-Type: text/plain\r\n"
        b"\r\n"
        b"t\r\n"
        b"--A--\r\n"
    )
    nmsg = message_from_bytes(nested)
    assert_eq("nested numbers", [no for no, _ in walk_parts(nmsg)],
              ["1.1", "1.2", "2"])
    assert_eq("nested prefers plain (2)", preferred_text_part(nmsg).get_payload(),
              "t")
    assert_eq("nested attachment", attachment_fnames(nmsg), ["img.png"])

    # Simple message: one leaf, empty part number.
    simple = message_from_bytes(b"Content-Type: text/plain\r\n\r\nbody")
    assert_eq("simple walk", [no for no, _ in walk_parts(simple)], [""])
    assert_true("simple preferred", preferred_text_part(simple) is not None)

    # No text part.
    no_text = message_from_bytes(
        b'Content-Type: application/pdf; name="x.pdf"\r\n\r\nPDF')
    assert_eq("no text part", preferred_text_part(no_text), None)
    assert_eq("its name listed", attachment_fnames(no_text), ["x.pdf"])

    # HTML-only: the html part is the fallback.
    html_only = message_from_bytes(
        b'Content-Type: multipart/mixed; boundary="B"\r\n\r\n'
        b"--B\r\nContent-Type: text/html\r\n\r\n<p>x</p>\r\n--B--\r\n")
    assert_eq("html fallback", preferred_text_part(html_only).get_content_type(),
              "text/html")

    # ── part_content ──
    print("\npart_content:")
    assert_eq("qp content", part_content(b"plain=20text\r\n", "quoted-printable",
                                         "us-ascii"), "plain text\r\n")
    assert_eq("b64 content", part_content(b"SGVsbG8=", "base64", "us-ascii"),
              "Hello")
    assert_eq("raw passthrough", part_content(b"just text", None, None),
              "just text")
    # Server that prepends the part's headers: parsed and stripped.
    raw_hdrs = (b"Content-Type: text/plain; charset=us-ascii\r\n"
                b"Content-Transfer-Encoding: quoted-printable\r\n"
                b"\r\nwith=20headers\r\n")
    assert_eq("part headers stripped", part_content(raw_hdrs, None, None),
              "with headers\r\n")
    # Empty part.
    assert_eq("empty content", part_content(b"", "quoted-printable", None), "")

    print(f"\nResults: {passed} passed, {failed} failed")
    return failed == 0


if __name__ == "__main__":
    if run_tests():
        sys.exit(0)
    else:
        sys.exit(1)
