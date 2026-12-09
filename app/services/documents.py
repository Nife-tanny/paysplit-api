"""Files people download: statements (CSV / PDF) and receipts (PDF), stage 9.

Two safety points worth knowing:
- CSV injection: a spreadsheet treats a cell starting with = + - @ as a formula. A wallet named
  "=HYPERLINK(...)" could run something when the user opens the statement in Excel. Every text
  cell that starts with one of those characters gets a leading apostrophe, which Excel shows as
  plain text. Amounts are written by us, so they are safe as they are.
- PDFs use the built-in Helvetica font, which only knows Latin-1 characters. Anything else (the
  naira sign, emoji in a wallet name) is replaced, so a name can never break PDF generation.
  That's why amounts in PDFs read "NGN 1,500.00".
"""

import csv
import io
from datetime import datetime
from zoneinfo import ZoneInfo

from fpdf import FPDF

from app.core.config import get_settings
from app.services.history import Statement, TxnView

FORMULA_STARTS = ("=", "+", "-", "@", "\t", "\r")


def naira(kobo: int) -> str:
    """150000 -> '1500.00' (integer arithmetic, no float)."""
    sign = "-" if kobo < 0 else ""
    major, minor = divmod(abs(kobo), 100)
    return f"{sign}{major}.{minor:02d}"


def naira_display(kobo: int) -> str:
    sign = "-" if kobo < 0 else ""
    major, minor = divmod(abs(kobo), 100)
    return f"{sign}NGN {major:,}.{minor:02d}"


def safe_cell(value: str) -> str:
    return "'" + value if value.startswith(FORMULA_STARTS) else value


def local(dt: datetime) -> str:
    return dt.astimezone(ZoneInfo(get_settings().timezone)).strftime("%Y-%m-%d %H:%M")


def _party_text(view: TxnView, side: str) -> str:
    party = view.source if side == "source" else view.destination
    return f"{party.name} ({party.detail})" if party.detail else party.name


# --- Statements --------------------------------------------------------------------------

CSV_HEADER = [
    "date_lagos",
    "reference",
    "type",
    "description",
    "source",
    "destination",
    "status",
    "money_in_ngn",
    "money_out_ngn",
    "balance_ngn",
]


def statement_csv(statement: Statement) -> str:
    out = io.StringIO()
    writer = csv.writer(out)
    writer.writerow(["PaySplit statement", safe_cell(statement.account_label)])
    writer.writerow(["period", statement.date_from.isoformat(), statement.date_to.isoformat()])
    writer.writerow(["currency", statement.currency])
    writer.writerow(["opening_balance_ngn", naira(statement.opening_kobo)])
    writer.writerow([])
    writer.writerow(CSV_HEADER)
    for line in statement.lines:
        v = line.txn
        writer.writerow(
            [
                local(v.created_at),
                safe_cell(v.reference),
                v.type.value,
                safe_cell(v.description),
                safe_cell(_party_text(v, "source")),
                safe_cell(_party_text(v, "destination")),
                v.status.value,
                naira(line.money_in_kobo) if line.money_in_kobo else "",
                naira(line.money_out_kobo) if line.money_out_kobo else "",
                naira(line.balance_kobo),
            ]
        )
    writer.writerow([])
    writer.writerow(["total_in_ngn", naira(statement.total_in_kobo)])
    writer.writerow(["total_out_ngn", naira(statement.total_out_kobo)])
    writer.writerow(["closing_balance_ngn", naira(statement.closing_kobo)])
    return out.getvalue()


