"""Read HKEX financial statements, capital disclosures and monthly returns.

Keep evidenced statement lines and their period. These calculations are
historical stress tests, never projected collections, dilution or token rights.
"""

from __future__ import annotations

import base64
from datetime import date
from decimal import Decimal, ROUND_HALF_UP
from io import BytesIO
import re

from .codec import fingerprint, fingerprint_file, utc


SOURCE = "HKEX interim PDF "
CAPITAL_SOURCE = "HKEX capital PDF "
MAX_BYTES = 4 * 1024 * 1024
ADDRESS = re.compile(r"https://www1\.hkexnews\.hk/listedco/listconews/sehk/(\d{4})/(\d{4})/(\d{8})\d{5}\.pdf")
MONEY = r"(?:\(?(?:[1-9]\d{0,2}(?:,\d{3})+|\d+)\)?|–)"


def address(url):
    match = ADDRESS.fullmatch(url) if isinstance(url, str) else None
    if not match or match[1] + match[2] != match[3]:
        raise ValueError("use the cited HKEX disclosure address")
    return url


def modification_date(value, received):
    """Only the server's exact HTTP date is a validator. It is not a reporting date."""
    from email.utils import format_datetime, parsedate_to_datetime
    if isinstance(value, str) and len(value) == 29:
        try:
            modified = parsedate_to_datetime(value)
            if format_datetime(modified, usegmt=True) == value and modified <= utc(received):
                return value
        except (ValueError, TypeError, OverflowError):
            pass
    return None


def reader_revision():
    return fingerprint_file(__file__)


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


