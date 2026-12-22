"""Detection ML de doublons flous de factures (Entity Resolution / RandomForest).

Position dans le pipeline : entre l'extraction structuree et la base SQLite
(ainsi que sur demande depuis les factures enregistrees).

Objectif : detecter les doublons exacts ET les doublons bruites par l'OCR
(fautes 0/O, 1/I, troncatures FR/AR, ICE absent, leger ecart de date/montant)
qui echappent aux regles SQL exactes et fausseraient les totaux du RAG hybride.
"""

from __future__ import annotations

import json
import math
import random
import re
import threading
import uuid
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from difflib import SequenceMatcher
from pathlib import Path
from typing import Any

import joblib
import numpy as np
from sklearn.ensemble import RandomForestClassifier
from sklearn.linear_model import LogisticRegression
from sklearn.metrics import (
    accuracy_score,
    confusion_matrix,
    f1_score,
    precision_score,
    recall_score,
    roc_auc_score,
)
from sklearn.model_selection import GroupKFold, StratifiedKFold, cross_val_predict
from sklearn.pipeline import make_pipeline
from sklearn.preprocessing import StandardScaler

import stockage

ROOT = Path(__file__).resolve().parent.parent
CHEMIN_MODELE_DEFAUT = ROOT / "data" / "modele_doublons_rf.joblib"
CHEMIN_META_DEFAUT = ROOT / "data" / "modele_doublons_meta.json"

SEUIL_DEFAUT = 0.50

NOMS_FEATURES: tuple[str, ...] = (
    "sim_numero",
    "sim_fournisseur",
    "sim_client",
    "match_ice",
    "prox_date",
    "prox_montant_ttc",
    "prox_montant_ht",
    "match_devise",
    "sim_lignes",
    "prox_nb_lignes",
)

LIBELLES_FEATURES: dict[str, str] = {
    "sim_numero": "Similarité numéro de document",
    "sim_fournisseur": "Similarité fournisseur (FR/AR)",
    "sim_client": "Similarité client (FR/AR)",
    "match_ice": "Correspondance ICE fournisseur",
    "prox_date": "Proximité de date",
    "prox_montant_ttc": "Proximité montant TTC",
    "prox_montant_ht": "Proximité montant HT",
    "match_devise": "Correspondance devise",
    "sim_lignes": "Recouvrement des articles",
    "prox_nb_lignes": "Proximité nombre de lignes",
}

_MODELE_LOCK = threading.Lock()
_MODELE_CACHE: dict[str, Any] = {"chemin": None, "mtime": None, "bundle": None}

_OCR_CONFUSIONS = str.maketrans(
    {
        "o": "0",
        "q": "0",
        "i": "1",
        "l": "1",
        "s": "5",
        "b": "8",
        "z": "2",
    }
)

_FORMES_JURIDIQUES = {
    "sarl",
    "sas",
    "sa",
    "snc",
    "eurl",
    "ste",
    "societe",
    "entreprise",
    "etablissement",
    "ets",
    "company",
    "co",
    "ltd",
    "شركه",
    "مؤسسه",
}


def _norm_texte(texte: Any) -> str:
    if texte is None:
        return ""
    return stockage.normaliser_texte_recherche(str(texte))


def _norm_numero(texte: Any) -> str:
    brut = _norm_texte(texte)
    compact = re.sub(r"[^a-z0-9\u0600-\u06ff]+", "", brut)
    return compact


def _norm_numero_ocr(texte: Any) -> str:
    return _norm_numero(texte).translate(_OCR_CONFUSIONS)


def _similarite_chaine(a: str, b: str) -> float:
    if not a or not b:
        return 0.0
    if a == b:
        return 1.0
    return float(SequenceMatcher(None, a, b).ratio())


def _similarite_numero(num_a: Any, num_b: Any) -> float:
    na, nb = _norm_numero(num_a), _norm_numero(num_b)
    if not na or not nb:
        return 0.0
    if na == nb:
        return 1.0
    s_exact = _similarite_chaine(na, nb)
    s_ocr = _similarite_chaine(_norm_numero_ocr(num_a), _norm_numero_ocr(num_b))
    # Legerement amorti si seule la version OCR-confondue correspond exactement.
    return round(max(s_exact, 0.96 * s_ocr), 4)


def _tokens_significatifs(texte: str) -> set[str]:
    mots = re.findall(r"[^\W_]+", _norm_texte(texte), flags=re.UNICODE)
    filtres = {m for m in mots if len(m) >= 2 and m not in _FORMES_JURIDIQUES}
    return filtres or set(mots)


def _similarite_nom_bilingue(nom_a: Any, nom_b: Any) -> float:
    """Compare deux raisons sociales FR, AR ou bilingues (ex. 'A / ب' vs 'A')."""
    na, nb = _norm_texte(nom_a), _norm_texte(nom_b)
    if not na or not nb:
        return 0.0
    if na == nb:
        return 1.0
    segs_a = [s.strip() for s in re.split(r"[/|–—-]+", na) if len(s.strip()) >= 2] or [
        na
    ]
    segs_b = [s.strip() for s in re.split(r"[/|–—-]+", nb) if len(s.strip()) >= 2] or [
        nb
    ]
    meilleur = _similarite_chaine(na, nb)
    for sa in segs_a:
        for sb in segs_b:
            meilleur = max(meilleur, _similarite_chaine(sa, sb))
    toks_a, toks_b = _tokens_significatifs(na), _tokens_significatifs(nb)
    jaccard = len(toks_a & toks_b) / max(len(toks_a | toks_b), 1)
    return round(max(meilleur, 0.55 * meilleur + 0.45 * jaccard), 4)


