def _extract_think_and_reply(text: str) -> tuple[str, str]:
    """Extract think content and the remaining reply text."""
    if not isinstance(text, str) or not text.strip():
        return "", text or ""

    # Locate the closing </think> tag.
    think_end_tag = "</think>"
    think_end_pos = text.find(think_end_tag)
    
    if think_end_pos != -1:
        # Found the tag: capture think content up to </think>.
        think_content = text[:think_end_pos].strip()
        # Extract reply content from after </think> to the end.
        reply_content = text[think_end_pos + len(think_end_tag):].strip()
        return think_content, reply_content

    # When the tag is missing, treat the whole text as reply with empty think.
    return "", text.strip()