def _financing(asset, year, pages, anchors):
    """Read completed issues separately from operating cash flows and proposed mandates."""
    money = r"([1-9]\d{0,2}(?:,\d{3})*(?:\.\d+)?)"

    def find(field, pattern, *, pages_with=(), repeat=1):
        found = [(i, m) for i, text in pages.items() if all(s in text for s in pages_with)
                 for m in re.finditer(pattern, text)]
        if len(found) != repeat or len({m.groups() for _, m in found}) != 1:
            raise ValueError("check the financing note and duplicate disclosure: " + field)
        anchors.extend({"field": field, "page": p, "line": m[0]} for p, m in found)
        return found[-1][1]

    def decimal(value):
        return Decimal(value.replace(",", ""))

    def units(value):
        n = decimal(value)
        if n != int(n):
            raise ValueError("expected whole shares or currency units")
        return int(n)

    bond = None
    if asset == "MINIMAXB":
        sale = find("completed_placing", rf"On July (\d{{1,2}}), {year}, the Company completed the allotment "
                    rf"and issuance of {money} Class A Ordinary Shares at the placing price of HK\${money} "
                    r"per Class A Ordinary Share", repeat=2)
        proceeds = find("placement_proceeds", rf"gross proceeds from the Placing were approximately HK\${money} "
                        r"million, and the aggregate net proceeds from the Placing \(after deduction of the commissions "
                        rf"and estimated expenses\) were approximately HK\${money} million\.", repeat=2)
        equity = find("issued_equity", rf"issued Class A Ordinary Shares of the Company had increased from {money} "
                      rf"Class A Ordinary Shares to {money} Class A Ordinary Shares upon completion of the Placing, "
                      rf"and the number of Class B Ordinary Shares of the Company remained unchanged as {money} "
                      r"Class B Ordinary Shares\.", repeat=2)
        totals = find("issued_total", rf"total issued shares of the Company .{{0,32}}had therefore increased from "
                      rf"{money} Shares to {money} Shares\.", repeat=2)
        before, after = units(totals[1]), units(totals[2])
        if units(equity[1]) + units(equity[3]) != before or units(equity[2]) + units(equity[3]) != after:
            raise ValueError("Class A and B amounts do not reconcile")
        gross = decimal(proceeds[1]) * 1000000
        net = decimal(proceeds[2]) * 1000000
        basis = "ISSUED_CLASS_A_AND_B"
        note = find("convertible_issue", rf"On July (\d{{1,2}}), {year}, the Company .{{1,6}}wholly-owned subsidiary "
                    r"MiniMax Innovations Limited completed the issuance of zero coupon guaranteed convertible bonds "
                    rf"with an aggregate principal amount of HK\${money} million due (\d{{4}})", repeat=2)
        conversion = find("initial_conversion_price", rf"at the initial conversion price of HK\${money} per Class A "
                          r"Ordinary Share\.", pages_with=(note[0], "at the option of the holder"), repeat=2)
        receipt = find("bond_net", r"The aggregate net proceeds \(after deduction of the commissions and estimated "
                       rf"expenses\) were approximately HK\${money} million\.", pages_with=(note[0],), repeat=2)
        par, cash = decimal(note[2]) * 1000000, decimal(receipt[1]) * 1000000
        if not 0 < cash <= par or int(note[3]) <= year:
            raise ValueError("check debt maturity or price")
        bond = {"date": date(year, 7, int(note[1])).isoformat(), "due_year": int(note[3]),
                "principal_hkd": str(par), "net_hkd": str(cash), "initial_hkd": str(decimal(conversion[1]))}
    else:
        sale = find("completed_placing", rf"On (\d{{1,2}}) July {year}, the Company completed a share placement "
                    rf"and issued {money} ordinary shares at the price of HK\${money}\. The gross proceeds from the "
                    rf"placing were approximately HK\${money} \(equivalent to approximately RMB{money}\)\.")
        offer = find("mandate", rf"up to {money} new H Shares .{{0,38}}at the Placing Price of HK\${money} per Placing Share")
        proceeds = find("placement_net", rf"The July {year} Placing was completed on July (\d{{1,2}}), {year}\. "
                        rf"The aggregate net proceeds from the July {year} Placing, after deducting commission and "
                        rf"estimated expenses, amounted to approximately HK\${money} million\.")
        if (units(offer[1]) != units(sale[2]) or decimal(offer[2]) != decimal(sale[3])
                or proceeds[1] != sale[1]):
            raise ValueError("placing and completion differ")
        gross = decimal(sale[4])
        net = decimal(proceeds[2]) * 1000000
        capital = find("share_capital_thousands", rf"CAPITAL AND RESERVES Share capital {money} {money} Reserves",
                       pages_with=(f"30 June {year} 31 December {year-1} RMB’000 RMB’000",))
        face = find("nominal_rmb", r"“Share\(s\)” ordinary share\(s\) of RMB(0\.\d+) each in the share capital "
                    r"of the Company, including Unlisted Shares and H Shares")
        # Capital in thousands is rounded. This is a sensitivity at the
        # earlier share count, never exact or fully diluted capital.
        before = int(decimal(capital[1]) * 1000 / decimal(face[1]))
        after = before + units(sale[2])
        basis = "APPROX_JUNE_CAPITAL_OVER_PAR_PLUS_PLACING"
    issued, price = units(sale[2]), decimal(sale[3])
    if issued + before != after or issued * price != gross or not 0 < net <= gross:
        raise ValueError("placing shares, price and cash do not reconcile")
    result = {"date": date(year, 7, int(sale[1])).isoformat(), "shares": issued, "issue_hkd": str(price),
              "gross_hkd": str(gross), "net_hkd": str(net), "basis": basis, "before": before, "after": after,
              "ownership_reduction_pct": _ratio(100 * issued, after)}
    if bond:
        result["convertible"] = bond
    else:
        result["gross_rmb_equivalent"] = str(decimal(sale[5]))
    return result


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
        prior_sales = item(summary, "Revenue", "revenue_prior", compare=True, suffix=yoy)
        prior_gross = item(summary, "Gross profit", "gross_profit_prior", compare=True, suffix=yoy)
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
            **({"prior_margin_pct": _ratio(100 * prior_gross, prior_sales)} if prior_sales > 0 else {}),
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


