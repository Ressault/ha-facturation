"""Base SQLite : schéma, connexion, réglages."""
import json
import os
import shutil
import re
import sqlite3
from contextlib import contextmanager

DATA_DIR = os.environ.get("FACTU_DATA_DIR", "/data")
DB_PATH = os.path.join(DATA_DIR, "facturation.db")
ARCHIVE_DIR = os.path.join(DATA_DIR, "archives")

SCHEMA = """
CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,
    value TEXT
);

CREATE TABLE IF NOT EXISTS clients (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    kind TEXT NOT NULL DEFAULT 'pro',          -- 'pro' ou 'particulier'
    name TEXT NOT NULL,
    siren TEXT,
    vat_number TEXT,
    address TEXT,
    post_code TEXT,
    city TEXT,
    country TEXT NOT NULL DEFAULT 'FR',
    email TEXT,
    phone TEXT,
    pdp_address_scheme TEXT,                    -- adresse de facturation électronique (annuaire)
    pdp_address_value TEXT,
    notes TEXT,
    created_at TEXT DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS documents (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    kind TEXT NOT NULL,                         -- 'devis', 'facture', 'avoir'
    number TEXT,                                -- NULL tant que brouillon ; unique par série (devis / factures)
    status TEXT NOT NULL DEFAULT 'brouillon',
    client_id INTEGER REFERENCES clients(id),
    issue_date TEXT,
    due_date TEXT,
    validity_date TEXT,
    service_date TEXT,                          -- date / période de la prestation
    subject TEXT,
    notes TEXT,
    total_ht REAL DEFAULT 0,
    total_tva REAL DEFAULT 0,
    total_ttc REAL DEFAULT 0,
    source_devis_id INTEGER REFERENCES documents(id),
    avoir_of_id INTEGER REFERENCES documents(id),
    client_snapshot TEXT,                       -- JSON figé à l'émission
    seller_snapshot TEXT,                       -- JSON figé à l'émission
    pdf_path TEXT,
    pdp_id INTEGER,
    pdp_status TEXT,
    pdp_status_text TEXT,
    pdp_error TEXT,
    pdp_last_event_id INTEGER,
    ereport_tx_sent INTEGER DEFAULT 0,
    imported INTEGER DEFAULT 0,
    created_at TEXT DEFAULT CURRENT_TIMESTAMP,
    validated_at TEXT
);

CREATE TABLE IF NOT EXISTS lines (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    document_id INTEGER NOT NULL REFERENCES documents(id) ON DELETE CASCADE,
    position INTEGER NOT NULL,
    designation TEXT NOT NULL,
    description TEXT,
    quantity REAL NOT NULL DEFAULT 1,
    unit TEXT DEFAULT 'u',
    unit_price REAL NOT NULL DEFAULT 0,
    vat_rate REAL NOT NULL DEFAULT 20
);

CREATE TABLE IF NOT EXISTS bank_transactions (
    id TEXT PRIMARY KEY,                        -- identifiant Qonto du virement
    settled_at TEXT,
    amount REAL NOT NULL,
    label TEXT,
    reference TEXT,
    counterparty TEXT,
    status TEXT NOT NULL,                       -- rapprochee | a_verifier | ignoree
    reason TEXT,
    matched TEXT,                               -- JSON : factures réglées
    suggested_doc_id INTEGER,
    created_at TEXT DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS payments (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    document_id INTEGER NOT NULL REFERENCES documents(id) ON DELETE CASCADE,
    date TEXT NOT NULL,
    amount REAL NOT NULL,                       -- TTC encaissé (positif) ; remboursement d'avoir : positif sur l'avoir
    method TEXT,
    pdp_reported INTEGER DEFAULT 0,
    pdp_error TEXT,
    created_at TEXT DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS purchases (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    supplier TEXT NOT NULL,
    supplier_siren TEXT,
    invoice_number TEXT,
    invoice_date TEXT,
    description TEXT,
    total_ht REAL DEFAULT 0,
    total_tva REAL DEFAULT 0,
    total_ttc REAL DEFAULT 0,
    category TEXT NOT NULL DEFAULT 'biens_services',  -- ou 'immobilisation'
    deduction_date TEXT,                         -- mois où la TVA est déduite
    paid_date TEXT,
    source TEXT DEFAULT 'manuel',                -- 'manuel' ou 'pdp'
    pdp_id INTEGER UNIQUE,
    file_path TEXT,
    created_at TEXT DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS declarations (
    period TEXT PRIMARY KEY,                     -- 'YYYY-MM'
    declared_at TEXT,
    tva_nette REAL,
    credit_reporte REAL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS journal (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    at TEXT DEFAULT CURRENT_TIMESTAMP,
    level TEXT,
    message TEXT
);
"""