def _match_ice(ice_a: Any, ice_b: Any) -> float:
    ca = re.sub(r"\D+", "", str(ice_a or ""))
    cb = re.sub(r"\D+", "", str(ice_b or ""))
    if not ca or not cb:
        return 0.5
    if ca == cb:
        return 1.0
    if len(ca) == len(cb) and len(ca) >= 10:
        diffs = sum(1 for x, y in zip(ca, cb) if x != y)
        if diffs == 1:
            return 0.85
        if diffs == 2:
            return 0.65
    return 0.0


def _parse_date(val: Any) -> date | None:
    if not val:
        return None
    s = str(val).strip()[:10]
    try:
        return date.fromisoformat(s)
    except ValueError:
        return None


def _prox_date(date_a: Any, date_b: Any) -> float:
    da, db = _parse_date(date_a), _parse_date(date_b)
    if da is None or db is None:
        return 0.5
    jours = abs((da - db).days)
    return round(float(math.exp(-jours / 7.0)), 4)


def _parse_decimal(val: Any) -> Decimal | None:
    if val is None or isinstance(val, bool):
        return None
    s = str(val).strip().replace(" ", "").replace(",", ".")
    if not s:
        return None
    try:
        d = Decimal(s)
        return d if d.is_finite() else None
    except (InvalidOperation, ValueError):
        return None


def _prox_montant(val_a: Any, val_b: Any) -> float:
    da, db = _parse_decimal(val_a), _parse_decimal(val_b)
    if da is None or db is None:
        return 0.5
    ecart = abs(da - db)
    if ecart <= Decimal("0.02"):
        return 1.0
    denom = max(abs(da), abs(db), Decimal("1"))
    ratio = float(ecart / denom)
    return round(1.0 / (1.0 + 12.0 * ratio), 4)


def _match_devise(dev_a: Any, dev_b: Any) -> float:
    ca = str(dev_a or "").strip().upper()
    cb = str(dev_b or "").strip().upper()
    aliases = {"DH": "MAD", "DHS": "MAD", "درهم": "MAD", "€": "EUR", "ريال": "SAR"}
    ca = aliases.get(ca, ca)
    cb = aliases.get(cb, cb)
    if not ca or not cb:
        return 0.5
    return 1.0 if ca == cb else 0.0


def _tokens_lignes(facture: dict) -> tuple[set[str], int]:
    lignes = facture.get("lignes") or []
    if not isinstance(lignes, list):
        return set(), 0
    mots: set[str] = set()
    for lig in lignes:
        if isinstance(lig, dict) and lig.get("designation"):
            mots.update(_tokens_significatifs(str(lig["designation"])))
    return mots, len(lignes)


def extraire_features_paire(facture_a: dict, facture_b: dict) -> dict[str, float]:
    """Extrait les 10 variables tabulaires de similarite dans [0, 1] pour une paire."""
    date_a = facture_a.get("date_facture") or facture_a.get("date")
    date_b = facture_b.get("date_facture") or facture_b.get("date")

    ttc_a = facture_a.get("total_ttc")
    if ttc_a is None:
        ttc_a = facture_a.get("total_document")
    ttc_b = facture_b.get("total_ttc")
    if ttc_b is None:
        ttc_b = facture_b.get("total_document")

    toks_a, n_a = _tokens_lignes(facture_a)
    toks_b, n_b = _tokens_lignes(facture_b)
    if toks_a and toks_b:
        sim_lignes = round(len(toks_a & toks_b) / max(len(toks_a | toks_b), 1), 4)
    else:
        sim_lignes = 0.5
    if n_a > 0 and n_b > 0:
        prox_nb_lignes = round(1.0 - abs(n_a - n_b) / max(n_a, n_b, 1), 4)
    else:
        prox_nb_lignes = 0.5

    return {
        "sim_numero": _similarite_numero(
            facture_a.get("numero_document"), facture_b.get("numero_document")
        ),
        "sim_fournisseur": _similarite_nom_bilingue(
            facture_a.get("fournisseur"), facture_b.get("fournisseur")
        ),
        "sim_client": _similarite_nom_bilingue(
            facture_a.get("client"), facture_b.get("client")
        ),
        "match_ice": _match_ice(
            facture_a.get("ice_fournisseur"), facture_b.get("ice_fournisseur")
        ),
        "prox_date": _prox_date(date_a, date_b),
        "prox_montant_ttc": _prox_montant(ttc_a, ttc_b),
        "prox_montant_ht": _prox_montant(
            facture_a.get("total_ht"), facture_b.get("total_ht")
        ),
        "match_devise": _match_devise(facture_a.get("devise"), facture_b.get("devise")),
        "sim_lignes": sim_lignes,
        "prox_nb_lignes": prox_nb_lignes,
    }


def _vecteur(features: dict[str, float]) -> list[float]:
    return [float(features[k]) for k in NOMS_FEATURES]


def _regle_sql_exacte_paire(facture_a: dict, facture_b: dict) -> int:
    """Baseline deterministe : correspondance stricte numero + fournisseur + TTC."""
    na = (facture_a.get("numero_document") or "").strip().lower()
    nb = (facture_b.get("numero_document") or "").strip().lower()
    fa = (facture_a.get("fournisseur") or "").strip().lower()
    fb = (facture_b.get("fournisseur") or "").strip().lower()
    ta = _parse_decimal(
        facture_a.get("total_ttc")
        if facture_a.get("total_ttc") is not None
        else facture_a.get("total_document")
    )
    tb = _parse_decimal(
        facture_b.get("total_ttc")
        if facture_b.get("total_ttc") is not None
        else facture_b.get("total_document")
    )
    return int(
        bool(
            na
            and nb
            and na == nb
            and fa
            and fb
            and fa == fb
            and ta is not None
            and tb is not None
            and ta == tb
        )
    )


