"""Parse Amazon "Ordered: ..." and "Shipped: ..." confirmation emails and
fetch them over IMAP from the same dedicated forwarding mailbox used for
Mashreq alerts.

Amazon ships at least three different plain-text templates for these
notifications:
- "digest" style ("Ordered:"): `* item name\n  Quantity: N\n  price AED`,
  price always has a clean decimal.
- "single big item" style ("Ordered:"): item name / product-link lines,
  then a blank line, `Quantity: N`, then a separate `AED<digits>` line
  where the cents come from a superscript run in the original HTML and
  collapse into the integer with NO decimal point in plain text (e.g.
  `AED10020` for AED100.20) — unusable on its own. That template does
  reliably print a correct `Total AED<amount>` per order, though, which
  is used as a fallback for single-item orders.
- "shipped" style ("Shipped:"): same `* item name\n  Quantity: N\n  price
  AED` shape as the digest template, but the price is a bare integer with
  no decimal point at all (e.g. `4299 AED`, not `4299.00 AED`).

One email can bundle several orders; order boundaries only matter here to
resolve the single-item Total fallback — otherwise every line item
anywhere in the body becomes its own row."""

import re
from dataclasses import dataclass
from datetime import date

from . import email_utils

SUBJECT = "Ordered:"
SUBJECT_SHIPPED = "Shipped:"
SUBJECT_REFUND = "Refund on order"
# Newer refund template (seen from Nov 2026): different subject and layout,
# see parse_refund_items.
SUBJECT_REFUND_V2 = "Your refund for"

_ORDER_SPLIT_RE = re.compile(r"Order #")
_QUANTITY_RE = re.compile(r"Quantity:\s*(?P<qty>\d+)")
# Decimal point optional here only: the "Shipped:" template prints a bare
# integer whenever the price has no cents (e.g. "4299 AED"). The AED-after
# form must keep requiring a decimal — that's how the "single big item"
# template's unusable glued-digit price ("AED10020", no decimal, no
# space) is told apart from a real amount, forcing the Total fallback.
_PRICE_BEFORE_AED_RE = re.compile(r"([\d,]+(?:\.\d+)?)\s*AED")
_PRICE_AFTER_AED_RE = re.compile(r"AED\s*([\d,]+\.\d+)")
_TOTAL_RE = re.compile(r"Total\s*AED\s*([\d,]+\.\d+)")

_REFUND_TOTAL_RE = re.compile(r"Total Refund:\s*AED\s*([\d,]+\.\d+)")
# V2: "Total refund*" with the amount on the following line ("AED 39.99").
_REFUND_V2_TOTAL_RE = re.compile(r"Total refund\*?\s*AED\s*([\d,]+(?:\.\d+)?)", re.IGNORECASE)
_REFUND_ITEM_RE = re.compile(r"Item:\s*(?P<name>.+?)\n\s*Quantity:\s*(?P<qty>\d+)", re.DOTALL)


@dataclass
class ParsedItem:
    name: str
    quantity: int
    price: float
    date: date
    is_refund: bool = False


# Plain-text part of the HTML-generated templates appends the product link
# to the title line: "Item name ( https://www.amazon.ae/gp/product/... )".
_TRAILING_LINK_RE = re.compile(r"\s*[(<]\s*https?://[^)>]*[)>]\s*$")


def _item_name_before(chunk: str, pos: int) -> str:
    """Nearest non-blank, non-URL line before `pos` — works for both
    templates: the digest template's `* item name` line, and the
    single-item template's (truncated) product title line that sits right
    above its product-link URL."""
    lines = chunk[:pos].splitlines()
    for line in reversed(lines):
        stripped = line.strip()
        if not stripped or stripped.startswith("<http") or stripped.startswith("[image:"):
            continue
        return _TRAILING_LINK_RE.sub("", stripped.lstrip("*").strip())
    return ""


