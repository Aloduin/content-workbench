"""Escaping for the XML-like blocks sent to models."""


def escape_xml_text(text: str) -> str:
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def escape_xml_attr(value: str) -> str:
    return escape_xml_text(value).replace('"', "&quot;").replace("'", "&apos;")
