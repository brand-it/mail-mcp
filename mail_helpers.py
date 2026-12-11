"""Helpers for parsing IMAP responses and mail messages.

Pure functions over bytes/strings — no network. Everything here is unit
tested in mail_helpers_test.py.
"""
import base64
import html as _html
import quopri
import re
from email import message_from_bytes
from email.header import decode_header, make_header

# ── IMAP LIST / STATUS parsing ─────────────────────────────────────────────────

def parse_list_line(line: bytes | str) -> dict:
    """Parse an IMAP LIST response line.

    e.g. b'() "/" "INBOX"' or b'\\HasNoChildren "/" "Sent Messages"'
    -> {"name": "INBOX", "flags": [], "delimiter": "/"}
    """
    if isinstance(line, bytes):
        line = line.decode("ascii", "replace")
    line = line.strip()
    m = re.match(r'^\((?P<flags>[^)]*)\)\s+(?P<delim>\S+)\s*(?P<name>.*)$', line)
    if not m:
        raise ValueError(f"Unparseable LIST line: {line!r}")
    name = m.group("name").strip()
    if len(name) >= 2 and name.startswith('"') and name.endswith('"'):
        name = name[1:-1].replace('\\"', '"').replace("\\\\", "\\")
    return {
        "name": name,
        "flags": m.group("flags").split(),
        "delimiter": m.group("delim").strip('"'),
    }


def parse_status_unseen(line: bytes | str) -> int | None:
    """b'(UNSEEN 5)' -> 5; None when the server reports no UNSEEN count."""
    if isinstance(line, bytes):
        line = line.decode("ascii", "replace")
    m = re.search(r"UNSEEN\s+(\d+)", line, re.IGNORECASE)
    return int(m.group(1)) if m else None


# ── IMAP UID FETCH parsing ─────────────────────────────────────────────────────

def parse_fetch_stream(stream: bytes) -> list[dict]:
    """Split a FETCH response stream into per-message records.

    The stream is a concatenation of `<n> FETCH (...)` records, either raw
    wire form (`* 3 FETCH (...)`) or the imaplib-rebuilt form (`3 (...)`,
    see rebuild_fetch_stream). Returns [{"message_no": int, "payload":
    bytes}, ...] where payload is the content between the record's outer
    parens. Literals ({N} followed by N bytes) and quoted strings are
    consumed, not treated as structure.
    """
    records = []
    pos = 0
    n = len(stream)
    while pos < n:
        m = re.match(rb"[ \t\r\n]*(?:\* )?(\d+)(?: FETCH)? \(", stream[pos:])
        if not m:
            break
        start = pos + m.end()
        depth = 1
        p = start
        while p < n and depth > 0:
            c = stream[p:p + 1]
            if c == b"{":
                lm = re.match(rb"\{(\d+)\}\r?\n", stream[p:])
                if lm:
                    p += lm.end() + int(lm.group(1))
                    continue
            if c == b'"':
                q = p + 1
                while q < n:
                    if stream[q:q + 1] == b"\\":
                        q += 2
                        continue
                    if stream[q:q + 1] == b'"':
                        break
                    q += 1
                p = q + 1
                continue
            if c == b"(":
                depth += 1
            elif c == b")":
                depth -= 1
            p += 1
        records.append({"message_no": int(m.group(1)), "payload": stream[start:p - 1]})
        pos = p
    return records


def rebuild_fetch_stream(data) -> bytes:
    """Rebuild the wire stream from imaplib's FETCH response data list.

    imaplib returns each FETCH response as a list whose elements are either
    bytes (a line) or a (line, literal_bytes) tuple: the line up to the {N}
    marker and the N literal bytes, with CRLF stripped. Re-adding the CRLF
    imaplib consumed restores the original stream for parse_fetch_stream.
    """
    out = []
    for item in data:
        if item is None:
            continue  # imaplib returns [None] when a FETCH matches nothing
        if isinstance(item, tuple):
            line, literal = item
            out.append(line + b"\r\n" + literal)
        else:
            out.append(bytes(item) + b"\r\n")
    return b"".join(out)


