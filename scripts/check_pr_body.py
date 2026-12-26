"""Check that a pull request body has the sections a `kind: pr-body` gate requires (decision 45 in docs/decisions.ja.md).

Usage (the skill runs it in the main session, never inside the workflow):
    python3 check_pr_body.py --pr <number> --repo OWNER/NAME --require 'Evidence|確かめたこと' --require 'Not tested' [--id pr-evidence]
    python3 check_pr_body.py --body-file <path> --require ...        (for tests, or a body not yet posted)

GitHub only: --pr reads the body with `gh pr view`. For another host, fetch the body yourself and use --body-file.

Each --require is one section, given as heading names separated by "|" (any one of them will do). The rules:
- Only ATX headings (`#` to `######`) count, at any level. Setext headings (a line underlined with `===` or `---`)
  are not headings here, nor are headings in a quote or on a list marker line. Names are compared ignoring case,
  surrounding spaces, `*`/`_` emphasis around the name and a trailing colon.
- HTML comments are removed where GitHub hides them, so a commented-out section is not there:
  - a `<!--` that opens a line (after list and quote markers, too) runs to the next `-->`, or to the end of the body;
  - a `<!--` later in a line is a comment only when a `-->` follows in the same paragraph; otherwise it is text.
  In code (a fenced or indented block, a code span) `<!--` is always text.
- Lines inside code blocks are not headings. A fence closes on a line of the same marker, at least as long, with
  nothing after it, or where the list item or quote it started in ends.
- Not followed: raw HTML blocks. Lines right after a tag such as `<details>`, with no blank line between, are read
  as Markdown here, while GitHub reads them as HTML. Nor is a comment that opens in a list item or quote and has its
  `-->` after that item or quote has ended: it closes here, while GitHub hides what follows.
- A section's own text is the lines up to the next heading of any level, so a child section's text does not count
  for its parent. It is empty unless some line, after its list marker and checkbox, has a letter or digit and is not
  a lone template placeholder (`<...>` with no `=` and no `://`). An image tag or an autolink counts as text; a lone
  `<details>` does not.
- A section passes when one matching heading has text of its own.

This is computation only: it says whether the sections are there and not empty, not whether what they say is true.
The body is read as data; nothing in it is run. The output names only the required headings, never the body's text.

Output (stdout): one JSON object {"id", "ok", "missing": [...], "empty": [...], "source": "pr"|"file"}, where missing
and empty list the --require values as given.

Exit codes: 0 every section present and not empty; 1 a section missing or empty; 2 usage error, unreadable file,
a body over the size limit, or a failed `gh` call (the message says which, without the body).
"""
import argparse
import json
import re
import subprocess
import sys
import unicodedata

MAX_BODY = 200_000  # characters; GitHub caps a PR body at 65,536
HEADING = re.compile(r"^ {0,3}(#{1,6})(?:[ \t]+(.*))?$")
FENCE_OPEN = re.compile(r"^ {0,3}(?:(`{3,})[^`]*$|(~{3,}))")
FENCE_CLOSE = re.compile(r"^ {0,3}(`{3,}|~{3,})[ \t]*$")
LIST_MARKER = re.compile(r"^(?:[-*+]|\d{1,9}[.)])(?:[ \t]+|$)")
CHECKBOX = re.compile(r"^\[[ xX]?\](?:[ \t]+|$)")
QUOTE_MARKER = re.compile(r" {0,3}> ?")
# a list marker with the spaces that belong to it: one to four before text, else one (then indented code, or nothing)
ITEM_MARKER = re.compile(r" {0,3}(?:[-*+]|\d{1,9}[.)])(?: {1,4}(?=[^ ])| |$)")
THEMATIC_BREAK = re.compile(r"^ {0,3}(?:(?:- *){3,}|(?:\* *){3,}|(?:_ *){3,})$")
MAX_DEPTH = 100  # quotes and list items inside each other; deeper markers are read as text, so time stays bounded
COMMENT_OPEN = re.compile(r"^ {0,3}<!--")
INLINE = re.compile(r"\\.|`+|<!--")
BACKTICKS = re.compile(r"`+")
PLACEHOLDER = re.compile(r"^<[^<>=]+>$")