DEFAULT_SETTINGS = {
    "company_name": "",
    "company_trade_name": "",
    "address": "",
    "post_code": "",
    "city": "",
    "siren": "",
    "siret": "",
    "vat_number": "",
    "ape": "",
    "email": "",
    "phone": "",
    "iban": "",
    "bic": "",
    "rcs_rm": "",                     # ex. « Dispensé d'immatriculation au RCS et au RM »
    "insurance": "",                  # assurance pro si obligatoire
    "invoice_pattern": "F-{AAAA}-{NNNN}",
    "avoir_pattern": "AV-{AAAA}-{NNNN}",
    "devis_pattern": "D-{AAAA}-{NNN}",
    "invoice_reset_yearly": "1",
    "monae_job": "",
    "payment_days": "30",
    "devis_validity_days": "30",
    "default_vat_rate": "20",
    "late_penalty": "Taux des pénalités en cas de retard de paiement : taux directeur de refinancement de la BCE, "
                    "majoré de 10 points",
    "recovery_fee": "En cas de retard de paiement, indemnité forfaitaire légale pour frais de recouvrement : 40,00 €",
    "discount_terms": "Escompte en cas de paiement anticipé : aucun",
    "footer_note": "",
    "ca3_due_day": "19",
    "pdp_client_id": "",
    "pdp_client_secret": "",
    "pdp_endpoint": "https://api.superpdp.tech",
    "pdp_auto_send": "1",
    "pdp_address_scheme": "",
    "pdp_address_value": "",
    "ereporting_start": "2027-09-01",
    "last_inbox_id": "0",
    # v2
    "logo_path": "",
    "default_nature": "bnc",
    "default_payment_terms": "30-inv",
    "default_penalty_rate": "",
    "default_discount_rate": "",
    "urssaf_period": "trimestre",
    "urssaf_rate_vente": "12.3",
    "urssaf_rate_bic": "21.2",
    "urssaf_rate_bnc": "23.2",
    "ir_rate_vente": "1.0",
    "ir_rate_bic": "1.7",
    "ir_rate_bnc": "2.2",
    "versement_liberatoire": "1",
    "cfp_rate": "0.2",
    "dashboard_mode": "ht",
    "schema_version": "1",
}

SCHEMA_V2 = """
CREATE TABLE IF NOT EXISTS suppliers (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    siren TEXT,
    vat_number TEXT,
    address TEXT,
    post_code TEXT,
    city TEXT,
    country TEXT NOT NULL DEFAULT 'FR',
    email TEXT,
    phone TEXT,
    website TEXT,
    notes TEXT,
    monae_id INTEGER,
    created_at TEXT DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS recurring_purchases (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    supplier_id INTEGER REFERENCES suppliers(id),
    title TEXT NOT NULL,
    total_ht REAL DEFAULT 0,
    total_tva REAL DEFAULT 0,
    total_ttc REAL DEFAULT 0,
    category TEXT NOT NULL DEFAULT 'biens_services',
    nature TEXT DEFAULT 'services',
    method TEXT,
    every_months INTEGER NOT NULL DEFAULT 1,
    next_date TEXT NOT NULL,
    max_occurrences INTEGER,
    occurrences INTEGER NOT NULL DEFAULT 0,
    auto_paid INTEGER NOT NULL DEFAULT 1,
    active INTEGER NOT NULL DEFAULT 1,
    monae_id INTEGER,
    created_at TEXT DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS tasks_done (
    task TEXT PRIMARY KEY,
    done_at TEXT DEFAULT CURRENT_TIMESTAMP
);
"""

