"""Rapprochement bancaire Qonto : les virements reçus règlent automatiquement les factures.

L'appli lit les virements entrants du compte Qonto (API Qonto, clé « identifiant + clé secrète » saisie dans
Réglages, lecture seule de fait : on n'appelle que des routes GET). Pour chaque virement :
  1. on relève les numéros cités dans la référence (« IMAGES CREATIONS 465 ET 474 », « F457 ET 435 »,
     « FACT 468-472 ») ;
  2. si ces numéros désignent des factures non soldées dont le reste à payer correspond au montant reçu,
     chaque facture reçoit son règlement (date du virement, virement, référence du virement) ;
  3. un seul numéro et un montant plus petit : règlement partiel ;
  4. sinon le virement attend une vérification (avec une proposition si une seule facture a ce montant).
Un virement n'est jamais traité deux fois (identifiant Qonto conservé).
"""
import itertools
import json
import re
from datetime import date, datetime, timedelta
from decimal import Decimal

import requests

import db
import logic
from calc import money

API = "https://thirdparty.qonto.com/v2"


class QontoError(Exception):
    pass


def configured(settings):
    return bool(settings.get("qonto_login") and settings.get("qonto_secret_key"))


class Api:
    def __init__(self, login, secret):
        self.s = requests.Session()
        self.s.headers.update({"Authorization": f"{login.strip()}:{secret.strip()}", "Accept": "application/json"})

    def get(self, path, **params):
        try:
            r = self.s.get(API + path, params=params, timeout=30)
        except requests.RequestException as e:
            raise QontoError(f"Qonto injoignable : {e}") from e
        if r.status_code == 401:
            raise QontoError("Identifiant ou clé secrète Qonto refusés.")
        if r.status_code >= 400:
            raise QontoError(f"Qonto a répondu {r.status_code} : {r.text[:200]}")
        return r.json()

    def main_account(self):
        accounts = self.get("/bank_accounts").get("bank_accounts") or []
        acc = next((a for a in accounts if a.get("main")), accounts[0] if accounts else None)
        if not acc:
            raise QontoError("Aucun compte Qonto trouvé.")
        return acc

    def credits(self, account_id, since):
        page, out = 1, []
        while True:
            data = self.get("/transactions", bank_account_id=account_id, side="credit", **{"status[]": "completed"},
                            settled_at_from=since, sort_by="settled_at:asc", per_page=100, page=page)
            out += data.get("transactions") or []
            nxt = (data.get("meta") or {}).get("next_page")
            if not nxt:
                return out
            page = nxt


# -- rapprochement ---------------------------------------------------------------

def numbers_in(text):
    """Numéros cités : « 465 ET 474 » → [465, 474] ; « 468-472 » → [468, 472] et la plage 468…472."""
    text = text or ""
    found, ranges = [], []
    for a, b in re.findall(r"(?<!\d)(\d{1,6})\s*(?:-|à|au)\s*(\d{1,6})(?!\d)", text):
        a, b = int(a), int(b)
        if a < b <= a + 20:
            ranges.append(list(range(a, b + 1)))
    for n in re.findall(r"(?<![\d/.,])[A-Za-z]{0,3}(\d{1,6})(?![\d/.,])", text):
        if int(n) not in found:
            found.append(int(n))
    return found, ranges


def open_invoices(conn, numbers):
    """Factures émises non soldées dont le numéro est cité, avec leur reste à payer."""
    out = []
    for n in numbers:
        d = conn.execute("SELECT * FROM documents WHERE kind='facture' AND number=? AND status IN ('emise','partielle')",
                         (str(n),)).fetchone()
        if d:
            rest = money(d["total_ttc"]) - logic.credited_amount(conn, d["id"]) - logic.paid_amount(conn, d["id"])
            if rest > 0:
                out.append({"id": d["id"], "number": d["number"], "rest": rest, "client_id": d["client_id"]})
    return out


def match(conn, tx):
    """Renvoie (factures et montants à régler, raison) ou ([], raison) si rien de sûr."""
    amount = money(Decimal(str(tx["amount"])))
    text = " ".join(filter(None, [tx.get("reference"), tx.get("note"), tx.get("label")]))
    found, ranges = numbers_in(text)
    tried = []
    for nums in [found] + ranges:
        if nums and nums not in tried:
            tried.append(nums)
    for nums in tried:
        inv = open_invoices(conn, nums)
        if not inv:
            continue
        if abs(sum(i["rest"] for i in inv) - amount) <= Decimal("0.01"):
            return [(i, i["rest"]) for i in inv], "numéros et montant"
        for k in range(len(inv) - 1, 0, -1):  # une partie seulement des factures citées
            for combo in itertools.combinations(inv, k):
                if abs(sum(i["rest"] for i in combo) - amount) <= Decimal("0.01"):
                    return [(i, i["rest"]) for i in combo], "numéros et montant"
        if len(inv) == 1 and amount < inv[0]["rest"]:
            return [(inv[0], amount)], "règlement partiel"
    return [], "à vérifier"