def cut_comments(line, inside):
    """Cut comments out of a line of raw HTML. Returns (the rest, whether a comment is still open at its end)."""
    out, i = [], 0
    while True:
        k = line.find("-->" if inside else "<!--", i)
        if k < 0:
            return "".join(out) + ("" if inside else line[i:]), inside
        if not inside:
            out.append(line[i:k])
        i = k + (3 if inside else 4)
        inside = not inside


def cut_inline_comments(text):
    """Cut closed comments out of one paragraph. Code spans, a backslash escape and an unclosed <!-- stay as text."""
    out, i = [], 0
    no_closer = False  # no "-->" in the rest of the text: not searched for again, so time stays bounded
    while True:
        m = INLINE.search(text, i)
        if not m:
            out.append(text[i:])
            return "".join(out)
        opener, end = m.group(), m.end()
        out.append(text[i:m.start()])
        if opener == "<!--" and not no_closer:
            k = text.find("-->", end)
            if k >= 0:
                i = k + 3
                continue
            no_closer = True
        elif opener[0] == "`":
            closer = next((c for c in BACKTICKS.finditer(text, end) if c.group() == opener), None)
            if closer:
                end = closer.end()
        out.append(text[m.start():end])
        i = end


def continued(line, containers):
    """Walk the open quotes and list items from the outside in. Returns (how many the line goes on, where it is then)."""
    pos = 0
    for n, width in enumerate(containers):
        if width is None:
            q = QUOTE_MARKER.match(line, pos)
            if not q:
                return n, pos
            pos = q.end()
        elif line.startswith(" " * width, pos):
            pos += width
        elif line[pos:].strip():
            return n, pos
    return len(containers), pos


def starts_block(text):
    return any(r.match(text) for r in (QUOTE_MARKER, ITEM_MARKER, THEMATIC_BREAK, FENCE_OPEN, COMMENT_OPEN, HEADING))


def read_lines(body):
    """Yield (line, paragraph) with the comments that open a line cut out.

    paragraph is a number shared by the lines of one paragraph (a heading has its own), or None for a line whose
    text is to be taken as it is: code, and what is left of a line of raw HTML.
    """
    containers = []  # the open quotes (None) and list items (the width of the marker, which its content is indented by)
    fence = None     # (marker, number of open containers) of the open fence
    in_comment = in_paragraph = False
    paragraph = 0
    for line in body.expandtabs(4).splitlines():
        if in_comment:
            rest, in_comment = cut_comments(line, True)
            yield rest, None
            continue

        depth, pos = continued(line, containers)
        text = line[pos:]
        if fence and depth == fence[1]:
            c = FENCE_CLOSE.match(text)
            if c and c.group(1)[0] == fence[0][0] and len(c.group(1)) >= len(fence[0]):
                fence = None
            yield line, None
            continue
        fence = None

        if in_paragraph and depth < len(containers) and text.strip() and not starts_block(text):
            yield line, paragraph  # the paragraph goes on, although the line lacks its marker or indentation
            continue
        del containers[depth:]

        while len(containers) < MAX_DEPTH and not THEMATIC_BREAK.match(text):
            q = QUOTE_MARKER.match(text)
            m = q or ITEM_MARKER.match(text)
            if not m:
                break
            containers.append(None if q else m.end())
            text = text[m.end():]
            in_paragraph = False

        f = FENCE_OPEN.match(text)
        if f:
            fence = (f.group(1) or f.group(2), len(containers))
            in_paragraph = False
            yield line, None
        elif not text.strip() or THEMATIC_BREAK.match(text):
            in_paragraph = False
            yield line, None
        elif text.startswith("    ") and not in_paragraph:  # indented code
            yield line, None
        elif COMMENT_OPEN.match(text):
            rest, in_comment = cut_comments(text, False)
            in_paragraph = False
            yield rest, None
        else:
            heading = HEADING.match(text)
            if heading or not in_paragraph:
                paragraph += 1
            in_paragraph = not heading
            yield line, paragraph


def heading_text(raw):
    """The heading's text with CommonMark's optional closing #s removed (only when a space precedes them)."""
    text = (raw or "").rstrip(" \t")
    stripped = text.rstrip("#")
    if stripped != text and (stripped == "" or stripped[-1] in " \t"):
        text = stripped.rstrip(" \t")
    return text