def parse_fetch_payload(payload: bytes) -> dict:
    """Parse one FETCH payload (the content between the record's outer parens).

    Returns {"uid": int|None, "flags": [str], "items": {item_name: bytes}}.
    Handles UID, FLAGS, literal body items (BODY[HEADER], BODY[TEXT]<0:500>,
    BODY[n], ...) and quoted-string items (BODY[STRUCTURE]).
    """
    uid = None
    flags: list[str] = []
    items: dict[str, bytes] = {}
    i = 0
    n = len(payload)
    label: bytes | None = None
    while i < n:
        c = payload[i:i + 1]
        if c in (b" ", b"\t", b"\r", b"\n"):
            i += 1
            continue
        if c == b"{":
            lm = re.match(rb"\{(\d+)\}\r?\n", payload[i:])
            if lm:
                lit_len = int(lm.group(1))
                start = i + lm.end()
                key = label.decode("ascii", "replace") if label else ""
                if key:
                    items[key] = payload[start:start + lit_len]
                i = start + lit_len
                label = None
                continue
            i += 1
            continue
        if c == b'"':
            q = i + 1
            while q < n:
                if payload[q:q + 1] == b"\\":
                    q += 2
                    continue
                if payload[q:q + 1] == b'"':
                    break
                q += 1
            key = label.decode("ascii", "replace") if label else ""
            if key:
                items[key] = payload[i + 1:q]  # keep escapes; unescape at use
            label = None
            i = q + 1
            continue
        if c == b"(":
            depth = 1
            j = i + 1
            while j < n and depth > 0:
                if payload[j:j + 1] == b"(":
                    depth += 1
                elif payload[j:j + 1] == b")":
                    depth -= 1
                j += 1
            content = payload[i + 1:j - 1]
            key = label.decode("ascii", "replace") if label else ""
            if key == "FLAGS":
                flags = content.decode("ascii", "replace").split()
            elif key:
                items[key] = content
            label = None
            i = j
            continue
        # atom
        j = i
        while j < n and payload[j:j + 1] not in (b" ", b"\t", b"(", b")", b"{", b'"'):
            j += 1
        if j == i:
            i += 1  # stray character (e.g. a top-level ')'); never loop
            continue
        atom = payload[i:j]
        if label is None:
            label = atom
        else:
            key = label.decode("ascii", "replace")
            if key == "UID":
                uid = int(atom)
            else:
                items[key] = atom
            label = None
        i = j
    return {"uid": uid, "flags": flags, "items": items}


def parse_label_list(raw: bytes | str) -> list[str]:
    """X-GM-LABELS content -> label names (ASTRINGs: atoms or quoted strings).

    e.g. b'\\Inbox "Muy Importante" foo' -> ["\\Inbox", "Muy Importante", "foo"].
    Empty / whitespace-only input -> [].
    """
    if isinstance(raw, bytes):
        raw = raw.decode("ascii", "replace")
    labels: list[str] = []
    i = 0
    n = len(raw)
    while i < n:
        c = raw[i]
        if c in " \t\r\n":
            i += 1
            continue
        if c == '"':
            q = i + 1
            buf: list[str] = []
            while q < n:
                ch = raw[q]
                if ch == "\\" and q + 1 < n:
                    buf.append(raw[q + 1])
                    q += 2
                    continue
                if ch == '"':
                    break
                buf.append(ch)
                q += 1
            labels.append("".join(buf))
            i = q + 1
            continue
        j = i
        while j < n and raw[j] not in " \t\r\n":
            j += 1
        labels.append(raw[i:j])
        i = j
    return labels


# ── Message headers ────────────────────────────────────────────────────────────

HEADER_FIELDS = ("From", "To", "Cc", "Subject", "Date", "Message-Id")


def parse_headers(header_bytes: bytes) -> dict:
    """Parse raw header bytes into a dict of the common fields (decoded)."""
    if not header_bytes:
        return {}
    msg = message_from_bytes(header_bytes)
    out = {}
    for field in HEADER_FIELDS:
        value = msg.get(field)
        if value:
            out[field] = _decode_header(value)
    return out


def _decode_header(value: str) -> str:
    """Decode RFC 2047 encoded-words (=?UTF-8?B?...?=) when present."""
    try:
        return str(make_header(decode_header(value)))
    except Exception:
        return value


# ── Snippets / body text ───────────────────────────────────────────────────────

def make_snippet(text: str, max_len: int = 300) -> str:
    """Collapse whitespace and truncate to ~max_len characters."""
    text = re.sub(r"\s+", " ", text or "").strip()
    if len(text) <= max_len:
        return text
    return text[:max_len].rstrip() + "…"


def decode_body(raw: bytes, charset: str | None = None) -> str:
    """Decode a body part's bytes, trying the given charset then common ones."""
    for cs in (charset, "utf-8", "latin-1"):
        if not cs:
            continue
        try:
            return raw.decode(cs)
        except (UnicodeDecodeError, LookupError):
            continue
    return raw.decode("utf-8", "replace")


def strip_html(html_text: str) -> str:
    """Crude HTML to text: drop script/style blocks, tags; unescape entities."""
    text = re.sub(r"(?is)<(script|style)\b.*?</\1>", " ", html_text or "")
    text = re.sub(r"(?is)<br\s*/?>", "\n", text)
    text = re.sub(r"(?s)</p>", "\n", text)
    text = re.sub(r"(?s)<[^>]+>", " ", text)
    return _html.unescape(text)