def _price_near(chunk: str, pos: int) -> float | None:
    window = chunk[pos : pos + 300]
    m = _PRICE_BEFORE_AED_RE.search(window)
    if m:
        return float(m.group(1).replace(",", ""))
    m = _PRICE_AFTER_AED_RE.search(window)
    if m:
        return float(m.group(1).replace(",", ""))
    return None


def parse_order_items(subject: str, body: str, received: date) -> list[ParsedItem]:
    if SUBJECT not in subject and SUBJECT_SHIPPED not in subject:
        return []

    items: list[ParsedItem] = []
    order_chunks = _ORDER_SPLIT_RE.split(body)[1:] or [body]

    for chunk in order_chunks:
        anchors = list(_QUANTITY_RE.finditer(chunk))
        if not anchors:
            continue

        parsed: list[tuple[str, int, float | None]] = []
        for m in anchors:
            name = _item_name_before(chunk, m.start())
            price = _price_near(chunk, m.end())
            parsed.append((name, int(m.group("qty")), price))

        if len(parsed) == 1 and parsed[0][2] is None:
            total_match = _TOTAL_RE.search(chunk)
            if total_match:
                name, qty, _ = parsed[0]
                parsed[0] = (name, qty, float(total_match.group(1).replace(",", "")))

        for name, qty, price in parsed:
            if price is None or not name:
                continue
            items.append(ParsedItem(name=" ".join(name.split()), quantity=qty, price=price, date=received))

    return items


def parse_refund_items(subject: str, body: str, received: date) -> list[ParsedItem]:
    """Amazon refund emails, two templates. Each states one total per email
    (even when it covers several items), so this returns at most one row.

    - "Refund on order ...": `Total Refund: AED113.88`, item as `Item: <name>`
      followed by `Quantity: N`.
    - "Your refund for ...": `Total refund*` with `AED 39.99` on the next
      line; the item name is a bare line right above `Quantity: N`.
    """
    if SUBJECT_REFUND in subject:
        total_match = _REFUND_TOTAL_RE.search(body)
        if not total_match:
            return []
        item_match = _REFUND_ITEM_RE.search(body)
        name = " ".join(item_match.group("name").split()) if item_match else "Amazon refund"
        qty = int(item_match.group("qty")) if item_match else 1
    elif SUBJECT_REFUND_V2 in subject:
        total_match = _REFUND_V2_TOTAL_RE.search(body)
        if not total_match:
            return []
        qty_match = _QUANTITY_RE.search(body)
        name = (_item_name_before(body, qty_match.start()) if qty_match else "") or "Amazon refund"
        name = " ".join(name.split())
        qty = int(qty_match.group("qty")) if qty_match else 1
    else:
        return []
    amount = float(total_match.group(1).replace(",", ""))
    return [ParsedItem(name=name, quantity=qty, price=amount, date=received, is_refund=True)]


def fetch_unseen_orders(host: str, port: str, user: str, password: str, folder: str) -> list[tuple[str, str, date]]:
    """(subject, plaintext body, message date) for unseen Amazon order emails."""
    return email_utils.fetch_unseen_by_subject(host, port, user, password, folder, SUBJECT)


def fetch_unseen_shipped(host: str, port: str, user: str, password: str, folder: str) -> list[tuple[str, str, date]]:
    """(subject, plaintext body, message date) for unseen Amazon "Shipped:"
    emails — a separate IMAP subject search since IMAP SUBJECT match is a
    plain substring, not an OR of two."""
    return email_utils.fetch_unseen_by_subject(host, port, user, password, folder, SUBJECT_SHIPPED)


def fetch_unseen_refunds(host: str, port: str, user: str, password: str, folder: str) -> list[tuple[str, str, date]]:
    """(subject, plaintext body, message date) for unseen Amazon refund
    emails, both templates — one IMAP subject search each."""
    return [
        *email_utils.fetch_unseen_by_subject(host, port, user, password, folder, SUBJECT_REFUND),
        *email_utils.fetch_unseen_by_subject(host, port, user, password, folder, SUBJECT_REFUND_V2),
    ]