# Factures marocaines representatives FR/AR/bilingues pour le bootstrap reproductible
# (complete automatiquement par les vraies factures SQLite lorsqu'elles existent).
_FACTURES_BOOTSTRAP: list[dict[str, Any]] = [
    {
        "numero_document": "FA-2025-00104",
        "fournisseur": "ATLAS Bureautique SARL",
        "client": "Cabinet Bennani",
        "ice_fournisseur": "001523489000012",
        "date_facture": "2025-01-12",
        "devise": "MAD",
        "total_ht": "4500.00",
        "total_ttc": "5400.00",
        "lignes": [
            {"designation": "Ramettes papier A4 80g"},
            {"designation": "Cartouches toner HP LaserJet"},
        ],
    },
    {
        "numero_document": "FA-2025-00189",
        "fournisseur": "ATLAS Bureautique SARL",
        "client": "Cabinet Bennani",
        "ice_fournisseur": "001523489000012",
        "date_facture": "2025-02-14",
        "devise": "MAD",
        "total_ht": "2100.00",
        "total_ttc": "2520.00",
        "lignes": [
            {"designation": "Ramettes papier A4 80g"},
            {"designation": "Classeurs archives"},
        ],
    },
    {
        "numero_document": "FA-2025-00215",
        "fournisseur": "ATLAS Bureautique SARL",
        "client": "Cabinet Bennani",
        "ice_fournisseur": "001523489000012",
        "date_facture": "2025-03-12",
        "devise": "MAD",
        "total_ht": "4500.00",
        "total_ttc": "5400.00",
        "lignes": [
            {"designation": "Ramettes papier A4 80g"},
            {"designation": "Cartouches toner HP LaserJet"},
        ],
    },
    {
        "numero_document": "INV-2025-0088",
        "fournisseur": "MAROC CLOUD SERVICES SA",
        "client": "Societe Al Amal",
        "ice_fournisseur": "002411900000045",
        "date_facture": "2025-04-01",
        "devise": "MAD",
        "total_ht": "12000.00",
        "total_ttc": "14400.00",
        "lignes": [
            {"designation": "Hebergement serveur dedie"},
            {"designation": "Sauvegarde chiffree mensuelle"},
        ],
    },
    {
        "numero_document": "INV-2025-0132",
        "fournisseur": "MAROC CLOUD SERVICES SA",
        "client": "Societe Al Amal",
        "ice_fournisseur": "002411900000045",
        "date_facture": "2025-05-01",
        "devise": "MAD",
        "total_ht": "12000.00",
        "total_ttc": "14400.00",
        "lignes": [
            {"designation": "Hebergement serveur dedie"},
            {"designation": "Sauvegarde chiffree mensuelle"},
        ],
    },
    {
        "numero_document": "FAC-2025-0412",
        "fournisseur": "شركة النور للتجهيزات المكتبية",
        "client": "مكتب الهندسة الحديث",
        "ice_fournisseur": "001987654000078",
        "date_facture": "2025-06-18",
        "devise": "MAD",
        "total_ht": "8300.00",
        "total_ttc": "9960.00",
        "lignes": [
            {"designation": "مكتب خشبي للمدير"},
            {"designation": "كرسي مكتب مريح"},
        ],
    },
    {
        "numero_document": "FAC-2025-0499",
        "fournisseur": "شركة النور للتجهيزات المكتبية",
        "client": "مكتب الهندسة الحديث",
        "ice_fournisseur": "001987654000078",
        "date_facture": "2025-07-22",
        "devise": "MAD",
        "total_ht": "3200.00",
        "total_ttc": "3840.00",
        "lignes": [{"designation": "خزانة ملفات معدنية"}],
    },
    {
        "numero_document": "DEV-2025-0042",
        "fournisseur": "ALUMINIUM CASA PRO / ألمنيوم الدار البيضاء",
        "client": "Residence Les Palmiers",
        "ice_fournisseur": "003112233000091",
        "date_facture": "2025-05-10",
        "devise": "MAD",
        "total_ht": "24500.00",
        "total_ttc": "29400.00",
        "lignes": [
            {"designation": "Fenetre coulissante double vitrage"},
            {"designation": "Porte aluminium vitree"},
            {"designation": "Pose et etancheite"},
        ],
    },
    {
        "numero_document": "DEV-2025-0065",
        "fournisseur": "ALUMINIUM CASA PRO / ألمنيوم الدار البيضاء",
        "client": "Hotel Ocean Rabat",
        "ice_fournisseur": "003112233000091",
        "date_facture": "2025-06-15",
        "devise": "MAD",
        "total_ht": "41200.00",
        "total_ttc": "49440.00",
        "lignes": [
            {"designation": "Baie vitree facade principale"},
            {"designation": "Garde-corps verre trempe"},
        ],
    },
    {
        "numero_document": "F-2025-0901",
        "fournisseur": "TRANS LOGISTIQUE MAGHREB",
        "client": "Coopérative Souss",
        "ice_fournisseur": "002778899000033",
        "date_facture": "2025-08-05",
        "devise": "MAD",
        "total_ht": "6800.00",
        "total_ttc": "7752.00",
        "lignes": [
            {"designation": "Transport frigorifique Agadir Casablanca"},
            {"designation": "Manutention palettes"},
        ],
    },
    {
        "numero_document": "F-2025-0945",
        "fournisseur": "TRANS LOGISTIQUE MAGHREB",
        "client": "Coopérative Souss",
        "ice_fournisseur": "002778899000033",
        "date_facture": "2025-08-19",
        "devise": "MAD",
        "total_ht": "6800.00",
        "total_ttc": "7752.00",
        "lignes": [{"designation": "Transport frigorifique Agadir Tanger"}],
    },
    {
        "numero_document": "EU-2025-1102",
        "fournisseur": "EUROTECH SYSTEMS SAS",
        "client": "Industrie Tanger Med",
        "ice_fournisseur": None,
        "date_facture": "2025-09-03",
        "devise": "EUR",
        "total_ht": "1850.00",
        "total_ttc": "2220.00",
        "lignes": [
            {"designation": "Capteur pression industriel 4-20mA"},
            {"designation": "Cable blinde 50m"},
        ],
    },
    {
        "numero_document": "EU-2025-1188",
        "fournisseur": "EUROTECH SYSTEMS SAS",
        "client": "Industrie Tanger Med",
        "ice_fournisseur": None,
        "date_facture": "2025-10-08",
        "devise": "EUR",
        "total_ht": "920.00",
        "total_ttc": "1104.00",
        "lignes": [{"designation": "Automate programmable compact"}],
    },
    {
        "numero_document": "SA-2025-3301",
        "fournisseur": "مؤسسة الخليج للتقنية",
        "client": "شركة الأفق الرقمي",
        "ice_fournisseur": None,
        "date_facture": "2025-10-14",
        "devise": "SAR",
        "total_ht": "5500.00",
        "total_ttc": "6325.00",
        "lignes": [
            {"designation": "رخصة برنامج محاسبة سنوية"},
            {"designation": "تدريب ودعم فني"},
        ],
    },
    {
        "numero_document": "DEMO-2025-00072",
        "fournisseur": "SAFA Fournitures SARL / صفاء للتوريدات",
        "client": "Groupe Horizon",
        "ice_fournisseur": "001654321000024",
        "date_facture": "2025-11-04",
        "devise": "MAD",
        "total_ht": "1580.50",
        "total_ttc": "1896.60",
        "lignes": [
            {"designation": "Fournitures scolaires et bureau"},
            {"designation": "Enveloppes kraft A4"},
        ],
    },
    {
        "numero_document": "DEMO-2026-00035",
        "fournisseur": "BTP MAROC CONSTRUCTION",
        "client": "Commune Urbaine Fes",
        "ice_fournisseur": "001223344000056",
        "date_facture": "2026-01-20",
        "devise": "MAD",
        "total_ht": "98400.00",
        "total_ttc": "118080.00",
        "lignes": [
            {"designation": "Beton arme B25"},
            {"designation": "Acier haute adherence HA12"},
            {"designation": "Coffrage metallique"},
        ],
    },
]


