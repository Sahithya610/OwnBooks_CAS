"""Generate deterministic, fictional CAS fixtures and source-derived expectations."""

import copy
import json
from datetime import date, timedelta
from pathlib import Path

from reportlab.lib import colors
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import getSampleStyleSheet
from reportlab.platypus import (
    LongTable, PageBreak, Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle,
)


OUTPUT_DIR = Path(__file__).resolve().parents[1] / "data" / "synthetic_cas"
PASSWORD = "synthetic-cas-2026"
PERIOD = {"start": "2026-04-01", "end": "2026-06-30"}
INVESTOR = {"name": "Avery Example", "pan": "ABCDE1234F"}


def _scheme(name, code, isin, folio, opening, nav, txns, **overrides):
    result = {
        "amc": "Cedar Fictional Mutual Fund",
        "scheme_name": name,
        "scheme_code": code,
        "isin": isin,
        "folio": folio,
        "opening_units": opening,
        "nav": nav,
        "nav_date": "2026-06-30",
        "transactions": txns,
    }
    result.update(overrides)
    result["closing_units"] = opening + sum(t["units"] for t in txns)
    result["valuation"] = result["closing_units"] * result["nav"]
    return result


def _tx(date, kind, amount, units, nav):
    return {"date": date, "type": kind, "amount": amount, "units": units, "nav": nav}


def _base_schemes():
    return [
        _scheme("Cedar Large Cap Fund - Direct Growth", "CDF001", "INF000CDF001", "FOL10001", 0, 125.5, [
            _tx("2026-04-01", "Purchase", 10000, 100, 100),
            _tx("2026-05-15", "Redemption", -2000, -20, 100),
            _tx("2026-06-01", "Purchase", 2000, 20, 100),
        ]),
        _scheme("Cedar Mid Cap Fund - Direct Growth", "CDF002", "INF000CDF002", "FOL10002", 0, 85, [
            _tx("2026-04-02", "Purchase", 8000, 100, 80),
            _tx("2026-05-12", "Purchase", 4000, 50, 80),
            _tx("2026-06-01", "Purchase", 4000, 50, 80),
        ]),
    ]


def build_cases():
    base = _base_schemes()
    cases = {}

    def add(filename, schemes, layout="structured", supported=True, encrypted=False, scanned=False):
        cases[filename] = {
            "investor": dict(INVESTOR), "period": dict(PERIOD), "schemes": schemes,
            "layout": layout, "parser_support": "supported" if supported else "known_unsupported",
            "password": PASSWORD if encrypted else None, "scanned": scanned,
        }

    add("cas_demo", copy.deepcopy(base))
    paged = []
    for i in range(6):
        source = copy.deepcopy(base[i % 2])
        source["scheme_code"] = f"CDF{100 + i:03d}"
        source["isin"] = f"INF000CDF{100 + i:03d}"
        source["folio"] = f"FOL{10100 + i}"
        source["scheme_name"] = f"Cedar Synthetic Scheme {i + 1}"
        paged.append(source)
    for i in range(35):
        transaction_date = (date(2026, 4, 1) + timedelta(days=i)).isoformat()
        paged[0]["transactions"].append(_tx(transaction_date, "Purchase", 100, 1, 100))
    paged[0]["closing_units"] += 35
    paged[0]["valuation"] = paged[0]["closing_units"] * paged[0]["nav"]
    add("cas_multi_page", paged, "compact")
    missing = copy.deepcopy(base); missing[1]["isin"] = ""
    add("cas_missing_isin", missing)
    duplicate = copy.deepcopy(base); duplicate[0]["transactions"].append(copy.deepcopy(duplicate[0]["transactions"][0]))
    duplicate[0]["closing_units"] += duplicate[0]["transactions"][-1]["units"]
    duplicate[0]["valuation"] = duplicate[0]["closing_units"] * duplicate[0]["nav"]
    add("cas_duplicate_transaction", duplicate)
    add("cas_password_protected", copy.deepcopy(base), encrypted=True)
    opening = copy.deepcopy(base)
    for scheme in opening:
        scheme["opening_units"] = 40
        scheme["closing_units"] += 40
        scheme["valuation"] = scheme["closing_units"] * scheme["nav"]
    add("cas_opening_balance", opening, "section")
    add("cas_different_layout", copy.deepcopy(base), "different")
    multi_folio = [copy.deepcopy(base[0]), copy.deepcopy(base[0])]
    multi_folio[0]["folio"] = "FOL20001"; multi_folio[1]["folio"] = "FOL20002"
    add("cas_multiple_folios", multi_folio, "section")
    switch = [
        _scheme("Cedar Large Cap Fund - Direct Growth", "CDF001", "INF000CDF001", "FOL30001", 0, 125.5, [
            _tx("2026-04-01", "Purchase", 10000, 100, 100),
            _tx("2026-04-10", "SIP", 1000, 10, 100),
            _tx("2026-05-15", "Switch Out", -2000, -20, 100),
            _tx("2026-06-01", "Redemption", -500, -5, 100),
        ]),
        _scheme("Cedar Mid Cap Fund - Direct Growth", "CDF004", "INF000CDF004", "FOL30002", 0, 120, [
            _tx("2026-05-15", "Switch In", 2000, 20, 100),
        ]),
    ]
    add("cas_switch_transactions", switch)
    invalid = copy.deepcopy(base); invalid[0]["nav"] = -1; invalid[0]["valuation"] = 100
    add("cas_invalid_values", invalid)
    add("cas_empty", [])
    add("cas_scanned", copy.deepcopy(base), supported=False, scanned=True)
    return cases