# ── BODY[STRUCTURE] parsing ────────────────────────────────────────────────────

def _skip_quoted(s: str, i: int) -> int:
    """s[i] == '"': return the index just past the closing quote."""
    j = i + 1
    n = len(s)
    while j < n:
        if s[j] == "\\":
            j += 2
            continue
        if s[j] == '"':
            break
        j += 1
    return j + 1


def _top_groups(s: str) -> list[str]:
    """Top-level parenthesized groups within s, quote-aware (a quoted
    filename may contain unbalanced parens)."""
    groups = []
    i = 0
    n = len(s)
    while i < n:
        c = s[i]
        if c == '"':
            i = _skip_quoted(s, i)
        elif c == "(":
            depth = 1
            j = i + 1
            while j < n and depth > 0:
                if s[j] == '"':
                    j = _skip_quoted(s, j)
                    continue
                if s[j] == "(":
                    depth += 1
                elif s[j] == ")":
                    depth -= 1
                j += 1
            groups.append(s[i:j])
            i = j
        else:
            i += 1
    return groups


def parse_structure(structure_bytes: bytes) -> list[str]:
    """Parse a BODY[STRUCTURE] value into the top-level part specs.

    The server wraps the structure in a quoted string:
        "(HEADER (...)) (TEXT (PLAIN (CHARSET US-ASCII))) (APPLICATION (PDF (NAME \"x.pdf\")))"
    Returns the top-level element strings, e.g.
        ["(HEADER (...))", "(TEXT (...))", "(APPLICATION (...))"]
    parts[0] is the HEADER pseudo-part; the rest are the MIME parts, whose
    part numbers match BODY.PEEK[n] (see text_part_index).
    """
    s = structure_bytes.decode("utf-8", "replace").strip()
    if len(s) >= 2 and s.startswith('"') and s.endswith('"'):
        s = s[1:-1]
    # Unescape either way: the fetch-payload parser hands us the content
    # between the outer quotes (still escaped); direct callers may pass
    # the quoted form.
    s = s.replace('\\"', '"').replace("\\\\", "\\")
    return _top_groups(s)


def _part_offset(parts: list[str]) -> int:
    """0 when parts[0] is the HEADER pseudo-part, else 1."""
    return 0 if parts and parts[0].startswith("(HEADER") else 1


def _part_type(spec: str) -> str:
    """'TEXT' | 'MULTIPART' | 'APPLICATION' | ... for a part spec."""
    m = re.match(r"\(\s*(\w+)", spec)
    return m.group(1).upper() if m else ""


def _part_subtype(spec: str) -> str:
    """'PLAIN' | 'HTML' | 'ALTERNATIVE' | 'PDF' | ... for a part spec."""
    m = re.match(r"\(\s*\w+\s*\(\s*(\w+)", spec)
    return m.group(1).upper() if m else ""


def _find_part(structure_bytes: bytes, part_no) -> str | None:
    """Resolve a (possibly dotted) part number to its spec string, or None."""
    parts = parse_structure(structure_bytes)
    if not parts:
        return None
    segs = str(part_no).split(".")
    idx = int(segs[0]) - _part_offset(parts)
    if idx < 0 or idx >= len(parts):
        return None
    spec = parts[idx]
    for s in segs[1:]:
        children = _top_groups(spec[1:-1])
        start = 1 if _part_type(spec) == "MULTIPART" else 0
        # For multipart, children[0] is the subtype group, so part n is
        # children[n]; for a plain part, part n is children[n-1].
        k = int(s) if start else int(s) - 1
        if k < start or k >= len(children):
            return None
        spec = children[k]
    return spec


def _collect_text_parts(spec: str, part_no: str, out: list) -> None:
    """Collect (part_no, subtype) for every text part under spec, walking
    nested multipart/alternative and multipart/related."""
    t = _part_type(spec)
    if t == "TEXT":
        out.append((part_no, _part_subtype(spec)))
    elif t == "MULTIPART":
        children = _top_groups(spec[1:-1])[1:]  # skip the subtype group
        for k, child in enumerate(children, 1):
            _collect_text_parts(child, f"{part_no}.{k}", out)


def text_part_index(structure_bytes: bytes) -> str | None:
    """Part number (possibly dotted, e.g. '1.2') of the preferred text part,
    or None. Prefers text/plain, else the first text/* part. The number
    matches the spec for BODY.PEEK[n].
    """
    parts = parse_structure(structure_bytes)
    if not parts:
        return None
    offset = _part_offset(parts)
    candidates: list[tuple[str, str]] = []
    for idx, part in enumerate(parts):
        if part.startswith("(HEADER"):
            continue
        _collect_text_parts(part, str(idx + offset), candidates)
    for no, sub in candidates:
        if sub == "PLAIN":
            return no
    return candidates[0][0] if candidates else None