def _perturber_chaine_ocr(texte: str, rng: random.Random) -> str:
    """Simule une erreur OCR realiste (0/O, 1/I, caractere manquant ou espace)."""
    if not texte or len(texte) < 3:
        return texte
    subs = {
        "0": "O",
        "O": "0",
        "1": "I",
        "I": "1",
        "5": "S",
        "S": "5",
        "8": "B",
        "e": "c",
        "é": "e",
        "ة": "ه",
        "أ": "ا",
        "إ": "ا",
    }
    mode = rng.choice(("conf", "drop", "case", "space"))
    if mode == "conf":
        indices = [i for i, ch in enumerate(texte) if ch in subs]
        if indices:
            i = rng.choice(indices)
            return texte[:i] + subs[texte[i]] + texte[i + 1 :]
    if mode == "drop" and len(texte) > 5:
        i = rng.randrange(1, len(texte) - 1)
        return texte[:i] + texte[i + 1 :]
    if mode == "case":
        return texte.upper() if rng.random() < 0.5 else texte.lower()
    if mode == "space":
        return texte.replace("-", " ") if "-" in texte else texte + " "
    return texte


def _variante_doublon_ocr(facture: dict, rng: random.Random, profil: int) -> dict:
    """Cree une copie realiste d'une facture simulant un second scan/extraction OCR."""
    copie = {
        "numero_document": facture.get("numero_document"),
        "fournisseur": facture.get("fournisseur"),
        "client": facture.get("client"),
        "ice_fournisseur": facture.get("ice_fournisseur"),
        "date_facture": facture.get("date_facture") or facture.get("date"),
        "devise": facture.get("devise"),
        "total_ht": facture.get("total_ht"),
        "total_ttc": facture.get("total_ttc"),
        "total_document": facture.get("total_document"),
        "lignes": [
            dict(lig) for lig in (facture.get("lignes") or []) if isinstance(lig, dict)
        ],
    }

    if profil == 0:
        # Doublon quasi-identique (re-upload du meme document)
        if copie["fournisseur"] and rng.random() < 0.5:
            copie["fournisseur"] = str(copie["fournisseur"]).strip().upper()
    elif profil == 1:
        # Bruit OCR sur numero de document + nom fournisseur
        if copie["numero_document"]:
            copie["numero_document"] = _perturber_chaine_ocr(
                str(copie["numero_document"]), rng
            )
        if copie["fournisseur"]:
            copie["fournisseur"] = _perturber_chaine_ocr(str(copie["fournisseur"]), rng)
    elif profil == 2:
        # Extraction partielle sur scan degrade (ICE ou HT ou client manquant)
        if rng.random() < 0.65:
            copie["ice_fournisseur"] = None
        if rng.random() < 0.50:
            copie["total_ht"] = None
        if copie["fournisseur"] and "/" in str(copie["fournisseur"]):
            # Troncature d'une des deux langues sur facture bilingue
            copie["fournisseur"] = rng.choice(
                str(copie["fournisseur"]).split("/")
            ).strip()
        elif copie["client"] and rng.random() < 0.5:
            copie["client"] = _perturber_chaine_ocr(str(copie["client"]), rng)
    elif profil == 3:
        # Leger ecart OCR sur date (±1-2 j) ou montant (±0.02 a 0.4%) + 1 ligne manquee
        d = _parse_date(copie["date_facture"])
        if d is not None:
            copie["date_facture"] = (
                d + timedelta(days=rng.choice((-2, -1, 1, 2)))
            ).isoformat()
        ttc = _parse_decimal(copie["total_ttc"])
        if ttc is not None and rng.random() < 0.6:
            delta = (ttc * Decimal(str(rng.choice((-0.002, 0.002, 0.005))))).quantize(
                Decimal("0.01")
            )
            copie["total_ttc"] = format(ttc + delta, "f")
        if len(copie["lignes"]) > 1:
            copie["lignes"] = copie["lignes"][:-1]
        elif rng.random() < 0.45:
            # Scan ou extraction partielle : lignes non extraites
            copie["lignes"] = []
    else:
        # Scan degrade : numero absent/abime, parfois sans lignes, meme fournisseur/TTC
        if copie["numero_document"] and rng.random() < 0.55:
            copie["numero_document"] = None
        elif copie["numero_document"]:
            copie["numero_document"] = _perturber_chaine_ocr(
                _perturber_chaine_ocr(str(copie["numero_document"]), rng), rng
            )
        if copie["fournisseur"]:
            copie["fournisseur"] = _perturber_chaine_ocr(str(copie["fournisseur"]), rng)
        d = _parse_date(copie["date_facture"])
        if d is not None and rng.random() < 0.45:
            copie["date_facture"] = (
                d + timedelta(days=rng.choice((-4, -3, 3, 4)))
            ).isoformat()
        if rng.random() < 0.50:
            copie["lignes"] = []
        if copie["ice_fournisseur"] and len(str(copie["ice_fournisseur"])) == 15:
            s = list(str(copie["ice_fournisseur"]))
            i = rng.randrange(len(s))
            s[i] = str((int(s[i]) + 1) % 10)
            copie["ice_fournisseur"] = "".join(s)

    return copie


