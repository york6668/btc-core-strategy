"""Read the actual HKEX interim reports behind active issuer citations.

Keep evidenced statement lines and their period. These calculations are
historical stress tests, never projected collections, dilution or token rights.
"""

from __future__ import annotations

import base64
from datetime import date
from decimal import Decimal, ROUND_HALF_UP
from io import BytesIO
import re

from .codec import fingerprint, utc


SOURCE = "HKEX interim PDF "
MAX_BYTES = 4 * 1024 * 1024
ADDRESS = re.compile(r"https://www1\.hkexnews\.hk/listedco/listconews/sehk/(\d{4})/(\d{4})/(\d{8})\d{5}\.pdf")
MONEY = r"(?:\(?(?:[1-9]\d{0,2}(?:,\d{3})+|\d+)\)?|–)"


def address(url):
    match = ADDRESS.fullmatch(url) if isinstance(url, str) else None
    if not match or match[1] + match[2] != match[3]:
        raise ValueError("use the cited HKEX disclosure address")
    return url


def _one(rows, field):
    if len(rows) != 1:
        raise ValueError("ambiguous or missing HKEX statement field: " + field)
    return rows[0]


def _money(value):
    if value == "–":
        return 0
    if value.startswith("(") != value.endswith(")"):
        raise ValueError("incomplete signed amount")
    return int(value.strip("()").replace(",", "")) * (-1 if value.startswith("(") else 1)


def _ratio(a, b):
    if b <= 0:
        raise ValueError("unavailable statement denominator")
    return format((Decimal(a) / b).quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP), "f")