def _working_capital(asset, year, pages, amounts):
    """Reconcile a cash-flow bridge or changes in reported balances, never blend them."""
    proof = []
    joined = {n: " ".join(page.split()) for n, page in pages.items()}

    def page(*anchors):
        return _one([n for n, text in joined.items() if all(s in text for s in anchors)], anchors[-1])

    def pair(n, label, field):
        match = _one(list(re.finditer(re.escape(label) + " (" + MONEY + ") (" + MONEY +
                                      r")(?= |$)", joined[n])), field)
        proof.append({"page": n, "field": field, "line": match[0]})
        return _money(match[1]), _money(match[2])

    if asset == "MINIMAXB":
        cash = page(f"Six months ended June 30, {year} {year - 1}", "USD’000 USD’000",
                    "CASH FLOWS FROM OPERATING ACTIVITIES", "Net cash flows used in operating activities")
        prior = _one(list(re.finditer(r" (" + MONEY + ") (" + MONEY + r") Increase in trade receivables ",
                                      joined[cash])), "pre-movement cash flow")
        proof.append({"page": cash, "field": "before_movements", "line": prior[0].strip()})
        balances = {
            "trade_receivables": "Increase in trade receivables",
            "prepayments_and_other_assets": "Increase in prepayments, other receivables and other assets",
            "trade_and_bills_payable": "Increase/(Decrease) in trade and bills payables",
            "other_payables": "(Decrease)/Increase in other payables, accruals and other liabilities",
            "contract_liabilities": "Increase in contract liabilities",
            "restricted_cash": "Decrease/(Increase) in restricted cash",
        }
        moves = {k: pair(cash, label, k) for k, label in balances.items()}
        subtotal = pair(cash, "Cash flows used in operating activities", "before_interest")
        interest = pair(cash, "Interest received", "interest_received")
        net = pair(cash, "Net cash flows used in operating activities", "net_operations")
        for i in range(2):
            if (_money(prior[i+1]) + sum(v[i] for v in moves.values()) != subtotal[i]
                    or subtotal[i] + interest[i] != net[i]):
                raise ValueError("operating cash-flow lines do not reconcile")
        if net[0] != -amounts["operating_outflow"]:
            raise ValueError("cash-flow sign or edition changed")
        return {"basis": "SIGNED_OPERATING_CASH_FLOWS", "before_movements": _money(prior[1]),
                "movements": {k: v[0] for k, v in moves.items()}, "interest_received": interest[0]}, proof

    dates = f"30 June {year} 31 December {year-1}"
    position = page("CONSOLIDATED STATEMENT OF FINANCIAL POSITION", dates, "RMB’000 RMB’000",
                    "Trade and bills receivables 7", "Current liabilities")
    pre = page("8 PREPAYMENTS AND OTHER RECEIVABLES", dates, "RMB’000 RMB’000", "Input VAT deductible")
    pay = page("9 TRADE AND OTHER PAYABLES", dates, "RMB’000 RMB’000", "Payables for computing service fees")
    balances = {
        "contract_assets": pair(position, "Contract assets", "contract_assets"),
        "contract_liabilities": pair(position, "Contract liabilities", "contract_liabilities"),
        "prepaid_computing_and_others": pair(pre, "Prepayments for computing service fee and others", "prepaid"),
        "computing_payable": pair(pay, "Payables for computing service fees", "computing_payable"),
    }
    # Neither combined category can stand in for cash paid for inference.
    pre_total = pair(position, "Prepayments and other receivables 8", "current_prepayments_and_receivables")
    pay_total = pair(position, "Trade and other payables 9", "current_payables")
    deposits = pair(pre, "Deposits", "deposits")
    disposal = pair(pre, "Receivables from disposal of investments in equity securities measured at FVPL", "disposal")
    other = pair(pre, "Other receivables", "other_receivables")
    allowance = pair(pre, "Less: loss allowance", "other_allowance")
    vat = pair(pre, "Input VAT deductible", "vat")
    financial = pair(pay, "Financial liabilities measured at amortised cost", "amortised")
    others = [pair(pay, k, k) for k in (
        "Trade payables", "Payables for marketing and promotion services", "Payables of staff costs",
        "Consideration payable for business combination and assets acquisition (Note 6 and 11)",
        "Other payables and accruals")]
    taxes = pair(pay, "Other taxes payables", "other_taxes")
    warranty = pair(pay, "Provisions for warranties", "warranties")
    for i in range(2):
        if (any(v[i] < 0 for v in balances.values()) or allowance[i] > 0
                or pre_total[i] != sum(v[i] for v in (
                    deposits, disposal, other, allowance, balances["prepaid_computing_and_others"], vat))
                or financial[i] != balances["computing_payable"][i] + sum(v[i] for v in others)
                or pay_total[i] != financial[i] + taxes[i] + warranty[i]):
            raise ValueError("balance-sheet note does not reconcile")
    return {"basis": "BALANCE_CHANGES_ONLY",
            "movements": {k: v[0] - v[1] for k, v in balances.items()}}, proof