class _Pdf(FPDF):
    def __init__(self, title: str) -> None:
        super().__init__(orientation="P", unit="mm", format="A4")
        self.doc_title = title
        self.set_auto_page_break(auto=True, margin=15)
        self.set_title(title)
        self.set_author("PaySplit")

    def header(self) -> None:
        self.set_font("Helvetica", "B", 14)
        self.cell(0, 8, "PaySplit", new_x="LMARGIN", new_y="NEXT")
        self.set_font("Helvetica", "", 10)
        self.cell(0, 6, latin1(self.doc_title), new_x="LMARGIN", new_y="NEXT")
        self.ln(2)

    def footer(self) -> None:
        self.set_y(-12)
        self.set_font("Helvetica", "", 8)
        self.cell(0, 6, f"Page {self.page_no()}  -  amounts in Nigerian naira (NGN)", align="C")


def latin1(text: str) -> str:
    return text.encode("latin-1", "replace").decode("latin-1")


def _row(pdf: _Pdf, label: str, value: str) -> None:
    pdf.set_font("Helvetica", "B", 10)
    pdf.cell(55, 7, latin1(label))
    pdf.set_font("Helvetica", "", 10)
    pdf.multi_cell(0, 7, latin1(value), new_x="LMARGIN", new_y="NEXT")


def statement_pdf(statement: Statement) -> bytes:
    pdf = _Pdf(f"Statement - {statement.account_label}")
    pdf.add_page()
    _row(pdf, "Period", f"{statement.date_from.isoformat()} to {statement.date_to.isoformat()} (Lagos time)")
    _row(pdf, "Generated", local(statement.generated_at))
    _row(pdf, "Opening balance", naira_display(statement.opening_kobo))
    _row(pdf, "Money in", naira_display(statement.total_in_kobo))
    _row(pdf, "Money out", naira_display(statement.total_out_kobo))
    _row(pdf, "Closing balance", naira_display(statement.closing_kobo))
    pdf.ln(3)
    widths = (28, 62, 22, 25, 25, 28)
    headers = ("Date", "Description", "Status", "In", "Out", "Balance")
    pdf.set_font("Helvetica", "B", 8)
    for width, text in zip(widths, headers, strict=True):
        pdf.cell(width, 6, text, border=1)
    pdf.ln()
    pdf.set_font("Helvetica", "", 8)
    if not statement.lines:
        pdf.cell(sum(widths), 6, "No transactions in this period.", border=1, new_x="LMARGIN", new_y="NEXT")
    for line in statement.lines:
        v = line.txn
        cells = (
            local(v.created_at),
            latin1(v.description)[:45],
            v.status.value,
            naira(line.money_in_kobo) if line.money_in_kobo else "",
            naira(line.money_out_kobo) if line.money_out_kobo else "",
            naira(line.balance_kobo),
        )
        for width, text in zip(widths, cells, strict=True):
            pdf.cell(width, 6, text, border=1)
        pdf.ln()
    return bytes(pdf.output())


# --- Receipts --------------------------------------------------------------------------------


def receipt_number(view: TxnView) -> str:
    return f"PS-{view.id.hex[:12].upper()}"


def receipt_pdf(view: TxnView) -> bytes:
    pdf = _Pdf(f"Receipt {receipt_number(view)}")
    pdf.add_page()
    _row(pdf, "Status", view.status.value.capitalize())
    _row(pdf, "Amount", naira_display(view.amount_kobo))
    _row(pdf, "Type", view.type.value.replace("_", " ").capitalize())
    _row(pdf, "Description", view.description)
    _row(pdf, "Date and time", local(view.created_at) + " (Lagos)")
    _row(pdf, "From", _party_text(view, "source"))
    _row(pdf, "To", _party_text(view, "destination"))
    _row(pdf, "PaySplit reference", view.reference)
    if view.provider_reference:
        _row(pdf, "Provider reference", view.provider_reference)
    _row(pdf, "Fee charged to you", naira_display(view.fee_kobo))
    if view.extra.get("test_payin"):
        _row(pdf, "Note", "Sandbox test pay-in started by an administrator, not a live salary payment.")
    pdf.ln(4)
    pdf.set_font("Helvetica", "I", 8)
    pdf.multi_cell(0, 5, "This receipt is generated from PaySplit's ledger record of the transaction.")
    return bytes(pdf.output())