def _table(rows, widths=None, repeat=False):
    cls = LongTable if repeat else Table
    table = cls(rows, colWidths=widths, repeatRows=1 if repeat else 0)
    table.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, 0), colors.lightgrey),
        ("GRID", (0, 0), (-1, -1), 0.4, colors.grey),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("PADDING", (0, 0), (-1, -1), 5),
    ]))
    return table


def _draw_pdf(path, case):
    styles = getSampleStyleSheet()
    doc = SimpleDocTemplate(str(path), pagesize=A4)
    story = [Paragraph("SYNTHETIC CONSOLIDATED ACCOUNT STATEMENT", styles["Title"]),
             Paragraph(f"Investor Name: {case['investor']['name']}", styles["Normal"]),
             Paragraph(f"PAN: {case['investor']['pan']}", styles["Normal"]),
             Paragraph("Statement Period: 01-Apr-2026 to 30-Jun-2026", styles["Normal"]), Spacer(1, 14)]
    for index, scheme in enumerate(case["schemes"]):
        if case["layout"] == "compact" and index and index % 2 == 0:
            story.extend([PageBreak(), Paragraph("SYNTHETIC CAS - CONTINUED", styles["Heading2"])])
        if case["layout"] == "different":
            amc_words = scheme["amc"].split()
            split_at = max(1, len(amc_words) // 2)
            wrapped_amc = " ".join(amc_words[:split_at]) + "<br/>" + " ".join(amc_words[split_at:])
            story.extend([
                Paragraph(f"<b>Scheme Name:</b> {scheme['scheme_name']}", styles["Heading2"]),
                Paragraph(f"<b>AMC:</b> {wrapped_amc}", styles["Normal"]),
            ])
            # Metadata intentionally uses a reordered, four-column arrangement.
            metadata = [
                ["NAV:", str(scheme["nav"]), "ISIN:", scheme["isin"]],
                ["Folio:", scheme["folio"], "Opening Units:", str(scheme["opening_units"])],
                ["Valuation:", str(scheme["valuation"]), "Scheme Code:", scheme["scheme_code"]],
                ["Closing Units:", str(scheme["closing_units"]), "NAV Date:", scheme["nav_date"]],
            ]
            story.append(_table(metadata, [80, 115, 105, 125]))
        elif case["layout"] == "section":
            story.append(Paragraph(f"{scheme['scheme_name']} | {scheme['amc']}", styles["Heading2"]))
            metadata = [["Folio", scheme["folio"], "ISIN", scheme["isin"]],
                        ["Code", scheme["scheme_code"], "AMC", scheme["amc"]],
                        ["Opening Units", str(scheme["opening_units"]), "Closing Units", str(scheme["closing_units"])],
                        ["NAV", str(scheme["nav"]), "Valuation", str(scheme["valuation"])]]
            story.append(_table(metadata, [75, 115, 75, 180]))
        else:
            story.extend([Paragraph(scheme["amc"], styles["Heading2"]),
                          Paragraph(scheme["scheme_name"], styles["Heading3"])])
            fields = [["Field", "Details"], ["Scheme Code", scheme["scheme_code"]],
                      ["ISIN", scheme["isin"]], ["Folio", scheme["folio"]],
                      ["Opening Units", str(scheme["opening_units"])],
                      ["Closing Units", str(scheme["closing_units"])],
                      ["NAV", str(scheme["nav"])], ["As of Date", scheme["nav_date"]],
                      ["Valuation", str(scheme["valuation"])]]
            story.append(_table(fields, [140, 260]))
        if case["layout"] == "different":
            tx_rows = [["Type", "Date", "NAV", "Units", "Amount"]]
            tx_rows += [[t["type"], f"{t['date'][8:10]}/{date(2000, int(t['date'][5:7]), 1).strftime('%b')}/{t['date'][:4]}", str(t["nav"]), str(t["units"]), str(t["amount"])] for t in scheme["transactions"]]
        else:
            tx_rows = [["Date", "Type", "Amount", "Units", "NAV"]]
            tx_rows += [[f"{t['date'][8:10]}-{t['date'][5:7]}-{t['date'][:4]}", t["type"], str(t["amount"]), str(t["units"]), str(t["nav"])] for t in scheme["transactions"]]
        widths = [70, 90, 70, 70, 90] if case["layout"] == "different" else [90, 90, 90, 70, 70]
        story.extend([Spacer(1, 8), _table(tx_rows, widths, repeat=True), Spacer(1, 16)])
    doc.build(story)


def _expected(case):
    expected_schemes = []
    errors = []
    for scheme in case["schemes"]:
        tx_total = sum(t["units"] for t in scheme["transactions"])
        s_errors = []
        if not scheme["isin"]:
            s_errors.append(f"Missing ISIN for {scheme['scheme_name']}")
        seen = set()
        for t in scheme["transactions"]:
            key = (t["date"], t["type"], t["amount"], t["units"], t["nav"])
            if key in seen:
                s_errors.append(f"Duplicate transaction found in {scheme['scheme_name']}: {t['date']}")
            seen.add(key)
        if abs(scheme["opening_units"] + tx_total - scheme["closing_units"]) > .001:
            s_errors.append(f"Opening units plus transaction units ({scheme['opening_units'] + tx_total}) does not match closing units ({scheme['closing_units']}) for {scheme['scheme_name']}")
        if scheme["nav"] <= 0:
            s_errors.append(f"Invalid NAV for {scheme['scheme_name']}: {scheme['nav']}")
        if abs(scheme["closing_units"] * scheme["nav"] - scheme["valuation"]) > .01:
            s_errors.append(f"Valuation mismatch for {scheme['scheme_name']}: expected {scheme['closing_units'] * scheme['nav']}, but got {scheme['valuation']}")
        errors.extend(s_errors)
        expected_schemes.append({
            "scheme_name": scheme["scheme_name"], "amc": scheme["amc"],
            "scheme_code": scheme["scheme_code"], "isin": scheme["isin"],
            "folio": scheme["folio"], "opening_units": scheme["opening_units"],
            "closing_units": scheme["closing_units"], "nav": scheme["nav"],
            "nav_date": scheme["nav_date"], "valuation": scheme["valuation"],
            "transaction_count": len(scheme["transactions"]),
            "transactions": scheme["transactions"], "transaction_units": tx_total,
            "validation_errors": s_errors,
        })
    return {
        "investor": case["investor"], "statement_period": case["period"],
        "scheme_count": len(expected_schemes),
        "transaction_count": sum(s["transaction_count"] for s in expected_schemes),
        "schemes": expected_schemes,
        "validation_status": "valid" if not errors else "invalid",
        "validation_errors": errors,
        "parser_support": case["parser_support"],
        "layout_family": case["layout"],
        "scanned": case["scanned"],
    }


def generate_dataset(output_dir=OUTPUT_DIR):
    output_dir = Path(output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)
    generated = []
    for name, case in build_cases().items():
        pdf_path = output_dir / f"{name}.pdf"
        _draw_pdf(pdf_path, case)
        if case["password"]:
            try:
                import pikepdf
            except ImportError as exc:
                raise RuntimeError("Generating encrypted CAS fixtures requires the existing pikepdf dependency") from exc
            with pikepdf.open(pdf_path) as pdf:
                pdf.save(pdf_path.with_suffix(".encrypted.pdf"), encryption=pikepdf.Encryption(owner=PASSWORD, user=PASSWORD, R=4))
            pdf_path.with_suffix(".encrypted.pdf").replace(pdf_path)
        if case["scanned"]:
            _make_scanned_pdf(pdf_path, case)
        expected_path = output_dir / f"{name}.expected.json"
        expected_path.write_text(json.dumps(_expected(case), indent=2, sort_keys=True) + "\n", encoding="utf-8")
        generated.append((pdf_path, expected_path))
    return generated


def _make_scanned_pdf(path, case):
    """Replace the text PDF with a raster-only page using Pillow and ReportLab."""
    from PIL import Image, ImageDraw
    from reportlab.lib.utils import ImageReader
    from reportlab.pdfgen import canvas
    image = Image.new("RGB", (1240, 1754), "white")
    draw = ImageDraw.Draw(image)
    lines = ["SYNTHETIC SCANNED CAS", f"Investor Name: {case['investor']['name']}", f"PAN: {case['investor']['pan']}"]
    for scheme in case["schemes"]:
        lines.extend([scheme["amc"], scheme["scheme_name"], f"ISIN {scheme['isin']}  Folio {scheme['folio']}"])
    for i, line in enumerate(lines):
        draw.text((80, 100 + i * 48), line, fill="black")
    image.save(str(path) + ".png")
    page = canvas.Canvas(str(path), pagesize=A4)
    page.drawImage(ImageReader(str(path) + ".png"), 0, 0, width=A4[0], height=A4[1])
    page.save()
    Path(str(path) + ".png").unlink()


SAMPLE_OUTPUT_DIR = Path(__file__).resolve().parents[1] / "data" / "sample"


def _sample_schemes():
    """Return the original compact set used by the sample validation PDFs."""
    return [
        {
            "amc": "Sunrise Mutual Fund",
            "scheme_name": "Sunrise Bluechip Fund - Direct Growth",
            "scheme_code": "SRB001", "isin": "INF000A01001", "folio": "12345678",
            "closing_units": 150.0, "nav": 125.5, "valuation": 18825.0,
            "transactions": [
                ["01-04-2026", "Purchase", "10000", "100", "100"],
                ["10-04-2026", "Purchase", "5000", "50", "100"],
                ["15-05-2026", "Redemption", "-2000", "-20", "100"],
                ["01-06-2026", "Purchase", "2000", "20", "100"],
            ],
        },
        {
            "amc": "Sunrise Mutual Fund",
            "scheme_name": "Sunrise Midcap Fund - Direct Growth",
            "scheme_code": "SRM002", "isin": "INF000A01002", "folio": "12345679",
            "closing_units": 250.0, "nav": 85.0, "valuation": 21250.0,
            "transactions": [
                ["02-04-2026", "Purchase", "8000", "100", "80"],
                ["12-04-2026", "Purchase", "4000", "50", "80"],
                ["15-05-2026", "Purchase", "4000", "50", "80"],
                ["01-06-2026", "Purchase", "4000", "50", "80"],
            ],
        },
        {
            "amc": "Horizon Mutual Fund",
            "scheme_name": "Horizon Balanced Advantage Fund - Direct Growth",
            "scheme_code": "HBA003", "isin": "INF000A01003", "folio": "87654321",
            "closing_units": 100.0, "nav": 200.0, "valuation": 20000.0,
            "transactions": [
                ["01-04-2026", "Purchase", "5000", "25", "200"],
                ["10-04-2026", "Purchase", "5000", "25", "200"],
                ["15-05-2026", "Purchase", "5000", "25", "200"],
                ["01-06-2026", "Purchase", "5000", "25", "200"],
            ],
        },
    ]


def create_pdf(filename, variant="normal"):
    """Generate one of the original ``data/sample`` validation PDFs."""
    schemes = copy.deepcopy(_sample_schemes())
    if variant == "missing_isin":
        schemes[1]["isin"] = ""
    elif variant == "duplicate_transaction":
        schemes[0]["transactions"].append(copy.deepcopy(schemes[0]["transactions"][0]))
    elif variant != "normal":
        raise ValueError(f"Unknown sample PDF variant: {variant}")

    styles = getSampleStyleSheet()
    story = [
        Paragraph("CONSOLIDATED ACCOUNT STATEMENT", styles["Title"]),
        Spacer(1, 20),
        Paragraph("Investor Details", styles["Heading1"]),
        Paragraph("Investor Name: Demo Investor", styles["Normal"]),
        Paragraph("PAN: ABCDE1234F", styles["Normal"]),
        Paragraph("Email: demo@example.com", styles["Normal"]),
        Paragraph("Statement Period: 01-Apr-2026 to 30-Jun-2026", styles["Normal"]),
        Spacer(1, 20),
    ]
    for scheme in schemes:
        story.extend([
            Paragraph(scheme["amc"], styles["Heading1"]),
            Paragraph(scheme["scheme_name"], styles["Heading2"]),
        ])
        field_rows = [
            ["Field", "Details"],
            ["Scheme Code", scheme["scheme_code"]],
            ["ISIN", scheme["isin"]],
            ["Folio", scheme["folio"]],
            ["Closing Units", str(scheme["closing_units"])],
            ["NAV", str(scheme["nav"])],
            ["Valuation", str(scheme["valuation"])],
        ]
        field_table = Table(field_rows, colWidths=[150, 250])
        field_table.setStyle(TableStyle([
            ("BACKGROUND", (0, 0), (-1, 0), colors.lightgrey),
            ("GRID", (0, 0), (-1, -1), 0.5, colors.black),
            ("PADDING", (0, 0), (-1, -1), 8),
        ]))
        transaction_rows = [["Date", "Type", "Amount", "Units", "NAV"]]
        transaction_rows.extend(scheme["transactions"])
        transaction_table = Table(transaction_rows, colWidths=[90, 80, 90, 70, 70])
        transaction_table.setStyle(TableStyle([
            ("BACKGROUND", (0, 0), (-1, 0), colors.lightgrey),
            ("GRID", (0, 0), (-1, -1), 0.5, colors.black),
            ("PADDING", (0, 0), (-1, -1), 6),
        ]))
        story.extend([
            field_table, Spacer(1, 10),
            Paragraph("Transaction History", styles["Heading3"]),
            transaction_table, Spacer(1, 20),
        ])

    SimpleDocTemplate(str(filename), pagesize=A4).build(story)


def generate_sample_fixtures(output_dir=SAMPLE_OUTPUT_DIR):
    """Generate the three original validation fixtures without replacing the extended suite."""
    output_dir = Path(output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)
    return [
        create_pdf(output_dir / "cas_demo.pdf"),
        create_pdf(output_dir / "cas_missing_isin.pdf", "missing_isin"),
        create_pdf(output_dir / "cas_duplicate_transaction.pdf", "duplicate_transaction"),
    ]


if __name__ == "__main__":
    for pdf, expected in generate_dataset():
        print(f"Generated {pdf.name} and {expected.name}")
    for pdf in generate_sample_fixtures():
        print(f"Generated {pdf.name}")