def _faux_ami_negatif(facture: dict, rng: random.Random, mode: int) -> dict:
    """Genere un 'hard negative' comptable realiste (non lineaire)."""
    copie = {
        "numero_document": facture.get("numero_document"),
        "fournisseur": facture.get("fournisseur"),
        "client": facture.get("client"),
        "ice_fournisseur": facture.get("ice_fournisseur"),
        "date_facture": facture.get("date_facture") or facture.get("date"),
        "devise": facture.get("devise"),
        "total_ht": facture.get("total_ht"),
        "total_ttc": facture.get("total_ttc"),
        "total_document": facture.get("total_document"),
        "lignes": [
            dict(lig) for lig in (facture.get("lignes") or []) if isinstance(lig, dict)
        ],
    }
    num = str(copie["numero_document"] or "FAC-2025-100")
    d = _parse_date(copie["date_facture"]) or date(2025, 6, 1)

    if mode == 0:
        # Deux factures consecutives du meme fournisseur le meme jour (+1j), montant !=
        m = re.search(r"(\d+)$", num)
        if m:
            inc = int(m.group(1)) + rng.choice((1, 2, 3))
            copie["numero_document"] = num[: m.start(1)] + str(inc).zfill(
                len(m.group(1))
            )
        else:
            copie["numero_document"] = num + "-B"
        copie["date_facture"] = (d + timedelta(days=rng.choice((0, 0, 1)))).isoformat()
        facteur = Decimal(str(rng.choice((0.35, 0.58, 1.45, 2.15))))
        for k in ("total_ht", "total_ttc", "total_document"):
            v = _parse_decimal(copie.get(k))
            if v is not None:
                copie[k] = format((v * facteur).quantize(Decimal("0.01")), "f")
        copie["lignes"] = [
            {
                "designation": rng.choice(
                    (
                        "Livraison complementaire urgente",
                        "Maintenance materiel annexe",
                        "تجهيزات اضافية للمكتب",
                    )
                )
            }
        ]
    elif mode == 1:
        # Abonnement mensuel : meme fournisseur/montant/lignes, autre numero (+30..60j)
        nouveau_suffixe = str(rng.randint(5000, 9999))
        copie["numero_document"] = (
            re.sub(r"\d+$", nouveau_suffixe, num)
            if re.search(r"\d+$", num)
            else f"{num}-{nouveau_suffixe}"
        )
        copie["date_facture"] = (
            d + timedelta(days=rng.choice((28, 30, 31, 60)))
        ).isoformat()
    elif mode == 2:
        # Meme fournisseur, numero/date proches (+1..+2, +2..+5j), montant != (+15-35%)
        m = re.search(r"(\d+)$", num)
        if m:
            inc = int(m.group(1)) + rng.choice((1, 2))
            copie["numero_document"] = num[: m.start(1)] + str(inc).zfill(
                len(m.group(1))
            )
        copie["date_facture"] = (d + timedelta(days=rng.choice((2, 3, 5)))).isoformat()
        facteur = Decimal(str(rng.choice((0.75, 0.82, 1.18, 1.32))))
        for k in ("total_ht", "total_ttc", "total_document"):
            v = _parse_decimal(copie.get(k))
            if v is not None:
                copie[k] = format((v * facteur).quantize(Decimal("0.01")), "f")
        # Garde parfois une ligne commune pour tester la non-linearite
        if copie["lignes"] and rng.random() < 0.60:
            copie["lignes"] = [
                copie["lignes"][0],
                {"designation": "Commande secondaire distincte"},
            ]
        else:
            copie["lignes"] = [{"designation": "Commande secondaire distincte"}]
    else:
        # Autre fournisseur, meme date et meme montant TTC (coincidence comptable)
        copie["numero_document"] = f"EXT-2025-{rng.randint(1000, 9999)}"
        copie["fournisseur"] = rng.choice(
            ("OMEGA DISTRIBUTION SARL", "شركة المستقبل للخدمات", "DIGITAL MAROC PRO")
        )
        copie["ice_fournisseur"] = "0098765430000" + str(rng.randint(10, 99))
        copie["lignes"] = [{"designation": "Prestation diverse hors contrat"}]

    return copie


def _dedoublonner_base_sources(factures: list[dict]) -> list[dict]:
    """Evite d'injecter deux copies d'une meme facture reelle comme paire negative."""
    vus: set[tuple[str, str, str]] = set()
    uniques: list[dict] = []
    for f in factures:
        cle = (
            _norm_numero(f.get("numero_document")),
            _norm_texte(f.get("fournisseur")),
            str(_parse_decimal(f.get("total_ttc")) or ""),
        )
        if cle != ("", "", "") and cle in vus:
            continue
        vus.add(cle)
        uniques.append(f)
    return uniques


