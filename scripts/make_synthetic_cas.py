from reportlab.lib.pagesizes import A4
from reportlab.platypus import SimpleDocTemplate, Paragraph, Spacer, Table, TableStyle
from reportlab.lib.styles import getSampleStyleSheet 
from reportlab.lib import colors

schemes = [
    {
        "amc": "Sunrise Mutual Fund",
        "scheme_name": "Sunrise Bluechip Fund - Direct Growth",
        "scheme_code": "SRB001",
        "isin": "INF000A01001",
        "folio": "12345678",
        "closing_units": 150.0,
        "nav": 125.50,
        "valuation": 18825.00,
        "transactions": [
            ["01-04-2026", "Purchase", "10000", "100", "100"],
            ["10-04-2026", "Purchase", "5000", "50", "100"],
            ["15-05-2026", "Redemption", "-2000", "-20", "100"],
            ["01-06-2026", "Purchase", "2000", "20", "100"],
        ]
    },
    {
        "amc": "Sunrise Mutual Fund",
        "scheme_name": "Sunrise Midcap Fund - Direct Growth",
        "scheme_code": "SRM002",
        "isin": "INF000A01002",
        "folio": "12345679",
        "closing_units": 200.0,
        "nav": 85.0,
        "valuation": 17000.0,
        "transactions": [
            ["02-04-2026", "Purchase", "8000", "100", "80"],
            ["12-04-2026", "Purchase", "4000", "50", "80"],
            ["15-05-2026", "Purchase", "4000", "50", "80"],
            ["01-06-2026", "Purchase", "4000", "50", "80"],
        ]
    },
    {
        "amc": "Horizon Mutual Fund",
        "scheme_name": "Horizon Balanced Advantage Fund - Direct Growth",
        "scheme_code": "HBA003",
        "isin": "INF000A01003",
        "folio": "87654321",
        "closing_units": 100.0,
        "nav": 200.0,
        "valuation": 20000.0,
        "transactions": [
            ["01-04-2026", "Purchase", "5000", "25", "200"],
            ["10-04-2026", "Purchase", "5000", "25", "200"],
            ["15-05-2026", "Purchase", "5000", "25", "200"],
            ["01-06-2026", "Purchase", "5000", "25", "200"],
        ]
    }
]

def create_pdf(filename, variant='normal'):
    import copy
    pdf_schemes = copy.deepcopy(schemes)

    if variant == 'missing_isin':
        pdf_schemes[1]['isin'] = ''
    elif variant == "duplicate_transaction":
        pdf_schemes[0]["transactions"].append(
            copy.deepcopy(pdf_schemes[0]["transactions"][0])
        )
    styles = getSampleStyleSheet()
    elements = []

    

    doc = SimpleDocTemplate(
        filename,
        pagesize=A4
    )

    styles = getSampleStyleSheet()
    elements = []
    elements.append(Paragraph("CONSOLIDATED ACCOUNT STATEMENT", styles['Title']))
    elements.append(Spacer(1,20))

    elements.append(Paragraph('Investor Details', styles['Heading1']))
    elements.append(Paragraph('Investor Name: Demo Investor', styles['Normal']))
    elements.append(Paragraph('PAN: ABCDE1234F', styles['Normal']))
    elements.append(Paragraph("Email: demo@example.com", styles["Normal"]))
    elements.append(Paragraph("Statement Period: 01-Apr-2026 to 30-Jun-2026", styles["Normal"]))
    elements.append(Spacer(1, 20))

    for scheme in pdf_schemes:

        elements.append(
            Paragraph(scheme["amc"], styles["Heading1"])
        )

        elements.append(
            Paragraph(scheme["scheme_name"], styles["Heading2"])
        )

        scheme_data = [
        ["Field", "Details"],
        ["Scheme Code", scheme["scheme_code"]],
        ["ISIN", scheme["isin"]],
        ["Folio", scheme["folio"]],
        ["Closing Units", str(scheme["closing_units"])],
        ["NAV", str(scheme["nav"])],
        ["Valuation", str(scheme["valuation"])]
        ]

        scheme_table = Table(scheme_data, colWidths=[150, 250])

        scheme_table.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, 0), colors.lightgrey),
        ("GRID", (0, 0), (-1, -1), 0.5, colors.black),
        ("PADDING", (0, 0), (-1, -1), 8),
        ]))

        elements.append(scheme_table)
        elements.append(Spacer(1, 10))

        # Transaction rows are lists: [date, type, amount, units, nav].
        transaction_data = [["Date", "Type", "Amount", "Units", "NAV"]]
        for transaction in scheme["transactions"]:
            transaction_data.append([
                transaction[0],
                transaction[1],
                str(transaction[2]),
                str(transaction[3]),
                str(transaction[4]),
            ])

        transaction_table = Table(
            transaction_data,
            colWidths=[90, 80, 90, 70, 70],
        )
        transaction_table.setStyle(TableStyle([
            ("BACKGROUND", (0, 0), (-1, 0), colors.lightgrey),
            ("GRID", (0, 0), (-1, -1), 0.5, colors.black),
            ("PADDING", (0, 0), (-1, -1), 6),
        ]))

        elements.append(Paragraph("Transaction History", styles["Heading3"]))
        elements.append(transaction_table)
        elements.append(Spacer(1, 20))
    
    
    doc.build(elements)

if __name__ == '__main__':
    create_pdf('cas_demo.pdf')
    create_pdf('cas_missing_isin.pdf', 'missing_isin')
    create_pdf('cas_duplicate_transaction.pdf', 'duplicate_transaction')