def _reported_capex(year, pages):
    """A disclosed addition including acquisitions is not a cash-flow line."""
    pattern = (rf"Capital Expenditure The Group’s capital expenditure increased from RMB([\d,.]+) million "
               rf"for the six months ended June 30, {year - 1} to RMB([\d,.]+) million "
               rf"for the six months ended June 30, {year}, representing a period-on-period increase of "
               r"([\d,.]+)%\. This increase was primarily due to the Company’s completion of the acquisition")
    rows = [(n, m) for n, text in pages.items() for m in re.finditer(pattern, " ".join(text.split()))]
    if len(rows) != 1:
        return
    n, m = rows[0]
    prior, current, change = (Decimal(v.replace(",", "")) for v in m.groups())
    if prior > 0 and current > prior and abs(change - (current / prior - 1) * 100) <= Decimal(".05"):
        return {"basis": "INCLUDES_ACQUISITION", "reported_rmb_millions": str(current)}, {
            "field": "reported_capex", "page": n, "line": m[0]}



# The issuer's later interim report includes the cash statement and note 14.
# Keep the results announcement as a separate, independently checked source.
CASH_LIMIT = 24 * 1024 * 1024  # below the existing 36 MiB RPC after base64
# Discovery only. Historical filings are not hourly quotes or evidence of
# current issuer economics. Check the edition and reconcile the actual PDF
# again on a cold start. A newer live disclosure always takes precedence.
INTERIM_REPORTS = {
    "MINIMAXB": ("https://www1.hkexnews.hk/listedco/listconews/sehk/2026/0930/2026093002173.pdf", "2026-06-30"),
    "ZHIPUB": ("https://www1.hkexnews.hk/listedco/listconews/sehk/2026/0831/2026083101539.pdf", "2026-06-30"),
}

# Only follow the verified PDF pair for an active results announcement.
# Neither a webpage nor a different period can supply the cash statement.
CASH_REPORTS = {
    INTERIM_REPORTS["ZHIPUB"]:
        "https://www1.hkexnews.hk/listedco/listconews/sehk/2026/0924/2026092401583.pdf",
}


