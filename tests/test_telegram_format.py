from butwhygarmin import telegram_format


def test_converts_headings_bold_italic_bullets_and_code():
    md = (
        "### Sleep Summary\n"
        "* **Score:** 82/100\n"
        "  - *Deep sleep:* `1h 50m`\n"
        "- Identifier with underscores: trail_running & hrv_status\n"
        "---\n"
        "Use < 50% effort if tired."
    )
    rendered = telegram_format.markdown_to_telegram_html(md)

    assert "<b>Sleep Summary</b>" in rendered
    assert "• <b>Score:</b> 82/100" in rendered
    assert "  ◦ <i>Deep sleep:</i> <code>1h 50m</code>" in rendered
    assert "• Identifier with underscores: trail_running &amp; hrv_status" in rendered
    assert "Use &lt; 50% effort if tired." in rendered
    assert "###" not in rendered
    assert "**" not in rendered
    assert "---" not in rendered


def test_preserves_fenced_code_blocks_and_escapes_html():
    md = "Example:\n```python\nif hr < 150 and zone > 1:\n    print('ok')\n```"
    rendered = telegram_format.markdown_to_telegram_html(md)
    assert "<pre>if hr &lt; 150 and zone &gt; 1:\n    print('ok')</pre>" in rendered


def test_render_telegram_chunks_keeps_balanced_tags_under_limit():
    lines = [f"- **Item {i}:** value `{i}` with enough text to force multiple chunks" for i in range(40)]
    md = "\n".join(lines)
    chunks = telegram_format.render_telegram_chunks(md, max_len=350)

    assert len(chunks) > 1
    for chunk in chunks:
        assert len(chunk) <= 350
        assert chunk.count("<b>") == chunk.count("</b>")
        assert chunk.count("<code>") == chunk.count("</code>")