def already_paid(conn, tx):
    """Les factures citées sont déjà soldées (règlement saisi à la main ou repris de MonAE)."""
    found, _ = numbers_in(" ".join(filter(None, [tx.get("reference"), tx.get("note"), tx.get("label")])))
    out = []
    for n in found:
        d = conn.execute("SELECT id, number FROM documents WHERE kind='facture' AND number=? AND status='payee'",
                         (str(n),)).fetchone()
        if d:
            out.append({"id": d["id"], "number": d["number"], "amount": 0})
    return out


def suggestion(conn, tx):
    """Une seule facture ouverte a exactement ce reste à payer : on la propose (sans l'appliquer)."""
    amount = money(Decimal(str(tx["amount"])))
    hits = []
    for d in conn.execute("SELECT * FROM documents WHERE kind='facture' AND status IN ('emise','partielle')"):
        rest = money(d["total_ttc"]) - logic.credited_amount(conn, d["id"]) - logic.paid_amount(conn, d["id"])
        if abs(rest - amount) <= Decimal("0.01"):
            hits.append(d["id"])
    return hits[0] if len(hits) == 1 else None


def apply(conn, tx, pairs):
    day = (tx.get("settled_at") or tx.get("emitted_at") or date.today().isoformat())[:10]
    # référence du paiement = identifiant de la transaction Qonto (« ei-ressault-antonin-…-transaction-… »),
    # celui affiché dans Qonto ; à défaut, le motif du virement
    ref = (tx.get("transaction_id") or tx.get("reference") or tx.get("label") or "").strip()
    done = []
    for inv, amt in pairs:
        logic.add_payment(conn, inv["id"], day, amt, "virement", ref)
        done.append({"id": inv["id"], "number": inv["number"], "amount": float(amt)})
    return done


class _Static:
    """Source de virements déjà connus (saisie ponctuelle à partir des données Qonto)."""
    def __init__(self, txs):
        self.txs = txs

    def main_account(self):
        return {"id": "static"}

    def credits(self, account_id, since):
        return self.txs


def sync(conn, api=None):
    """Lit les nouveaux virements reçus et règle les factures. Renvoie un petit compte rendu."""
    s = db.get_settings(conn)
    if api is None and not configured(s):
        return {"skipped": "Qonto non configuré"}
    api = api or Api(s["qonto_login"], s["qonto_secret_key"])
    acc = api.main_account()
    since = s.get("qonto_since") or (date.today() - timedelta(days=90)).isoformat()
    report = {"read": 0, "paid": [], "check": 0}
    touched = set()
    for tx in api.credits(acc["id"], since + "T00:00:00Z"):
        if conn.execute("SELECT 1 FROM bank_transactions WHERE id=?", (tx["id"],)).fetchone():
            continue
        report["read"] += 1
        pairs, reason = match(conn, tx)
        done, status, sugg = [], "a_verifier", None
        if pairs:
            done = apply(conn, tx, pairs)
            status = "rapprochee"
            report["paid"] += done
            touched.update(d["id"] for d in done)
        elif already_paid(conn, tx):
            done, status, reason = already_paid(conn, tx), "rapprochee", "déjà réglée"
        else:
            sugg = suggestion(conn, tx)
            report["check"] += 1
        conn.execute(
            "INSERT INTO bank_transactions(id, settled_at, amount, label, reference, counterparty, status, reason, "
            "matched, suggested_doc_id, qonto_ref) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (tx["id"], (tx.get("settled_at") or "")[:19], float(tx["amount"]), tx.get("label"), tx.get("reference"),
             ((tx.get("income") or {}).get("counterparty_account_number")), status, reason,
             json.dumps(done) if done else None, sugg, tx.get("transaction_id")))
        if reason == "déjà réglée":
            done = []
    db.set_settings({"qonto_last_sync": datetime.now().strftime("%d/%m/%Y à %H:%M"), "qonto_error": ""}, conn)
    if report["paid"]:
        db.log(conn, "info", "Qonto : " + ", ".join(f"facture {d['number']} réglée ({d['amount']:.2f} €)"
                                                    for d in report["paid"]))
    report["touched"] = sorted(touched)
    return report


def confirm(conn, tx_id, doc_ids):
    """Rapprochement manuel : le virement règle les factures choisies (dans l'ordre, jusqu'au montant reçu)."""
    t = conn.execute("SELECT * FROM bank_transactions WHERE id=?", (tx_id,)).fetchone()
    if not t or t["status"] == "rapprochee":
        raise logic.BusinessError("Virement introuvable ou déjà rapproché.")
    left = money(Decimal(str(t["amount"])))
    pairs = []
    for did in doc_ids:
        inv = conn.execute("SELECT * FROM documents WHERE id=? AND kind='facture'", (did,)).fetchone()
        if not inv or left <= 0:
            continue
        rest = money(inv["total_ttc"]) - logic.credited_amount(conn, did) - logic.paid_amount(conn, did)
        amt = min(rest, left)
        if amt > 0:
            pairs.append(({"id": did, "number": inv["number"]}, amt))
            left -= amt
    if not pairs:
        raise logic.BusinessError("Aucune facture à régler avec ce virement.")
    tx = {"settled_at": t["settled_at"], "reference": t["reference"], "label": t["label"],
          "transaction_id": t["qonto_ref"]}
    done = apply(conn, tx, pairs)
    conn.execute("UPDATE bank_transactions SET status='rapprochee', reason='manuel', matched=? WHERE id=?",
                 (json.dumps(done), tx_id))
    return done