def _cash_rows(pages, year):
    """Tie both columns and the movement in cash to the issuer's note. Signed RMB thousands."""
    joined = {n: " ".join(v.split()) for n, v in pages.items()}
    if (f"Interim Report {year}" not in joined[1] or "Z.AI Co., Ltd." not in joined[1]
            or not any("Stock Code 2513" in s for s in joined.values())):
        raise ValueError("check the full interim report and issuer")
    title = f"For the six months ended 30 June {year}"
    cols = f"Six months ended 30 June {year} {year-1} Note RMB’000 RMB’000"

    def select(*parts):
        return _one([n for n, s in joined.items() if all(a in s for a in parts)], parts[-1])

    op = select(title, cols, "Interim Condensed Consolidated Cash Flow Statement", "Net cash used in operating")
    fin = select(title, cols, "Interim Condensed Consolidated Cash Flow Statement", "Net increase in cash")
    report = select(title, cols, "Interim Consolidated Statement of Profit or Loss", "Gross profit 3(b)")
    note = select("14 Cash at bank and on hand", f"30 June 31 December {year} {year-1} RMB’000 RMB’000",
                  "Less: restricted cash")
    proof, values = [], {}

    def read(page, key, label):
        pattern = re.escape(label) + r" (" + MONEY + ") (" + MONEY + r")(?![\d,])"
        m = _one(list(re.finditer(pattern, joined[page])), key)
        proof.append({"field": key, "page": page, "line": m[0]})
        values[key] = [_money(t) for t in m.groups()]

    read(report, "revenue", "Revenue 3")
    read(report, "gross_profit", "Gross profit 3(b)")
    read(op, "before_tax", "Cash used in operations")
    read(op, "tax_paid", "Tax paid")
    read(op, "net_operating", "Net cash used in operating activities")
    read(op, "asset_payments", "Payments for the purchases of property, plant and equipment, "
         "including restricted cash placed for acquisition of assets")
    read(op, "intangibles", "Payments for the purchases of intangible assets")
    read(op, "disposal", "Proceeds from disposal of property, plant and equipment and intangible assets")
    read(op, "associates", "Payments for capital injections of associates")
    read(op, "acquisition", "Payment for the acquisition of a subsidiary, net of cash acquired 20")
    read(op, "other_investing", "Cash flows from other investing activities")
    read(op, "net_investing", "Net cash used in investing activities")
    read(fin, "net_financing", "Net cash generated from financing activities")
    read(fin, "net_increase", "Net increase in cash and cash equivalents")
    read(fin, "opening", "Cash and cash equivalents at the beginning of the period 14")
    read(fin, "fx", "Effect of foreign exchange rate changes")
    read(fin, "closing", "Cash and cash equivalents at the end of the period 14")
    read(note, "cash", "Cash at bank and on hand in the consolidated statement of financial position")
    read(note, "restricted", "Less: restricted cash (Note)")
    read(note, "equivalents", "Cash and cash equivalents in the condensed consolidated statement of cash flows")
    for i in (0, 1):
        a = {k: v[i] for k, v in values.items()}
        if (a["before_tax"] + a["tax_paid"] != a["net_operating"]
                or sum(a[k] for k in ("asset_payments", "intangibles", "disposal", "associates",
                                      "acquisition", "other_investing")) != a["net_investing"]
                or a["net_operating"] + a["net_investing"] + a["net_financing"] != a["net_increase"]
                or a["opening"] + a["net_increase"] + a["fx"] != a["closing"]
                or a["cash"] + a["restricted"] != a["equivalents"]
                or a["restricted"] > 0 or a["equivalents"] != values["closing" if i == 0 else "opening"][0]):
            raise ValueError("interim cash statement does not reconcile")
    return {k: v[0] for k, v in values.items()}, proof


def extract_cash(asset, url, request, content, received):
    period = date.fromisoformat(request["period_end"])
    day = ADDRESS.fullmatch(address(url))[3]
    issued = date(int(day[:4]), int(day[4:6]), int(day[6:]))
    if (asset != "ZHIPUB" or (period.month, period.day) != (6, 30)
            or not period < issued <= utc(received).date()
            or CASH_REPORTS.get((request["announcement"], request["period_end"])) != url
            or day < ADDRESS.fullmatch(address(request["announcement"]))[3]):
        raise ValueError("check interim cash disclosure edition and date")
    raw, pages = _pages(content, CASH_LIMIT)
    amounts, rows = _cash_rows(pages, period.year)
    return {"asset": asset, "period_end": period.isoformat(), "period_start": f"{period.year}-01-01",
            "unit": "RMB_THOUSANDS", "basis": "INTERIM_CASH_STATEMENT", "rows": rows,
            "pdf_sha256": fingerprint(raw), "amounts": amounts}


def _pages(content, maximum):
    from pypdf import PdfReader
    from pypdf.errors import PyPdfError

    if not content.startswith('base64:'):
        raise ValueError('expected PDF bytes')
    raw = base64.b64decode(content[7:], validate=True)
    if not raw.startswith(b"%PDF-") or len(raw) > maximum:
        raise ValueError("check HKEX original format and length")
    try:
        reader = PdfReader(BytesIO(raw))
        if reader.is_encrypted or not 1 <= len(reader.pages) <= 100:
            raise ValueError("unexpected interim report format")
        pages = {n: page.extract_text() or "" for n, page in enumerate(reader.pages, 1)}
    except (PyPdfError, TypeError, IndexError, KeyError, RecursionError) as exc:
        raise ValueError("unreadable interim report") from exc
    return raw, pages