def _tables(asset, year, pages):
    """Check issuer, current/prior column order, units, line labels and independent totals."""
    mini = asset == "MINIMAXB"
    previous = year - 1
    unit = "USD" if mini else "RMB"
    joined = {n: " ".join(page.split()) for n, page in pages.items()}
    if mini:
        title = "MINIMAX GROUP INC. Interim Report " + str(year)
        if sum(title in page for page in joined.values()) < 4:
            raise ValueError("unexpected MiniMax issuer or period")
    elif (
        asset != "ZHIPUB"
        or "Z.AI Co., Ltd." not in joined.get(1, "")
        or "Stock Code: 2513" not in joined.get(1, "")
        or "INTERIM RESULTS ANNOUNCEMENT FOR THE SIX MONTHS ENDED JUNE 30, " + str(year) not in joined.get(1, "")
    ):
        raise ValueError("unexpected Z.AI issuer or period")

    def select(*matches):
        return _one([n for n, s in joined.items() if all(m.casefold() in s.casefold() for m in matches)], matches[-1])

    anchors = []

    def item(page, label, key=None, *, compare=False, suffix=""):
        row = _one(
            [
                m
                for line in pages[page].splitlines()
                if (
                    m := re.fullmatch(
                        label + " (" + MONEY + ") (" + MONEY + ")" + suffix, " ".join(line.split()), re.I
                    )
                )
            ],
            key or label,
        )
        anchors.append({"field": key or label, "page": page, "line": row[0]})
        return _money(row[2 if compare else 1])

    def segment(page, label, key):
        # One amount and one percentage per year, sometimes with an extra YoY column.
        pat = label + " (" + MONEY + r") (-?\d+\.\d)%? " + MONEY + r" -?\d+\.\d%?"
        row = _one(
            [m for line in pages[page].splitlines() if (m := re.fullmatch(pat, " ".join(line.split()), re.I))], key
        )
        anchors.append({"field": key, "page": page, "line": row[0]})
        return _money(row[1]), row[2]

    columns = f"{year} {previous}"
    if mini:
        flow = (f"Six months ended June 30, {columns}", "USD’000 USD’000")
        summary = select(*flow, "Adjusted net loss (non-IFRS measure)", "Cost of sales (")
        loss = -item(summary, r"Adjusted net loss \(non-IFRS measure\)", "adjusted_net_loss")
        revenue = item(summary, "Revenue")
        gross = item(summary, "Gross profit")
        if revenue + item(summary, "Cost of sales") != gross:
            raise ValueError("MiniMax revenue and cost do not reconcile")
        position = ("As at June 30, As at December 31, " + columns, "USD’000 USD’000")
        current = select(*position, "Interest-bearing bank borrowings")
        later = select(*position, "NON-CURRENT LIABILITIES")
        cash = item(current, "Cash and cash equivalents")
        debt = item(current, "Interest-bearing bank borrowings")
        receivable = item(current, "Trade receivables 9", "trade_receivables")
        earlier = item(current, "Trade receivables 9", "trade_receivables_prior", compare=True)
        operating = select(*flow, "CASH FLOWS FROM OPERATING ACTIVITIES")
        investing = select(*flow, "CASH FLOWS FROM INVESTING ACTIVITIES")
        outflow = -item(operating, "Net cash flows used in operating activities")
        purchases = -item(investing, "Purchases of items of property, plant and equipment")
        if outflow <= 0 or purchases < 0 or item(investing, "CASH AND CASH EQUIVALENTS AT END OF PERIOD") != cash:
            raise ValueError("reassess the cash-flow direction or cash balance")
        sector = select(f"Six months ended June 30, {columns}", "USD’000 %", "AI-native products", "Total revenue")
        consumer, _ = segment(sector, "AI-native products", "ai_native")
        platform, _ = segment(
            sector, "Open Platform and other AI-based enterprise services", "platform_and_enterprise"
        )
        if consumer + platform != revenue:
            raise ValueError("MiniMax revenue by product does not reconcile")
        gap = outflow + purchases
        extra = {
            "ai_native_revenue": consumer,
            "platform_and_enterprise_revenue": platform,
            "operating_outflow": outflow,
            "ppe_purchases": purchases,
            "operating_and_ppe_shortfall": gap,
            "cash_months_at_same_outflow_and_purchases": _ratio(6 * cash, gap),
            "cost_of_sales": revenue - gross,
        }
    else:
        summary = select(
            "RMB in thousands",
            "Adjusted net loss for the period (",
            "Gross profit ",
            "Revenue ",
            "INTERIM RESULTS ANNOUNCEMENT",
        )
        if not re.search(rf"{year}\s+{previous}", joined[summary]):
            raise ValueError("unknown Z.AI summary columns")
        yoy = r" -?\d+\.\d"
        revenue = item(summary, "Revenue", suffix=yoy)
        gross = item(summary, "Gross profit", suffix=yoy)
        loss = -item(summary, "Adjusted net loss for the period", suffix=yoy)
        flow = f"For the six months ended June 30, {columns}"
        sales = select(flow, "RMB in thousands", "Cloud-based deployment", "On-premise deployment")
        margins = select(flow, "Gross profit (RMB’000)", "Cloud-based deployment", "On-premise deployment")
        api = select(
            flow,
            "RMB’000 % of Total",
            "Open platform and API ",
            "Enterprise-level agents ",
            "Technical services and others ",
        )
        cloud, _ = segment(sales, "Cloud-based deployment", "cloud_revenue")
        private, _ = segment(sales, "On-premise deployment", "on_premise_revenue")
        cloud_profit, cm = segment(margins, "Cloud-based deployment", "cloud_gross_profit")
        private_profit, pm = segment(margins, "On-premise deployment", "on_premise_gross_profit")
        open_api, _ = segment(api, "Open platform and API", "open_platform_api_revenue")
        if (
            cloud + private != revenue
            or cloud_profit + private_profit != gross
            or open_api != cloud
            or any(
                abs(Decimal(100 * g) / r - Decimal(rate)) > Decimal(".05")
                for g, r, rate in ((cloud_profit, cloud, cm), (private_profit, private, pm))
                if r
            )
            or min(cloud, private) <= 0
        ):
            raise ValueError("Z.AI segment totals or margins differ")
        position = (
            "CONSOLIDATED STATEMENT OF FINANCIAL POSITION",
            f"30 June {year} 31 December {previous}",
            "RMB’000",
        )
        current = select(*position, "Cash at bank and on hand")
        later = select(*position, "Non-current liabilities")
        cash = item(current, "Cash at bank and on hand")
        debt = item(current, "Bank loans", "bank_loans_current") + item(later, "Bank loans", "bank_loans_noncurrent")
        receivable = item(current, "Trade and bills receivables 7", "trade_and_bills")
        earlier = item(current, "Trade and bills receivables 7", "trade_and_bills_prior", compare=True)
        note = select(
            "TRADE AND BILLS RECEIVABLES", "Less: loss allowance", position[1], "RMB’000", "Bills receivables "
        )
        allowance = -item(note, "Less: loss allowance")
        if item(note, "Trade receivables") + item(note, "Bills receivables") - allowance != receivable:
            raise ValueError("Z.AI loss allowance does not reconcile")
        ageing = select(
            position[1], "RMB’000", "Within 3 months", "net of loss allowance), based on the invoice date"
        )
        bands = [
            item(ageing, label)
            for label in (
                "Within 3 months",
                "3 months to 6 months",
                "6 months to 1 year",
                "1 year to 2 years",
                "2 years to 3 years",
            )
        ]
        if sum(bands) != receivable or min(bands) < 0:
            raise ValueError("Z.AI ageing does not reconcile with the net balance")
        days = (date(year, 7, 1) - date(year, 1, 1)).days
        extra = {
            "cloud_revenue": cloud,
            "on_premise_revenue": private,
            "open_platform_api_revenue": open_api,
            "cloud_gross_profit": cloud_profit,
            "on_premise_gross_profit": private_profit,
            "cloud_margin_pct": cm,
            "on_premise_margin_pct": pm,
            "loss_allowance": allowance,
            "net_invoices_six_months_and_older": sum(bands[2:]),
            "net_invoices_six_months_and_older_pct": _ratio(100 * sum(bands[2:]), receivable),
            "api_daily_sales_pace": _ratio(open_api, days),
            "on_premise_daily_sales_pace": _ratio(private, days),
        }
    lease = item(current, "Lease liabilities", "lease_current") + item(later, "Lease liabilities", "lease_noncurrent")
    if min(cash, debt, lease, receivable, earlier, loss) < 0 or revenue <= 0:
        raise ValueError("check signs and fiscal period")
    return {
        "asset": asset,
        "period_start": f"{year}-01-01",
        "period_end": f"{year}-06-30",
        "unit": unit + "_THOUSANDS",
        "rows": anchors,
        "amounts": {
            "revenue": revenue,
            "gross_profit": gross,
            "adjusted_net_loss": loss,
            "gross_margin_pct": _ratio(100 * gross, revenue),
            "cash": cash,
            "bank_debt": debt,
            "lease_liabilities": lease,
            "cash_less_bank_debt_and_leases": cash - debt - lease,
            "receivables_net": receivable,
            "receivables_net_change": receivable - earlier,
            **extra,
        },
    }


def extract(asset, url, period, content, received):
    from pypdf import PdfReader
    from pypdf.errors import PyPdfError

    address(url)
    end = date.fromisoformat(period)
    if (end.month, end.day) != (6, 30) or end > utc(received).date() or not content.startswith("base64:"):
        raise ValueError("use the original interim report available at the cutoff")
    raw = base64.b64decode(content[7:], validate=True)
    if not raw.startswith(b"%PDF-") or len(raw) > MAX_BYTES:
        raise ValueError("check HKEX original format and length")
    try:
        reader = PdfReader(BytesIO(raw))
        if reader.is_encrypted or not 1 <= len(reader.pages) <= 100:
            raise ValueError("unexpected interim report format")
        pages = {n: page.extract_text() or "" for n, page in enumerate(reader.pages, 1)}
    except (PyPdfError, TypeError, IndexError, KeyError, RecursionError) as exc:
        raise ValueError("unreadable interim report") from exc
    return {**_tables(asset, end.year, pages), "pdf_sha256": fingerprint(raw)}