def text_part_subtype(structure_bytes: bytes, part_no) -> str:
    """'plain' | 'html' | 'text' for the given part number."""
    spec = _find_part(structure_bytes, part_no)
    if not spec:
        return "text"
    sub = _part_subtype(spec).lower()
    return sub if sub in ("plain", "html") else "text"


def text_part_charset(structure_bytes: bytes, part_no) -> str | None:
    """CHARSET of the given part, or None."""
    spec = _find_part(structure_bytes, part_no)
    if not spec:
        return None
    m = re.search(r"CHARSET\s+([A-Za-z0-9._-]+)", spec, re.IGNORECASE)
    return m.group(1) if m else None


def _collect_names(spec: str, out: list) -> None:
    t = _part_type(spec)
    if t == "MULTIPART":
        # A multipart part's own parameters live in the subtype group only;
        # the children are separate parts.
        groups = _top_groups(spec[1:-1])
        scope = groups[0] if groups else ""
        for child in groups[1:]:
            _collect_names(child, out)
    else:
        scope = spec
    m = re.search(r'\bNAME\s+"([^"]*)"', scope) or re.search(r"\bNAME\s+([A-Za-z0-9._-]+)", scope)
    if m:
        out.append(m.group(1))


def attachment_names(structure_bytes: bytes) -> list[str]:
    """Attachment filenames from a BODY[STRUCTURE] value (content not fetched)."""
    names: list[str] = []
    for part in parse_structure(structure_bytes):
        if part.startswith("(HEADER"):
            continue
        _collect_names(part, names)
    return names


# ── MIME structure from raw message bytes ─────────────────────────────────────

def decode_cte(raw: bytes, cte: str | None) -> bytes:
    """Decode a part's content per its Content-Transfer-Encoding.

    quoted-printable and base64 are decoded; anything else (7bit, 8bit,
    binary, or none) is returned as-is.
    """
    cte = (cte or "").strip().lower()
    if cte == "quoted-printable":
        return quopri.decodestring(raw)
    if cte == "base64":
        return base64.b64decode(raw, validate=False)
    return raw


def walk_parts(msg) -> list[tuple[str, object]]:
    """Leaf parts of a parsed message, in document order.

    Returns [(imap_part_no, part), ...] where imap_part_no is the IMAP
    BODY[<n>] number ("1", "2", "1.1", ...) that matches the MIME tree, and
    "" for a top-level simple (non-multipart) message. `msg` is a compat32
    Message (email.message_from_bytes).
    """
    out: list[tuple[str, object]] = []

    def walk(part, prefix: str) -> None:
        if part.is_multipart():
            children = part.get_payload()
            if isinstance(children, list):
                for i, child in enumerate(children, 1):
                    no = f"{prefix}.{i}" if prefix else str(i)
                    walk(child, no)
                return
        out.append((prefix, part))

    walk(msg, "")
    return out


def preferred_text_part(msg):
    """The first text/plain leaf part, else the first text/* leaf part; None
    when the message carries no text part."""
    first = None
    for _no, part in walk_parts(msg):
        ctype = part.get_content_type().lower()
        if not ctype.startswith("text/"):
            continue
        if first is None:
            first = part
        if ctype == "text/plain":
            return part
    return first


def attachment_fnames(msg) -> list[str]:
    """Filenames of the leaf parts that carry one (the attachments), in
    document order; RFC 2047 encoded-words decoded."""
    names: list[str] = []
    for _no, part in walk_parts(msg):
        name = part.get_filename()
        if name:
            names.append(_decode_header(name))
    return names


def part_content(raw: bytes, cte: str | None = None,
                 charset: str | None = None) -> str:
    """The text of a fetched part's content (a BODY[<n>] literal).

    The literal is the part's content, CTE-encoded. Some servers prepend the
    part's MIME headers; when present they are parsed and the content, CTE
    and charset are taken from them. The result is CTE- and charset-decoded
    text.
    """
    first_line = raw.split(b"\n", 1)[0].rstrip(b"\r")
    if re.match(rb"^[A-Za-z][A-Za-z0-9-]*:", first_line):
        sub = message_from_bytes(raw)
        if not sub.is_multipart() and sub.get_payload(decode=True) is not None:
            return decode_body(
                sub.get_payload(decode=True),
                sub.get_content_charset() or charset,
            )
    return decode_body(decode_cte(raw, cte), charset)