MIGRATIONS = [
    ("bank_transactions", "qonto_ref", "TEXT"),       # identifiant Qonto affiché (référence du paiement)
    ("documents", "sent_at", "TEXT"),                 # date d'envoi au client (case « Envoyée »)
    ("lines", "kind", "TEXT NOT NULL DEFAULT 'item'"),
    ("lines", "nature", "TEXT"),
    ("documents", "payment_terms", "TEXT"),
    ("documents", "penalty_rate", "REAL"),
    ("documents", "discount_rate", "REAL"),
    ("documents", "monae_id", "INTEGER"),
    ("documents", "cancelled_by_id", "INTEGER"),
    ("purchases", "supplier_id", "INTEGER REFERENCES suppliers(id)"),
    ("purchases", "nature", "TEXT DEFAULT 'services'"),
    ("purchases", "method", "TEXT"),
    ("purchases", "due_date", "TEXT"),
    ("purchases", "monae_id", "INTEGER"),
    ("purchases", "recurring_id", "INTEGER"),
    ("purchases", "notes", "TEXT"),
    ("purchases", "vat_rate", "REAL"),
    ("purchases", "payment_ref", "TEXT"),
    ("purchases", "draft", "INTEGER NOT NULL DEFAULT 0"),
    ("payments", "reference", "TEXT"),
    ("documents", "performed_on", "TEXT"),
    ("documents", "external_number", "TEXT"),
    ("clients", "archived", "INTEGER NOT NULL DEFAULT 0"),
    ("lines", "optional", "INTEGER NOT NULL DEFAULT 0"),
]

SCHEMA_V3 = """
CREATE TABLE IF NOT EXISTS urssaf_dues (
    period TEXT PRIMARY KEY,          -- 'YYYY-Tn' ou 'YYYY-MM'
    amount REAL NOT NULL,             -- cotisations réellement demandées par l'URSSAF
    declared_ca REAL,
    note TEXT
);
CREATE TABLE IF NOT EXISTS services (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    designation TEXT NOT NULL,
    description TEXT DEFAULT '',
    unit TEXT DEFAULT 'u',
    unit_price REAL DEFAULT 0,
    vat_rate REAL DEFAULT 20,
    nature TEXT,
    position INTEGER DEFAULT 0
);
CREATE TABLE IF NOT EXISTS urssaf_payments (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    period TEXT NOT NULL,
    date TEXT NOT NULL,
    amount REAL NOT NULL,
    reference TEXT,
    created_at TEXT DEFAULT CURRENT_TIMESTAMP
);
"""


SERVICES_SEED = [
    ("Perspectives extérieures", "- Mise en texture\n- Habillage\n- Mise en lumière\n- Post-production", 450),
    ("Perspectives intérieures", "- Mise en texture\n- Habillage\n- Mise en lumière\n- Post-production", 400),
    ("Plan de masse", "- Habillage graphique 2D (noms des rue, boussole, etc)", 200),
    ("Visite virtuelle", "- XX images 360° (125€/u) (X séjour / X cuisine / X dégagement / X chambres / X salle d'eau / "
                         "X SDB / X Balcons)\n- Intégration hotspot et génération de la visite (125€)", 125),
    ("Cyclorama", "- Mise en texture\n- Habillage\n- Mise en lumière\n- Post-production\n- Intégrations Hotspots", 500),
]


OLD_MENTIONS = {
    "late_penalty": "Pénalités de retard : 3 fois le taux d'intérêt légal",
    "recovery_fee": "Indemnité forfaitaire pour frais de recouvrement en cas de retard de paiement : 40 €",
    "discount_terms": "Pas d'escompte pour paiement anticipé",
}