def construire_dataset_paires(
    chemin_base: Path | None = None, *, seed: int = 42
) -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray, dict]:
    """Construit le jeu d'entrainement/evaluation (X, y, y_exact, groups, stats)."""
    rng = random.Random(seed)
    reelles: list[dict] = []
    if chemin_base is not None and Path(chemin_base).is_file():
        try:
            reelles = stockage.lister_factures_avec_lignes(
                chemin_base, lecture_seule=True, inclure_pages=False
            )
        except Exception:
            reelles = []

    sources = _dedoublonner_base_sources(list(reelles) + list(_FACTURES_BOOTSTRAP))

    X_rows: list[list[float]] = []
    y_rows: list[int] = []
    y_exact: list[int] = []
    groups: list[int] = []

    # 1. Paires positives : perturbations OCR realistes (5 profils par facture)
    for idx, f in enumerate(sources):
        for profil in range(5):
            variante = _variante_doublon_ocr(f, rng, profil)
            feats = extraire_features_paire(f, variante)
            X_rows.append(_vecteur(feats))
            y_rows.append(1)
            y_exact.append(_regle_sql_exacte_paire(f, variante))
            groups.append(idx)

    # 2. Paires negatives reelles (paires distinctes entre factures sources)
    paires_distinctes = [
        (i, sources[i], sources[j])
        for i in range(len(sources))
        for j in range(i + 1, len(sources))
    ]
    rng.shuffle(paires_distinctes)
    for idx_i, fa, fb in paires_distinctes[: len(sources) * 3]:
        feats = extraire_features_paire(fa, fb)
        X_rows.append(_vecteur(feats))
        y_rows.append(0)
        y_exact.append(_regle_sql_exacte_paire(fa, fb))
        groups.append(idx_i)

    # 3. Hard negatives non lineaires (factures consecutives, abonnement mensuel...)
    for idx, f in enumerate(sources):
        for mode in range(4):
            neg = _faux_ami_negatif(f, rng, mode)
            feats = extraire_features_paire(f, neg)
            X_rows.append(_vecteur(feats))
            y_rows.append(0)
            y_exact.append(_regle_sql_exacte_paire(f, neg))
            groups.append(idx)

    X = np.asarray(X_rows, dtype=np.float64)
    y = np.asarray(y_rows, dtype=np.int64)
    y_regle = np.asarray(y_exact, dtype=np.int64)
    g_arr = np.asarray(groups, dtype=np.int64)

    stats = {
        "nb_factures_sources": len(sources),
        "nb_factures_reelles_incluses": len(_dedoublonner_base_sources(reelles)),
        "nb_paires_total": int(len(y)),
        "nb_positifs_doublons": int(y.sum()),
        "nb_negatifs_distincts": int((y == 0).sum()),
        "seed": seed,
        "protocole": (
            "Validation croisee GroupKFold (5 folds, sans fuite de facture source "
            "entre train et test) sur paires FR/AR/bilingues : doublons bruites OCR "
            "vs paires distinctes et hard negatives comptables."
        ),
    }
    return X, y, y_regle, g_arr, stats


def _calculer_metriques(
    y_true: np.ndarray, y_pred: np.ndarray, y_proba: np.ndarray | None = None
) -> dict[str, Any]:
    tn, fp, fn, tp = confusion_matrix(y_true, y_pred, labels=[0, 1]).ravel()
    res: dict[str, Any] = {
        "accuracy": round(float(accuracy_score(y_true, y_pred)), 4),
        "precision": round(float(precision_score(y_true, y_pred, zero_division=0)), 4),
        "recall": round(float(recall_score(y_true, y_pred, zero_division=0)), 4),
        "f1": round(float(f1_score(y_true, y_pred, zero_division=0)), 4),
        "roc_auc": (
            round(float(roc_auc_score(y_true, y_proba)), 4)
            if y_proba is not None
            else None
        ),
        "matrice_confusion": {
            "tn": int(tn),
            "fp": int(fp),
            "fn": int(fn),
            "tp": int(tp),
        },
    }
    return res


def entrainer_modele(
    chemin_base: Path | None = None, *, seed: int = 42
) -> dict[str, Any]:
    """Entraine le RandomForest et evalue la comparaison GroupKFold 5-fold CV."""
    X, y, y_regle, groups, stats = construire_dataset_paires(chemin_base, seed=seed)
    n_groups = len(set(groups.tolist()))
    if n_groups >= 5:
        cv = GroupKFold(n_splits=5)
        cv_kwargs: dict[str, Any] = {"groups": groups}
    else:
        cv = StratifiedKFold(n_splits=5, shuffle=True, random_state=seed)
        cv_kwargs = {}

    rf = RandomForestClassifier(
        n_estimators=200,
        max_depth=10,
        min_samples_leaf=2,
        class_weight="balanced",
        random_state=seed,
        n_jobs=1,
    )
    lr = make_pipeline(
        StandardScaler(),
        LogisticRegression(max_iter=500, class_weight="balanced", random_state=seed),
    )

    rf_proba_cv = cross_val_predict(
        rf, X, y, cv=cv, method="predict_proba", **cv_kwargs
    )[:, 1]
    rf_pred_cv = (rf_proba_cv >= SEUIL_DEFAUT).astype(np.int64)

    lr_proba_cv = cross_val_predict(
        lr, X, y, cv=cv, method="predict_proba", **cv_kwargs
    )[:, 1]
    lr_pred_cv = (lr_proba_cv >= SEUIL_DEFAUT).astype(np.int64)

    # Entrainement final sur tout le jeu pour la production
    rf.fit(X, y)

    importances = {
        nom: round(float(val), 4)
        for nom, val in sorted(
            zip(NOMS_FEATURES, rf.feature_importances_),
            key=lambda kv: kv[1],
            reverse=True,
        )
    }

    metriques = {
        "modele": "RandomForestClassifier (scikit-learn)",
        "hyperparametres": {
            "n_estimators": 200,
            "max_depth": 10,
            "min_samples_leaf": 2,
            "class_weight": "balanced",
            "seuil_decision": SEUIL_DEFAUT,
        },
        "entrainement_le": datetime.now(timezone.utc).isoformat(),
        "features": list(NOMS_FEATURES),
        "dataset": stats,
        "comparaison_modeles": {
            "regle_sql_exacte": _calculer_metriques(y, y_regle, None),
            "logistic_regression": _calculer_metriques(y, lr_pred_cv, lr_proba_cv),
            "random_forest": _calculer_metriques(y, rf_pred_cv, rf_proba_cv),
        },
        "importances_variables": importances,
    }
    return {"modele": rf, "features": list(NOMS_FEATURES), "metriques": metriques}