def norm(name):
    name = " ".join(name.split()).strip("*_ ")
    if name.endswith(":"):
        name = name[:-1].strip("*_ ")
    return name.casefold()


def sections(body):
    """Return [(heading, own_text_lines)] for each ATX heading outside code and comments."""
    out = []
    paragraph, held = None, []  # the lines of the paragraph being read, held until it ends

    def flush():
        if held and out:
            out[-1][1].extend(cut_inline_comments("\n".join(held)).split("\n"))
        held.clear()

    for line, number in read_lines(body):
        if number is None or number != paragraph:
            flush()
        paragraph = number
        h = HEADING.match(line) if number is not None else None
        if h:
            out.append((heading_text(cut_inline_comments(h.group(2) or "")), []))
        elif number is not None:
            held.append(line)
        elif out:
            out[-1][1].append(line)
    flush()
    return out


def visible(line):
    return "".join(ch for ch in line if unicodedata.category(ch) != "Cf").replace(" ", " ").strip()


def has_text(lines):
    for line in lines:
        line = CHECKBOX.sub("", LIST_MARKER.sub("", visible(line))).strip()
        if not any(ch.isalnum() for ch in line):
            continue
        if PLACEHOLDER.match(line) and "://" not in line:
            continue
        return True
    return False


def check(body, requires):
    found = sections(body or "")
    missing, empty = [], []
    for req in requires:
        names = {norm(n) for n in req.split("|") if n.strip()}
        matches = [lines for name, lines in found if norm(name) in names]
        if not matches:
            missing.append(req)
        elif not any(has_text(lines) for lines in matches):
            empty.append(req)
    return missing, empty


def safe_message(text, limit=120):
    first = (text or "").strip().splitlines()[:1]
    first = first[0] if first else ""
    return "".join(ch if ch.isprintable() else "?" for ch in first)[:limit]


def read_pr(number, repo):
    cmd = ["gh", "pr", "view", str(number), "--json", "body"]
    if repo:
        cmd += ["-R", repo]
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
    except (OSError, subprocess.TimeoutExpired) as e:
        raise RuntimeError(f"gh could not be run: {type(e).__name__}")
    if r.returncode:
        raise RuntimeError(f"gh pr view exited {r.returncode}: {safe_message(r.stderr)}")
    try:
        data = json.loads(r.stdout)
        return data.get("body") or ""
    except (ValueError, AttributeError):
        raise RuntimeError("gh pr view did not return a JSON object with body")


def main(argv=None):
    p = argparse.ArgumentParser(description="Check a PR body for required sections (ccreview pr-body gate).")
    src = p.add_mutually_exclusive_group(required=True)
    src.add_argument("--pr", type=int)
    src.add_argument("--body-file")
    p.add_argument("--repo", help="OWNER/NAME, passed to gh as -R (only with --pr)")
    p.add_argument("--require", action="append", required=True, help='heading names separated by "|"; repeat per section')
    p.add_argument("--id", default="pr-body", help="the gate id, echoed in the output")
    a = p.parse_args(argv)

    if a.pr is not None and a.pr <= 0:
        p.error("--pr must be a positive number")
    if a.repo and a.pr is None:
        p.error("--repo goes with --pr")
    if any(not any(n.strip() for n in r.split("|")) for r in a.require):
        p.error("--require needs at least one heading name")

    try:
        if a.pr is not None:
            body, source = read_pr(a.pr, a.repo), "pr"
        else:
            with open(a.body_file, encoding="utf-8") as f:
                body, source = f.read(MAX_BODY + 1), "file"
    except (OSError, UnicodeDecodeError) as e:
        print(f"check_pr_body: cannot read the body file: {type(e).__name__}", file=sys.stderr)
        return 2
    except RuntimeError as e:
        print(f"check_pr_body: {e}", file=sys.stderr)
        return 2
    if len(body) > MAX_BODY:
        print(f"check_pr_body: the body is over {MAX_BODY} characters; not checked", file=sys.stderr)
        return 2

    missing, empty = check(body, a.require)
    ok = not missing and not empty
    print(json.dumps({"id": a.id, "ok": ok, "missing": missing, "empty": empty, "source": source}, ensure_ascii=False))
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
