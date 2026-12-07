import base64
from io import BytesIO
from xml.sax.saxutils import escape

from reportlab.lib import colors
from reportlab.lib.styles import getSampleStyleSheet
from reportlab.lib.utils import ImageReader
from reportlab.platypus import Image, LongTable, Paragraph, SimpleDocTemplate, Spacer, Table

from domain import money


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
    story = [Table([[heading, logo]], colWidths=[350, 154],
                   style=[('VALIGN', (0, 0), (-1, -1), 'TOP'), ('ALIGN', (1, 0), (1, 0), 'RIGHT')]),
             Spacer(1, 16), paragraph(doc['kind'].title(), 'Title'),
             paragraph(doc['created_at'][:10])]
    if doc['number'] is not None:
        story.append(paragraph(f"Invoice #{doc['number']}"))
    data = doc['data']
    story.extend([paragraph(doc['snapshot']['customer']['name'], 'Heading3'),
                  paragraph(data['property']), Spacer(1, 10)])
    rows = [['Service', 'Quantity', 'Rate', 'Amount']]
    for line in data['items']:
        rows.append([paragraph(line['description']), line['quantity'] or '',
                     money(line['price']) if line['quantity'] else '', money(line['amount'])])
    story.append(LongTable(rows, colWidths=[236, 80, 88, 100], repeatRows=1, splitInRow=1, style=[
        ('BACKGROUND', (0, 0), (-1, 0), colors.HexColor('#EDF2F7')),
        ('ALIGN', (1, 0), (-1, -1), 'RIGHT'), ('VALIGN', (0, 0), (-1, -1), 'TOP'),
        ('BOTTOMPADDING', (0, 0), (-1, -1), 8), ('LINEBELOW', (0, 0), (-1, -1), .3, colors.lightgrey)]))
    totals = [['Total', money(data['total'])]]
    if doc['kind'] == 'invoice':
        totals += [['Payments received', money(doc['received'])], ['Balance due', money(doc['balance'])]]
    story.extend([Spacer(1, 8), Table(totals, colWidths=[144, 100], hAlign='RIGHT',
                                     style=[('ALIGN', (1, 0), (1, -1), 'RIGHT')])])
    if data['notes']:
        story.extend([paragraph('Notes', 'Heading3'), paragraph(data['notes'])])
    story.extend([Spacer(1, 12), paragraph('Thank you for your business.')])
    builder.build(story)
    return output.getvalue()


def filename(doc):
    return f"Invoice-{doc['number']}.pdf" if doc['number'] is not None else 'Estimate.pdf'
