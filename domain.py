import re
from decimal import Decimal, ROUND_HALF_UP
from datetime import datetime, timezone

METHODS = ('Cash', 'Check', 'Card', 'Bank transfer', 'Other')
MAX_CENTS = 99999999999


class Problem(Exception):
    def __init__(self, message, status=400, **details):
        super().__init__(message)
        self.status = status
        self.details = details


def now():
    return datetime.now(timezone.utc).isoformat(timespec='milliseconds')


def clean(value, limit=4000):
    if not isinstance(value, str) or len(value) > limit:
        raise Problem('A text field is invalid or too long.')
    return value.strip()


def cents(value):
    if not isinstance(value, str) or not re.fullmatch(r'\d{1,9}(?:\.\d{1,2})?', value.strip()):
        raise Problem('Enter a nonnegative amount with up to two decimal places.')
    return int(Decimal(value.strip()) * 100)


def normalize_document(payload):
    items = payload.get('items')
    if not isinstance(items, list) or not 1 <= len(items) <= 100:
        raise Problem('Add between 1 and 100 services.')
    lines = []
    for item in items:
        if not isinstance(item, dict):
            raise Problem('Invalid service.')
        description = clean(item.get('description', ''), 500)
        if not description:
            raise Problem('Enter a description for each service.')
        price = cents(item.get('price', ''))
        quantity = None
        amount = price
        if item.get('rated') is True:
            quantity_text = clean(item.get('quantity', ''), 32)
            if not re.fullmatch(r'(?:\d{1,9}(?:\.\d{1,12})?|\.\d{1,12})', quantity_text):
                raise Problem('Enter a positive, finite quantity.')
            number = Decimal(quantity_text)
            if number <= 0:
                raise Problem('Enter a positive, finite quantity.')
            quantity = format(number.normalize(), 'f')
            amount = int((number * price).quantize(Decimal('1'), rounding=ROUND_HALF_UP))
        lines.append(dict(description=description, price=price, quantity=quantity, amount=amount))
    total = sum(line['amount'] for line in lines)
    if not 0 < total <= MAX_CENTS:
        raise Problem('Enter services with a total greater than zero and under $1 billion.')
    return dict(items=lines, total=total, property=clean(payload.get('property', ''), 500),
                notes=clean(payload.get('notes', '')))


def editable(doc):
    return not (doc['approved_at'] or (doc['kind'] == 'invoice' and
                (doc['sent_at'] or doc['source_id'] or doc['payment_ever'])))


def money(amount):
    return f'${amount // 100:,}.{amount % 100:02d}'


def form_from(data):
    return dict(property=data['property'], notes=data['notes'], items=[
        dict(description=line['description'], price=f"{line['price'] // 100}.{line['price'] % 100:02d}",
             rated=line['quantity'] is not None, quantity=line['quantity'] or '1')
        for line in data['items']])
