"""Display payee for a transaction: PayPal hides the merchant, which is named in the purpose text.

Bank statements wrap the purpose at fixed widths (27 characters in SWIFT MT940), and the joined lines
often carry a space in the middle of a word ("Ihr E inkauf", "IHR EINKAUF B EI"). The patterns therefore
allow whitespace between the letters of the fixed phrases. A space inside the merchant name itself cannot
be told apart from a real one and is kept.
"""
import re


def _loose(phrase):
    """Regex for a phrase that tolerates any whitespace between its letters."""
    return r"\s*".join(re.escape(c) for c in phrase.replace(" ", ""))


_EINKAUF = _loose("Ihr Einkauf bei")
# end of the merchant name after "Ihr Einkauf bei": item number, mandate reference, a long ID, a field separator
_STOP = (r"(?=\s*,\s*" + _loose("Artikel") + r"|\s*" + _loose("Mandatsref") + r"|\s*/?\s*" + _loose("ABBUCHUNG")
         + r"|\s+(?-i:[A-Z0-9]{12,})|\s*\||\s+PAYPAL\b|$)")
_AFTER = re.compile(_EINKAUF + r"\s*([^|]+?)\s*" + _STOP, re.I)
_BEFORE = re.compile(r"(?:PP\s*[.*/]?\s*\d*\s*[.*/]?\s*PP\s*[./]?|\*)\s*([^,|*]+?)\s*,\s*" + _EINKAUF, re.I)
_STAR = re.compile(r"PAYPAL\s*\*\s*(.+)$", re.I)     # card style: "PAYPAL *MERCHANT"


def _clean(m):
    merchant = re.sub(r"[^\w\s.,&()'+/-]", "", m.group(1))   # stray control or broken umlaut bytes
    merchant = re.sub(r"\s+", " ", merchant).strip(" .,;-|/")
    if len(merchant) < 2 or merchant.lower().startswith(("konto", "artikel")):
        return None
    return merchant[:120]


def display_payee(remote_name, purpose):
    """Return (payee, note_prefix). note_prefix is set when the payee was derived."""
    name = remote_name or ""
    if "paypal" not in name.lower():
        return name, ""
    for text in (purpose or "", name):
        for pat in (_AFTER, _BEFORE):
            m = pat.search(text)
            if m and (merchant := _clean(m)):
                return merchant, "via PayPal"
    m = _STAR.search(name)
    if m and (merchant := _clean(m)):
        return merchant, "via PayPal"
    return name, ""