def extract(asset, url, period, content, received):
    address(url)
    end = date.fromisoformat(period)
    if (end.month, end.day) != (6, 30) or end > utc(received).date() or not content.startswith("base64:"):
        raise ValueError("use the original interim report available at the cutoff")
    raw, pages = _pages(content, MAX_BYTES)
    result = _tables(asset, end.year, pages)
    try:
        bridge, evidence = _working_capital(asset, end.year, pages, result["amounts"])
    except (ValueError, ArithmeticError):
        result["working_capital_gap"] = "CHECK_MOVEMENT_LINES"
    else:
        result["working_capital"] = bridge
        result["rows"].extend(evidence)
    if asset == "ZHIPUB":
        try:
            capex = _reported_capex(end.year, pages)
        except ArithmeticError:
            capex = None
        if capex:
            result["capital_additions"], row = capex
            result["rows"].append(row)
    proof = []
    try:
        funding = _financing(asset, end.year, {n: " ".join(p.split()) for n, p in pages.items()}, proof)
        notice = ADDRESS.fullmatch(url)[3]
        dated = date(int(notice[:4]), int(notice[4:6]), int(notice[6:]))
        if (not end < dated <= utc(received).date() or any(
                not end < date.fromisoformat(item["date"]) <= dated
                for item in (funding, funding.get("convertible")) if item)):
            raise ValueError("check financing date and original publication")
    except (ValueError, ArithmeticError):
        # A new layout cannot invalidate a separately reconciled statement.
        result["financing_gap"] = "CHECK_POST_PERIOD_TERMS"
    else:
        result["financing"] = funding
        result["rows"].extend(proof)
    return {**result, "pdf_sha256": fingerprint(raw)}


# Public editions, independent of account holdings. These are as-of disclosures:
# neither the last monthly return nor a mandate is a current share register.
CAPITAL_REPORTS = {
    'MINIMAXB': {
        'share_capital': ('2026-11-30', 'https://www1.hkexnews.hk/listedco/listconews/sehk/2026/1203/2026120301068.pdf'),
    },
    'ZHIPUB': {
        'bond_terms': ('2026-09-13', 'https://www1.hkexnews.hk/listedco/listconews/sehk/2026/0913/2026091300025.pdf'),
        'completion': ('2026-09-18', 'https://www1.hkexnews.hk/listedco/listconews/sehk/2026/0918/2026091800399.pdf'),
        'share_capital': ('2026-11-30', 'https://www1.hkexnews.hk/listedco/listconews/sehk/2026/1204/2026120401151.pdf'),
        'awards': ('2026-12-18', 'https://www1.hkexnews.hk/listedco/listconews/sehk/2026/1218/2026121801705.pdf'),
    },
}


def capital_editions(asset, at):
    from datetime import datetime
    for key, (day, url) in CAPITAL_REPORTS.get(asset, {}).items():
        # The path supplies no public release time. Never backdate a filing.
        posted = datetime.strptime(ADDRESS.fullmatch(address(url))[3], '%Y%m%d').date()
        if date.fromisoformat(day) <= posted < utc(at).date():
            yield key, (day, url)


