PRAGMA foreign_keys = ON;
CREATE TABLE IF NOT EXISTS business (
    id INTEGER PRIMARY KEY CHECK (id=1), data TEXT NOT NULL, invoice_seq INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS customers (
    id TEXT PRIMARY KEY, data TEXT NOT NULL, version INTEGER NOT NULL DEFAULT 1
);
CREATE TABLE IF NOT EXISTS documents (
    id TEXT PRIMARY KEY, customer_id TEXT NOT NULL REFERENCES customers,
    kind TEXT NOT NULL CHECK (kind IN ('estimate','invoice')),
    created_at TEXT NOT NULL, data TEXT NOT NULL, snapshot TEXT NOT NULL,
    number INTEGER UNIQUE, source_id TEXT UNIQUE REFERENCES documents,
    sent_at TEXT, approved_at TEXT, payment_ever INTEGER NOT NULL DEFAULT 0,
    revision INTEGER NOT NULL DEFAULT 1, delivery_version INTEGER NOT NULL DEFAULT 1,
    CHECK ((kind='invoice') = (number IS NOT NULL)),
    CHECK (source_id IS NULL OR kind='invoice')
);
CREATE TABLE IF NOT EXISTS drafts (
    id TEXT PRIMARY KEY, customer_id TEXT NOT NULL REFERENCES customers,
    kind TEXT NOT NULL CHECK (kind IN ('estimate','invoice')), created_at TEXT NOT NULL,
    data TEXT NOT NULL, original_id TEXT UNIQUE REFERENCES documents,
    source_id TEXT UNIQUE REFERENCES documents, base_revision INTEGER,
    version INTEGER NOT NULL DEFAULT 1, seed_property TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS revisions (
    document_id TEXT NOT NULL REFERENCES documents, revision INTEGER NOT NULL,
    data TEXT NOT NULL, sent_at TEXT, replaced_at TEXT NOT NULL,
    PRIMARY KEY (document_id,revision)
);
CREATE TABLE IF NOT EXISTS payments (
    id TEXT PRIMARY KEY, document_id TEXT NOT NULL REFERENCES documents,
    created_at TEXT NOT NULL, amount INTEGER NOT NULL CHECK (amount>=0),
    method TEXT NOT NULL, version INTEGER NOT NULL DEFAULT 1
);
CREATE TABLE IF NOT EXISTS corrections (
    payment_id TEXT NOT NULL REFERENCES payments, version INTEGER NOT NULL,
    corrected_at TEXT NOT NULL, previous_amount INTEGER NOT NULL,
    previous_method TEXT NOT NULL, PRIMARY KEY (payment_id,version)
);
CREATE INDEX IF NOT EXISTS history_documents ON documents(customer_id,created_at);
CREATE INDEX IF NOT EXISTS history_drafts ON drafts(customer_id,created_at);
CREATE INDEX IF NOT EXISTS invoice_payments ON payments(document_id,created_at);
CREATE TRIGGER IF NOT EXISTS document_lock
BEFORE UPDATE OF data, snapshot, number, source_id, customer_id, kind, created_at ON documents
WHEN OLD.approved_at IS NOT NULL OR
    (OLD.kind='invoice' AND (OLD.sent_at IS NOT NULL OR OLD.source_id IS NOT NULL OR OLD.payment_ever))
BEGIN SELECT RAISE(ABORT,'Document details are permanently locked'); END;
CREATE TRIGGER IF NOT EXISTS permanent_state
BEFORE UPDATE ON documents
WHEN (OLD.approved_at IS NOT NULL AND NEW.approved_at IS NOT OLD.approved_at) OR
     (OLD.payment_ever AND NOT NEW.payment_ever) OR
     (OLD.kind='invoice' AND OLD.sent_at IS NOT NULL AND NEW.sent_at IS NOT OLD.sent_at)
BEGIN SELECT RAISE(ABORT,'Document status is permanently locked'); END;
CREATE TRIGGER IF NOT EXISTS payment_locks_invoice
AFTER INSERT ON payments
BEGIN UPDATE documents SET payment_ever=1, delivery_version=delivery_version+1 WHERE id=NEW.document_id; END;
CREATE TRIGGER IF NOT EXISTS payment_correction_invalidates_delivery
AFTER UPDATE ON payments
BEGIN UPDATE documents SET delivery_version=delivery_version+1 WHERE id=NEW.document_id; END;
CREATE TABLE IF NOT EXISTS saves (
    draft_id TEXT PRIMARY KEY, document_id TEXT NOT NULL REFERENCES documents
);
CREATE TRIGGER IF NOT EXISTS approved_conversion
BEFORE INSERT ON documents
WHEN NEW.source_id IS NOT NULL AND NOT EXISTS (
    SELECT 1 FROM documents WHERE id=NEW.source_id AND kind='estimate' AND approved_at IS NOT NULL
      AND customer_id=NEW.customer_id AND data=NEW.data AND snapshot=NEW.snapshot
)
BEGIN SELECT RAISE(ABORT,'Conversion must match the approved estimate'); END;
CREATE TABLE IF NOT EXISTS delivery_links (
    token_hash TEXT PRIMARY KEY,
    document_id TEXT NOT NULL REFERENCES documents,
    delivery_version INTEGER NOT NULL,
    expires INTEGER NOT NULL,
    filename TEXT NOT NULL,
    pdf BLOB NOT NULL
);
CREATE INDEX IF NOT EXISTS delivery_link_expiry ON delivery_links(expires);
CREATE TABLE IF NOT EXISTS stripe_connection (
    id INTEGER PRIMARY KEY CHECK (id=1),
    account_id TEXT NOT NULL UNIQUE
);
CREATE TABLE IF NOT EXISTS stripe_attempts (
    id TEXT PRIMARY KEY, document_id TEXT NOT NULL REFERENCES documents,
    account_id TEXT NOT NULL, amount INTEGER NOT NULL CHECK (amount>0),
    state TEXT NOT NULL CHECK (state IN ('pending','closed','paid')),
    session_id TEXT UNIQUE, checkout_url TEXT, intent_id TEXT UNIQUE,
    return_url TEXT NOT NULL, created INTEGER NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS stripe_one_pending_checkout
ON stripe_attempts(document_id) WHERE state='pending';
CREATE TABLE IF NOT EXISTS stripe_payment_links (
    token_hash TEXT PRIMARY KEY REFERENCES delivery_links ON DELETE CASCADE,
    revision INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS stripe_payment_adjustments (
    payment_id TEXT PRIMARY KEY REFERENCES payments,
    refunded INTEGER NOT NULL CHECK (refunded>=0),
    dispute_lost INTEGER NOT NULL CHECK (dispute_lost>=0),
    dispute_status TEXT NOT NULL,
    refund_pending INTEGER NOT NULL CHECK (refund_pending>=0)
);
CREATE VIEW IF NOT EXISTS payment_credits AS
SELECT payments.*,
       max(0, amount - coalesce(refunded,0) - coalesce(dispute_lost,0)) AS credited,
       coalesce(refunded,0) AS refunded,
       coalesce(dispute_lost,0) AS dispute_lost,
       coalesce(dispute_status,'') AS dispute_status,
       coalesce(refund_pending,0) AS refund_pending
FROM payments LEFT JOIN stripe_payment_adjustments ON payment_id=payments.id;

BEGIN IMMEDIATE;
DROP TRIGGER IF EXISTS payment_insert_balance;
DROP TRIGGER IF EXISTS payment_update_balance;
CREATE TRIGGER payment_insert_balance
BEFORE INSERT ON payments
WHEN NEW.amount <= 0 OR NOT EXISTS (
    SELECT 1 FROM documents WHERE id=NEW.document_id AND kind='invoice'
      AND (NEW.amount <= json_extract(data,'$.total') -
          COALESCE((SELECT sum(credited) FROM payment_credits WHERE document_id=NEW.document_id),0)
        OR EXISTS (SELECT 1 FROM stripe_attempts WHERE id=NEW.id
          AND document_id=NEW.document_id AND amount=NEW.amount AND state='pending'))
)
BEGIN SELECT RAISE(ABORT,'Payment exceeds the available balance'); END;
CREATE TRIGGER payment_update_balance
BEFORE UPDATE ON payments
WHEN NEW.document_id IS NOT OLD.document_id OR NEW.created_at IS NOT OLD.created_at OR
    EXISTS (SELECT 1 FROM stripe_attempts WHERE id=OLD.id AND state='paid') OR NOT EXISTS (
    SELECT 1 FROM documents WHERE id=OLD.document_id AND kind='invoice'
      AND NEW.amount <= max(OLD.amount, json_extract(data,'$.total') -
          COALESCE((SELECT sum(credited) FROM payment_credits WHERE document_id=OLD.document_id AND id<>OLD.id),0))
)
BEGIN SELECT RAISE(ABORT,'Payment correction exceeds the available balance or the payment is managed by Stripe'); END;
COMMIT;

CREATE TRIGGER IF NOT EXISTS stripe_payment_no_delete
BEFORE DELETE ON payments
WHEN EXISTS (SELECT 1 FROM stripe_attempts WHERE id=OLD.id AND state='paid')
BEGIN SELECT RAISE(ABORT,'Stripe payments must be managed in Stripe'); END;

CREATE TRIGGER IF NOT EXISTS stripe_paid_attempt_no_delete
BEFORE DELETE ON stripe_attempts WHEN OLD.state='paid'
BEGIN SELECT RAISE(ABORT,'Stripe payment references are permanent'); END;

CREATE TRIGGER IF NOT EXISTS stripe_paid_attempt_immutable
BEFORE UPDATE ON stripe_attempts
WHEN OLD.state='paid' AND (
    NEW.id IS NOT OLD.id OR NEW.document_id IS NOT OLD.document_id OR
    NEW.account_id IS NOT OLD.account_id OR NEW.amount IS NOT OLD.amount OR
    NEW.state IS NOT OLD.state OR NEW.session_id IS NOT OLD.session_id OR
    NEW.intent_id IS NOT OLD.intent_id
)
BEGIN SELECT RAISE(ABORT,'Stripe payment references are permanent'); END;