def _sauvegarder_atomique_json(chemin: Path, obj: dict) -> None:
    chemin.parent.mkdir(parents=True, exist_ok=True)
    tmp = chemin.with_name(chemin.name + "." + uuid.uuid4().hex + ".tmp")
    try:
        tmp.write_text(json.dumps(obj, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(chemin)
    finally:
        tmp.unlink(missing_ok=True)


def entrainer_et_sauvegarder(
    chemin_base: Path | None = None,
    chemin_modele: Path | None = None,
    chemin_meta: Path | None = None,
    *,
    seed: int = 42,
) -> dict[str, Any]:
    """Entraine le RandomForest, sauvegarde .joblib + JSON et rafraichit le cache."""
    cible_modele = (
        Path(chemin_modele) if chemin_modele is not None else CHEMIN_MODELE_DEFAUT
    )
    cible_meta = (
        Path(chemin_meta)
        if chemin_meta is not None
        else cible_modele.with_name("modele_doublons_meta.json")
    )

    bundle = entrainer_modele(chemin_base, seed=seed)

    cible_modele.parent.mkdir(parents=True, exist_ok=True)
    tmp = cible_modele.with_name(cible_modele.name + "." + uuid.uuid4().hex + ".tmp")
    try:
        joblib.dump(bundle, tmp, compress=3)
        tmp.replace(cible_modele)
    finally:
        tmp.unlink(missing_ok=True)

    _sauvegarder_atomique_json(cible_meta, bundle["metriques"])

    with _MODELE_LOCK:
        _MODELE_CACHE["chemin"] = str(cible_modele.resolve())
        _MODELE_CACHE["mtime"] = cible_modele.stat().st_mtime
        _MODELE_CACHE["bundle"] = bundle

    return bundle["metriques"]


def obtenir_bundle(chemin_modele: Path | None = None) -> dict[str, Any]:
    """Charge le modele depuis le disque (sans ecriture) ou en memoire si absent."""
    candidats = []
    if chemin_modele is not None:
        candidats.append(Path(chemin_modele))
    if CHEMIN_MODELE_DEFAUT not in candidats:
        candidats.append(CHEMIN_MODELE_DEFAUT)

    with _MODELE_LOCK:
        for chemin in candidats:
            if chemin.is_file():
                cle = str(chemin.resolve())
                mtime = chemin.stat().st_mtime
                if (
                    _MODELE_CACHE["bundle"] is not None
                    and _MODELE_CACHE["chemin"] == cle
                    and _MODELE_CACHE["mtime"] == mtime
                ):
                    return _MODELE_CACHE["bundle"]
                try:
                    bundle = joblib.load(chemin)
                    if (
                        isinstance(bundle, dict)
                        and "modele" in bundle
                        and "metriques" in bundle
                    ):
                        _MODELE_CACHE["chemin"] = cle
                        _MODELE_CACHE["mtime"] = mtime
                        _MODELE_CACHE["bundle"] = bundle
                        return bundle
                except Exception:
                    continue

        if (
            _MODELE_CACHE["bundle"] is not None
            and _MODELE_CACHE["chemin"] == "__memoire__"
        ):
            return _MODELE_CACHE["bundle"]

        bundle = entrainer_modele(chemin_base=None)
        _MODELE_CACHE["chemin"] = "__memoire__"
        _MODELE_CACHE["mtime"] = None
        _MODELE_CACHE["bundle"] = bundle
        return bundle


def obtenir_metriques(chemin_modele: Path | None = None) -> dict[str, Any]:
    """Retourne les metriques d'evaluation 5-fold CV et l'importance des variables."""
    bundle = obtenir_bundle(chemin_modele=chemin_modele)
    return dict(bundle["metriques"])


def _expliquer_match(
    facture_a: dict, facture_b: dict, features: dict[str, float]
) -> list[str]:
    """Produit des explications lisibles justifiant la suspicion de doublon."""
    raisons: list[str] = []
    if features["sim_numero"] >= 0.99:
        raisons.append(f"Même numéro de document ({facture_b.get('numero_document')})")
    elif features["sim_numero"] >= 0.72:
        pct_num = int(round(features["sim_numero"] * 100))
        raisons.append(f"Numéro très proche ({pct_num} % — bruit OCR probable)")

    if features["sim_fournisseur"] >= 0.98:
        raisons.append("Même fournisseur")
    elif features["sim_fournisseur"] >= 0.70:
        pct_four = int(round(features["sim_fournisseur"] * 100))
        raisons.append(f"Fournisseur très similaire ({pct_four} %)")

    if features["match_ice"] >= 0.99:
        raisons.append("ICE fournisseur identique")
    elif features["match_ice"] >= 0.80:
        raisons.append("ICE fournisseur quasi identique (1 chiffre différent)")

    if features["prox_montant_ttc"] >= 0.99:
        ttc = (
            facture_b.get("total_ttc")
            if facture_b.get("total_ttc") is not None
            else facture_b.get("total_document")
        )
        dev = facture_b.get("devise") or ""
        raisons.append(f"Montant TTC identique ({ttc} {dev})".strip())
    elif features["prox_montant_ttc"] >= 0.85:
        raisons.append("Montant TTC très proche")

    if features["prox_date"] >= 0.99:
        raisons.append(
            f"Même date ({facture_b.get('date_facture') or facture_b.get('date')})"
        )
    elif features["prox_date"] >= 0.75:
        raisons.append("Dates très proches (≤ 2 jours)")

    if features["sim_lignes"] >= 0.70 and (
        facture_a.get("lignes") and facture_b.get("lignes")
    ):
        raisons.append(
            f"Articles similaires ({int(round(features['sim_lignes'] * 100))} %)"
        )

    return raisons or ["Forte convergence globale sur les caractéristiques comptables"]


def _est_meme_facture(
    cible: dict,
    candidate: dict,
    *,
    exclure_id: int | None = None,
    exclure_traitement_id: str | None = None,
) -> bool:
    if exclure_id is not None and candidate.get("id") == exclure_id:
        return True
    if (
        exclure_traitement_id
        and candidate.get("traitement_id") == exclure_traitement_id
    ):
        return True
    if cible.get("id") is not None and candidate.get("id") == cible.get("id"):
        return True
    doc_a = cible.get("document_id")
    doc_b = candidate.get("document_id")
    if doc_a and doc_b and doc_a == doc_b:
        return True
    return False


def detecter_doublons_pour_facture(
    facture_cible: dict,
    candidates: list[dict],
    *,
    exclure_id: int | None = None,
    exclure_traitement_id: str | None = None,
    seuil: float = SEUIL_DEFAUT,
    chemin_modele: Path | None = None,
    limite: int = 5,
) -> list[dict[str, Any]]:
    """Compare une facture cible a une liste de factures existantes via RandomForest."""
    filtrées = [
        c
        for c in candidates
        if isinstance(c, dict)
        and not _est_meme_facture(
            facture_cible,
            c,
            exclure_id=exclure_id,
            exclure_traitement_id=exclure_traitement_id,
        )
    ]
    if not filtrées:
        return []

    bundle = obtenir_bundle(chemin_modele=chemin_modele)
    modele: RandomForestClassifier = bundle["modele"]

    feats_list = [extraire_features_paire(facture_cible, c) for c in filtrées]
    X = np.asarray([_vecteur(f) for f in feats_list], dtype=np.float64)
    probas = modele.predict_proba(X)[:, 1]

    resultats: list[dict[str, Any]] = []
    for cand, feats, proba in zip(filtrées, feats_list, probas):
        p = float(proba)
        if p < seuil:
            continue
        resultats.append(
            {
                "facture_id": cand.get("id"),
                "numero_document": cand.get("numero_document"),
                "fournisseur": cand.get("fournisseur"),
                "client": cand.get("client"),
                "date_facture": cand.get("date_facture") or cand.get("date"),
                "total_ttc": (
                    cand.get("total_ttc")
                    if cand.get("total_ttc") is not None
                    else cand.get("total_document")
                ),
                "devise": cand.get("devise"),
                "statut": cand.get("statut"),
                "probabilite": round(p, 4),
                "pourcentage": int(round(p * 100)),
                "niveau": "eleve" if p >= 0.80 else "modere",
                "regle_exacte": bool(_regle_sql_exacte_paire(facture_cible, cand)),
                "raisons": _expliquer_match(facture_cible, cand, feats),
                "features": feats,
            }
        )

    resultats.sort(key=lambda item: item["probabilite"], reverse=True)
    return resultats[:limite]


def analyser_doublons_base(
    facture_cible: dict,
    chemin_base: Path,
    *,
    exclure_id: int | None = None,
    exclure_traitement_id: str | None = None,
    seuil: float = SEUIL_DEFAUT,
    chemin_modele: Path | None = None,
) -> dict[str, Any]:
    """Lecture seule SQLite + inference RandomForest pour une facture donnee."""
    if not Path(chemin_base).is_file():
        return {
            "doublon_detecte": False,
            "nombre_doublons": 0,
            "modele": "RandomForestClassifier",
            "seuil": seuil,
            "doublons": [],
        }
    toutes = stockage.lister_factures_avec_lignes(
        chemin_base, lecture_seule=True, inclure_pages=False
    )
    doublons = detecter_doublons_pour_facture(
        facture_cible,
        toutes,
        exclure_id=exclure_id,
        exclure_traitement_id=exclure_traitement_id,
        seuil=seuil,
        chemin_modele=chemin_modele,
    )
    return {
        "doublon_detecte": bool(doublons),
        "nombre_doublons": len(doublons),
        "modele": "RandomForestClassifier",
        "seuil": seuil,
        "doublons": doublons,
    }


def main() -> None:
    chemin_base = ROOT / "data" / "document_ai.db"
    metriques = entrainer_et_sauvegarder(chemin_base=chemin_base)
    print("=== Modele RandomForest de detection de doublons entraine ===")
    print(f"Sauvegarde : {CHEMIN_MODELE_DEFAUT}")
    ds = metriques["dataset"]
    print(
        f"Dataset    : {ds['nb_paires_total']} paires "
        f"({ds['nb_positifs_doublons']} doublons / "
        f"{ds['nb_negatifs_distincts']} distincts, "
        f"{ds['nb_factures_reelles_incluses']} factures reelles SQLite incluses)"
    )
    print("\nComparaison 5-fold CV :")
    for nom, m in metriques["comparaison_modeles"].items():
        auc = f"{m['roc_auc']:.4f}" if m["roc_auc"] is not None else "  N/A "
        print(
            f"  - {nom:20s} | Prec={m['precision']:.4f} | "
            f"Recall={m['recall']:.4f} | F1={m['f1']:.4f} | AUC={auc}"
        )
    print("\nTop 5 Feature Importances (RandomForest) :")
    for feat, imp in list(metriques["importances_variables"].items())[:5]:
        print(f"  - {feat:20s} : {imp * 100:5.2f} %")


if __name__ == "__main__":
    main()