def extract_capital(asset, edition, url, content, received):
    """Reconcile the named event independently from the financial reporting period."""
    selected = dict(capital_editions(asset, received)).get(edition)
    if not selected or selected[1] != url:
        raise ValueError('check the capital disclosure issuer, date and URL')
    raw, pages = _pages(content, MAX_BYTES)
    text = {p: ' '.join(t.split()) for p, t in pages.items()}
    anchors = []
    number = r'([1-9]\d{0,2}(?:,\d{3})*(?:\.\d+)?)'

    def field(key, page, pattern):
        m = _one(list(re.finditer(pattern, text.get(page, ''))), key)
        anchors.append({'field': key, 'page': page, 'line': m[0]})
        return tuple(Decimal(v.replace(',', '')) for v in m.groups())

    def require(ok):
        if not ok:
            raise ValueError('inconsistent HKEX issued shares, proceeds or debt terms')

    def shares(x):
        require(x > 0 and x == int(x))
        return int(x)

    def outstanding(page, label, prefix, suffix):
        opening, total, closing, end = field(label, page, prefix + number + ' 0 ' + number +
                                            suffix + number + ' 0 ' + number + r'(?![\d,])')
        require(opening == total == closing == end)
        return shares(closing)

    day = selected[0]
    if asset == 'MINIMAXB':
        field('issuer', 1, r'For the month ended: 30 November 2026 Status: New Submission .*?'
              r'Name of Issuer: MiniMax Group Inc\. Date Submitted: 03 December 2026')
        field('stock', 2, r'WVR ordinary shares Type of shares A Listed on the Exchange \(Note 1\) Yes '
              r'Stock code \(if listed\) 00100')
        stake = [outstanding(2, 'issued_' + c, 'WVR ordinary shares Type of shares ' + c +
                            r' Listed .{1,280}?Balance at close of preceding month ',
                            r' Increase / decrease \(-\) Balance at close of the month ') for c in 'AB']
        par, balance, extra, price = field('convertible', 5,
            r'Zero Coupon Guaranteed Convertible Bonds Due 2027 HKD ' + number + ' ' + number +
            ' 0 0 ' + number + r' Type of the Convertibles Bond/Notes .{0,150}?Subscription/Conversion price HKD ' + number)
        require(par == balance and shares(extra) == int(par / price))
        ceiling, = field('options', 3, r'Post-IPO Share Incentive Plan 0 0 0 0 ' + number +
                         ' General Meeting approval date')
        values = {'class_a': stake[0], 'class_b': stake[1], 'issued': sum(stake),
                  'principal_hkd': str(par), 'conversion_hkd': str(price), 'potential_shares': shares(extra),
                  'option_capacity_not_outstanding': shares(ceiling)}
    elif edition == 'share_capital':
        field('issuer', 1, r'Z\.AI Co\., Ltd\..{0,44}?Stock code: 02513 .*?Submission date: 04 December 2026 '
              r'Monthly balance of November 2026 .*?Type of shares Class H Stock code \(if listed\) 02513')
        field('class', 5, 'Other type Unlisted Shares .*?Listed on the exchange No Description Unlisted Shares')
        listed, unlisted = [outstanding(p, key, 'Opening balance ', ' Closing balance ')
                            for p, key in ((2, 'issued_h'), (6, 'unlisted'))]
        par, balance = field('bond', 3, r'U\.S\. Dollar Settled Zero Coupon Convertible Bonds Due 2027 .{0,90}?'
                             r'Principal amount\(RMB\) Opening balance ' + number + ' Closing balance ' + number)
        price, extra = field('potential', 3, 'Subscription / Conversion price ' + number +
                             r' HKD Number of shares .*?as at close of the month ' + number + r' Share\(s\)')
        unvested, = field('unvested', 4, 'As of 30 November 2026, there were awards in respect of ' + number +
                          ' H shares granted but remained unvested')
        require(par == balance)
        values = {'h_shares': listed, 'unlisted': unlisted, 'issued': listed + unlisted, 'principal_rmb': str(par),
                  'conversion_hkd': str(price), 'potential_shares': shares(extra), 'unvested': shares(unvested)}
    else:
        field('issuer', 1, r'Z\.AI Co\., Ltd\..{0,180}?\(Stock Code: 2513\)')
        signoff = {'bond_terms': 31, 'completion': 4, 'awards': 8}[edition]
        field('date', signoff, 'Hong Kong, ' + date.fromisoformat(day).strftime('%B %d, %Y'))
        if edition == 'bond_terms':
            par, pct = field('maturity', 13, 'Issuer: The Company Principal amount: RMB' + number +
                             ' Maturity Date: September 16, 2027 Issue Price: ' + number +
                             '% Interest: The Bonds are zero coupon')
            field('settlement', 15, r'Redemption at Maturity: Unless previously redeemed, converted .{0,250}?'
                  r'redeem each Bond at the U\.S\. Dollar Equivalent of its principal amount on the Maturity Date')
            field('equivalent', 31, '“U.S. Dollar Equivalent” in respect of a Renminbi-denominated amount '
                  'due under the Bonds, the U.S. dollars amount converted from the relevant Renminbi amount')
            values = {'principal_rmb': str(par), 'issue_pct': str(pct), 'due': '2027-09-16',
                      'repayment': 'USD_EQUIVALENT_OF_RMB_PRINCIPAL'}
        elif edition == 'completion':
            field('issue', 1, 'COMPLETION OF PLACING OF NEW H SHARES .*?COMPLETION OF THE ISSUE OF RMB'
                  r'20\.14 BILLION U\.S\. DOLLAR SETTLED ZERO COUPON CONVERTIBLE BONDS DUE 2027')
            count, price = field('placement', 2, 'completion of the Placing took place on September 16, 2026'
                                 r'.{0,56}?An aggregate of ' + number + r' new H Shares, .{1,240}?successfully '
                                 r'allotted and issued by the Company at the Placing Price of HK\$' + number)
            gross, net = field('placement_net', 2, r'gross proceeds from the Placing are approximately HK\$' + number +
                               r' million, and the net proceeds .{0,120}?from the Placing are approximately HK\$' +
                               number + ' million')
            amount, = field('debt', 2, 'issue of the Bonds in an aggregate principal amount of RMB' + number +
                            ' billion was completed on September 18, 2026')
            usd, gross_hk, usd_net, net_hk = field('bond_proceeds', 2,
                r'gross proceeds from the issue of the Bonds are approximately US\$' + number +
                r' million \(equivalent to approximately HK\$' + number + r' million\), and the net proceeds '
                r'.{0,160}?from the issue of the Bonds are approximately US\$' + number +
                r' million \(equivalent to approximately HK\$' + number + r' million\)')
            strike, = field('initial_price', 3, r'at the initial Conversion Price of HK\$' + number +
                            r' \(subject to adjustments\).*?assuming that except')
            extra, = field('bondholders', 3, 'Bondholders – – – – ' + number)
            before, after, full = field('share_totals', 3,
                r' Total ' + number + r' 100\.00% ' + number + r' 100\.00% ' + number + r' 100\.00%')
            require(before + count == after and after + extra == full and count * price == gross * 1000000
                    and 0 < net <= gross and 0 < net_hk <= gross_hk and 0 < usd_net <= usd
                    and abs(gross_hk / usd - net_hk / usd_net) < Decimal('.0001'))
            values = {'placing_date': '2026-09-16', 'new_h': shares(count), 'before': shares(before),
                      'placement_hkd': str(price), 'placement_net_hkd': str(net * 1000000), 'issued': shares(after),
                      'principal_rmb': str(amount * 1000000000), 'conversion_hkd': str(strike),
                      'bond_net_usd': str(usd_net * 1000000), 'bond_gross_usd': str(usd * 1000000),
                      'bond_net_hkd': str(net_hk * 1000000), 'bond_gross_hkd': str(gross_hk * 1000000),
                      'potential_shares': shares(extra), 'if_converted': shares(full)}
        else:
            award, = field('awards', 1, r'on December 18, 2026, the Company granted Awards underlying a total of ' +
                           number + ' H Shares under the 2026 Share Award Scheme, subject to acceptance by the Grantees')
            count, = field('grant', 1, 'Total Number of H Shares underlying the Awards: ' + number + ' H Shares')
            field('settlement', 5, r'new/existing H Shares underlying an Award')
            require(award == count)
            values = {'subject_to_acceptance': shares(award), 'settlement': 'NEW_OR_EXISTING_H_SHARES'}
    return {'basis': 'HKEX_CAPITAL_DISCLOSURE', 'edition': edition, 'asset': asset, 'as_of': day,
            'pdf_sha256': fingerprint(raw), 'rows': anchors, 'amounts': values}