def update_mentions(conn):
    """Mentions reprises de MonAE : remplace les anciens textes par défaut (jamais un texte modifié à la main)."""
    for k, old in OLD_MENTIONS.items():
        conn.execute("UPDATE settings SET value = ? WHERE key = ? AND value = ?", (DEFAULT_SETTINGS[k], k, old))


def seed_first_name(conn):
    """Prénom de l'accueil : renseigné une fois d'après le nom de l'entreprise s'il contient « Antonin »."""
    cur = conn.execute("SELECT value FROM settings WHERE key = 'first_name'").fetchone()
    if cur and (cur[0] or "").strip():
        return
    name = conn.execute("SELECT value FROM settings WHERE key = 'company_name'").fetchone()
    for w in ((name[0] if name else "") or "").split():
        if w.lower() == "antonin":
            conn.execute("INSERT OR REPLACE INTO settings(key, value) VALUES ('first_name', 'Antonin')")


def seed_services(conn):
    """Prestations d'Antonin, ajoutées une seule fois (il peut ensuite les modifier ou les supprimer)."""
    done = conn.execute("SELECT value FROM settings WHERE key = 'services_seeded'").fetchone()
    if done and done[0] == "1":
        return
    if not conn.execute("SELECT 1 FROM services").fetchone():
        for i, (name, desc, price) in enumerate(SERVICES_SEED):
            conn.execute("INSERT INTO services(designation, description, unit, unit_price, vat_rate, nature, position) "
                         "VALUES (?, ?, 'u', ?, 20, 'bnc', ?)", (name, desc, price, i))
    conn.execute("INSERT OR REPLACE INTO settings(key, value) VALUES ('services_seeded', '1')")


def connect():
    os.makedirs(DATA_DIR, exist_ok=True)
    os.makedirs(ARCHIVE_DIR, exist_ok=True)
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


@contextmanager
def transaction():
    conn = connect()
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def split_numbering():
    """Devis et factures ont chacun leur numérotation (comme sur MonAE : devis n° 245 et facture n° 245
    peuvent coexister). Les anciennes bases avaient un numéro unique toutes séries confondues : on refait
    la table sans cette contrainte (copie de sécurité de la base juste avant)."""
    if not os.path.exists(DB_PATH):
        return
    conn = sqlite3.connect(DB_PATH)
    try:
        row = conn.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='documents'").fetchone()
        if not row or not re.search(r"\bnumber\s+TEXT\s+UNIQUE", row[0]):
            return
        conn.close()
        shutil.copy2(DB_PATH, DB_PATH + ".avant-numerotation-devis")
        conn = sqlite3.connect(DB_PATH, isolation_level=None)
        conn.execute("PRAGMA foreign_keys = OFF")
        conn.execute("BEGIN")
        new_sql = re.sub(r"\bnumber\s+TEXT\s+UNIQUE", "number TEXT", row[0], count=1)
        new_sql = re.sub(r"CREATE TABLE\s+(IF NOT EXISTS\s+)?\"?documents\"?", "CREATE TABLE documents_new", new_sql, count=1)
        conn.execute(new_sql)
        conn.execute("INSERT INTO documents_new SELECT * FROM documents")
        conn.execute("DROP TABLE documents")
        conn.execute("ALTER TABLE documents_new RENAME TO documents")
        if conn.execute("PRAGMA foreign_key_check").fetchall():
            conn.execute("ROLLBACK")
            raise RuntimeError("Numérotation des devis : contrôle des liens en échec, base inchangée.")
        conn.execute("COMMIT")
    finally:
        conn.close()


