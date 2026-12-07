"""
telegram_format.py

Converts LLM Markdown output into clean, valid Telegram HTML (`ParseMode.HTML`)
and splits long responses into message-sized chunks with guaranteed balanced
HTML tags.

Why HTML instead of Telegram's legacy Markdown / MarkdownV2?
  - Legacy `ParseMode.MARKDOWN` does not understand `**bold**`, `### headings`,
    or unescaped underscores in identifiers (`hrv_status`, `trail_running`),
    causing frequent `BadRequest` fallbacks to ugly raw `**` / `###` text.
  - `ParseMode.HTML` only requires escaping `<`, `>`, and `&`, supports bold,
    italic, inline code, and preformatted blocks reliably, and lets us render
    clean `•` bullets and headings without escaping punctuation.
"""

import html
import re

TELEGRAM_MAX_MESSAGE_LEN = 4096

_HEADING_RE = re.compile(r"^\s*#{1,6}\s+(.+?)\s*#*\s*$")
_HR_RE = re.compile(r"^\s*(?:[-*_]\s*){3,}$")
_BULLET_RE = re.compile(r"^(\s*)[-*+]\s+(.+)$")
_INLINE_CODE_RE = re.compile(r"`([^`\n]+)`")
_BOLD_RE = re.compile(r"\*\*(.+?)\*\*")
_ITALIC_RE = re.compile(r"(?<!\*)\*(?!\s)(.+?)(?<!\s)\*(?!\*)")


def _format_inline(escaped_text: str) -> str:
    """Convert inline Markdown (`code`, **bold**, *italic*) on already HTML-escaped text."""
    code_placeholders: list[str] = []

    def _stash_code(match: re.Match[str]) -> str:
        idx = len(code_placeholders)
        code_placeholders.append(f"<code>{match.group(1)}</code>")
        return f"\x00CODE{idx}\x00"

    text = _INLINE_CODE_RE.sub(_stash_code, escaped_text)
    text = _BOLD_RE.sub(r"<b>\1</b>", text)
    text = _ITALIC_RE.sub(r"<i>\1</i>", text)

    for idx, replacement in enumerate(code_placeholders):
        text = text.replace(f"\x00CODE{idx}\x00", replacement)
    return text


def markdown_to_telegram_html(markdown: str) -> str:
    """Convert standard Gemini Markdown into clean Telegram-compatible HTML."""
    if not markdown:
        return ""

    lines = markdown.replace("\r\n", "\n").split("\n")
    out: list[str] = []
    in_code_block = False
    code_lines: list[str] = []

    for raw_line in lines:
        stripped = raw_line.strip()

        if stripped.startswith("```"):
            if in_code_block:
                out.append(f"<pre>{html.escape('\n'.join(code_lines), quote=False)}</pre>")
                code_lines = []
                in_code_block = False
            else:
                in_code_block = True
                code_lines = []
            continue

        if in_code_block:
            code_lines.append(raw_line)
            continue

        if not stripped:
            if out and out[-1] != "":
                out.append("")
            continue

        if _HR_RE.match(raw_line):
            if out and out[-1] != "":
                out.append("")
            continue

        heading_match = _HEADING_RE.match(raw_line)
        if heading_match:
            heading_html = _format_inline(html.escape(heading_match.group(1), quote=False))
            if out and out[-1] != "":
                out.append("")
            out.append(f"<b>{heading_html}</b>")
            continue

        bullet_match = _BULLET_RE.match(raw_line)
        if bullet_match:
            indent_spaces = len(bullet_match.group(1))
            bullet_char = "  ◦ " if indent_spaces >= 2 else "• "
            body_html = _format_inline(html.escape(bullet_match.group(2).strip(), quote=False))
            out.append(f"{bullet_char}{body_html}")
            continue

        out.append(_format_inline(html.escape(raw_line, quote=False)))

    if in_code_block and code_lines:
        out.append(f"<pre>{html.escape('\n'.join(code_lines), quote=False)}</pre>")

    # Trim leading/trailing empty lines.
    while out and out[0] == "":
        out.pop(0)
    while out and out[-1] == "":
        out.pop()

    return "\n".join(out)


def render_telegram_chunks(markdown: str, max_len: int = TELEGRAM_MAX_MESSAGE_LEN) -> list[str]:
    """
    Convert Markdown to Telegram HTML and split cleanly into chunks <= `max_len`
    on paragraph/line boundaries so every chunk has valid, balanced HTML tags.
    """
    rendered = markdown_to_telegram_html(markdown)
    if len(rendered) <= max_len:
        return [rendered]

    # Split the original markdown into lines and greedily pack chunks whose
    # rendered HTML fits within max_len.
    lines = markdown.replace("\r\n", "\n").split("\n")
    chunks: list[str] = []
    current: list[str] = []

    for line in lines:
        candidate = [*current, line]
        candidate_html = markdown_to_telegram_html("\n".join(candidate))
        if len(candidate_html) <= max_len:
            current = candidate
            continue

        if current:
            chunks.append(markdown_to_telegram_html("\n".join(current)))
            current = []

        # Single very long line: split on plain characters safely.
        single_html = markdown_to_telegram_html(line)
        if len(single_html) <= max_len:
            current = [line]
        else:
            step = max(1, max_len - 200)
            for i in range(0, len(line), step):
                chunks.append(markdown_to_telegram_html(line[i : i + step]))

    if current:
        chunks.append(markdown_to_telegram_html("\n".join(current)))

    return [c for c in chunks if c] or [""]
