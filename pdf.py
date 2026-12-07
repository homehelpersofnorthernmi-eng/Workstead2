import base64
from datetime import datetime
from io import BytesIO
from xml.sax.saxutils import escape

from reportlab.lib import colors
from reportlab.lib.styles import getSampleStyleSheet
from reportlab.lib.utils import ImageReader
from reportlab.platypus import Image, LongTable, Paragraph, SimpleDocTemplate, Spacer, Table

from domain import money


def format_date(value):
    parsed = datetime.fromisoformat(value)
    return f"{parsed:%b} {parsed.day}, {parsed.year}"


def make_pdf(doc):
    output = BytesIO()
    builder = SimpleDocTemplate(output, pagesize=(612, 792), rightMargin=48, leftMargin=48,
                                topMargin=44, bottomMargin=44, title=doc['kind'].title())
    styles = getSampleStyleSheet()

    def paragraph(text, style='BodyText'):
        return Paragraph(escape(str(text)).replace('\n', '<br/>'), styles[style])

    info = doc['snapshot']['business']
    heading = [paragraph(info['name'], 'Heading2'), *[
        paragraph(info[k]) for k in ('address', 'phone', 'email') if info[k]]]
    logo = ''
    if info['logo']:
        raw = BytesIO(base64.b64decode(info['logo'].split(',', 1)[1]))
        width, height = ImageReader(raw).getSize()
        scale = min(120 / width, 70 / height)
        logo = Image(raw, width * scale, height * scale, hAlign='RIGHT')
    label = doc['kind'].title()
    if doc['number'] is not None:
        label += f" #{doc['number']}"
    story = [Table([[heading, logo]], colWidths=[350, 154],
                   style=[('VALIGN', (0, 0), (-1, -1), 'TOP'), ('ALIGN', (1, 0), (1, 0), 'RIGHT')]),
             Spacer(1, 16), paragraph(label, 'Heading1'), paragraph(format_date(doc['created_at']))]
    data = doc['data']
    customer = doc['snapshot']['customer']
    story.append(paragraph(customer['name'], 'Heading3'))
    story.extend(paragraph(value) for value in (customer.get('phone'), customer.get('email'), data['property']) if value)
    story.append(Spacer(1, 10))
    rows = [['Service', 'Amount']]
    for line in data['items']:
        description = [paragraph(line['description'])]
        if line['quantity']:
            description.append(paragraph(f"{line['quantity']} × {money(line['price'])}"))
        rows.append([description, money(line['amount'])])
    story.append(LongTable(rows, colWidths=[386, 118], repeatRows=1, splitInRow=1, style=[
        ('ALIGN', (1, 0), (-1, -1), 'RIGHT'), ('VALIGN', (0, 0), (-1, -1), 'TOP'),
        ('BOTTOMPADDING', (0, 0), (-1, -1), 8), ('LINEBELOW', (0, 0), (-1, -1), .3, colors.lightgrey)]))
    totals = [['Total', money(data['total'])]]
    if doc['kind'] == 'invoice':
        totals.append(['Payments received', money(doc['received'])])
        for payment in doc.get('payments', ()):
            totals.append([f"{payment['method']} · {format_date(payment['created_at'])}", money(payment['amount'])])
            if payment.get('refunded'):
                totals.append(['Refunded', money(payment['refunded'])])
            if payment.get('refund_pending'):
                totals.append(['Refund pending', money(payment['refund_pending'])])
            if payment.get('dispute_status'):
                lost = payment.get('dispute_lost')
                totals.append([payment['dispute_status'], money(lost) if lost else ''])
        totals.append(['Balance due', money(doc['balance'])])
        if doc.get('overpaid'):
            totals.append(['Overpayment', money(doc['overpaid'])])
    story.extend([Spacer(1, 8), Table(totals, colWidths=[144, 100], hAlign='RIGHT',
                                     style=[('ALIGN', (1, 0), (1, -1), 'RIGHT')])])
    if doc['kind'] == 'invoice' and doc['balance'] == 0 and not doc.get('payment_under_review'):
        story.append(paragraph('PAID IN FULL', 'Heading3'))
    if data['notes']:
        story.extend([paragraph('Notes', 'Heading3'), paragraph(data['notes'])])
    story.extend([Spacer(1, 12), paragraph('Thank you for your business.')])
    builder.build(story)
    return output.getvalue()


def filename(doc):
    return f"Invoice-{doc['number']}.pdf" if doc['number'] is not None else 'Estimate.pdf'