def monae_quote_numbers(conn):
    """Devis importés de MonAE : « MONAE-D245 » redevient « 245 », comme sur le PDF d'origine. La numérotation
    des devis continue ensuite à la suite (246, 247…) si elle n'a pas été personnalisée."""
    rows = conn.execute("SELECT id, number FROM documents WHERE kind = 'devis' AND number LIKE 'MONAE-D%'").fetchall()
    for r in rows:
        plain = r["number"][len("MONAE-D"):]
        if plain and not number_taken(conn, "devis", plain, r["id"]):
            conn.execute("UPDATE documents SET number = ? WHERE id = ?", (plain, r["id"]))
    if rows:
        cur = conn.execute("SELECT value FROM settings WHERE key = 'devis_pattern'").fetchone()
        if not cur or cur[0] in ("", "D-{AAAA}-{NNN}"):
            top = conn.execute("SELECT MAX(CAST(number AS INTEGER)) FROM documents WHERE kind = 'devis' "
                               "AND number GLOB '[0-9]*' AND number NOT GLOB '*[^0-9]*'").fetchone()[0] or 0
            conn.execute("INSERT OR REPLACE INTO settings(key, value) VALUES ('devis_pattern', '{N}')")
            conn.execute("INSERT OR REPLACE INTO settings(key, value) VALUES ('devis_next', ?)", (str(top + 1),))


def number_taken(conn, kind, number, exclude_id=None):
    """Un numéro est pris s'il existe déjà dans la même série : devis d'un côté, factures et avoirs de l'autre."""
    return conn.execute(
        "SELECT 1 FROM documents WHERE number = ? AND (kind = 'devis') = (? = 'devis') AND id IS NOT ?",
        (number, kind, exclude_id)).fetchone() is not None


def init_db():
    split_numbering()
    with transaction() as conn:
        conn.executescript(SCHEMA)
        conn.executescript(SCHEMA_V2)
        conn.executescript(SCHEMA_V3)
        seed_services(conn)
        seed_first_name(conn)
        for table, col, decl in MIGRATIONS:
            cols = {r["name"] for r in conn.execute(f"PRAGMA table_info({table})").fetchall()}
            if col not in cols:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {col} {decl}")
        for k, v in DEFAULT_SETTINGS.items():
            conn.execute("INSERT OR IGNORE INTO settings(key, value) VALUES (?, ?)", (k, v))
        update_mentions(conn)
        if not conn.execute("SELECT 1 FROM settings WHERE key = 'sent_backfill_done'").fetchone():
            # à la mise en place de la case « Envoyée » : toutes les factures et avoirs déjà émis sont envoyés
            conn.execute("UPDATE documents SET sent_at = COALESCE(issue_date, date('now')) WHERE kind IN "
                         "('facture', 'avoir') AND status <> 'brouillon' AND number IS NOT NULL AND sent_at IS NULL")
            conn.execute("INSERT INTO settings(key, value) VALUES ('sent_backfill_done', '1')")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_docs_kind_date ON documents(kind, issue_date)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_pay_date ON payments(date)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_lines_doc ON lines(document_id)")
        conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_doc_number ON documents((kind = 'devis'), number)")
        monae_quote_numbers(conn)


def get_settings(conn=None):
    own = conn is None
    conn = conn or connect()
    try:
        rows = conn.execute("SELECT key, value FROM settings").fetchall()
        s = dict(DEFAULT_SETTINGS)
        s.update({r["key"]: r["value"] for r in rows})
        return s
    finally:
        if own:
            conn.close()


def set_settings(values: dict, conn=None):
    own = conn is None
    conn = conn or connect()
    try:
        for k, v in values.items():
            conn.execute(
                "INSERT INTO settings(key, value) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (k, "" if v is None else str(v)),
            )
        if own:
            conn.commit()
    finally:
        if own:
            conn.close()


def log(conn, level, message):
    conn.execute("INSERT INTO journal(level, message) VALUES (?, ?)", (level, message[:2000]))


def dumps(obj):
    return json.dumps(obj, ensure_ascii=False)


def loads(text, default=None):
    if not text:
        return default
    try:
        return json.loads(text)
    except ValueError:
        return default
