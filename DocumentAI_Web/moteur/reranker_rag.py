"""Re-ranker Learning-to-Rank (RandomForest) pour le RAG hybride FR/AR.

Position dans le pipeline : etape de classement des chunks candidats dans
`rag_hybride.py`, entre la recuperation (FAISS BAAI/bge-m3 + SQLite + lexical)
et la synthese citee par Gemini.

Objectif : remplacer les poids statiques (0.70 * vec + 0.25 * lex + 0.15 * sql)
par un modele RandomForest apprenant les interactions non lineaires entre
l'intention de la question (calcul, article, clause OCR, entite) et le type de
chunk (facture, ligne, page_ocr).
"""

from __future__ import annotations

import json
import math
import random
import re
import threading
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import joblib
import numpy as np
from sklearn.ensemble import RandomForestClassifier
from sklearn.linear_model import LogisticRegression
from sklearn.metrics import f1_score, roc_auc_score
from sklearn.model_selection import GroupKFold, cross_val_predict
from sklearn.pipeline import make_pipeline
from sklearn.preprocessing import StandardScaler

import stockage

ROOT = Path(__file__).resolve().parent.parent
CHEMIN_MODELE_DEFAUT = ROOT / "data" / "modele_reranker_rf.joblib"
CHEMIN_META_DEFAUT = ROOT / "data" / "modele_reranker_meta.json"

NOMS_FEATURES: tuple[str, ...] = (
    "score_vectoriel",
    "score_lexical",
    "match_filtre_sql",
    "est_calcul",
    "est_chunk_entete",
    "est_chunk_ligne",
    "est_chunk_ocr",
    "match_entite_exacte",
    "intention_article",
    "intention_clause_ocr",
)

_MOTS_ARTICLE = (
    "article",
    "articles",
    "produit",
    "produits",
    "ligne",
    "lignes",
    "designation",
    "quantite",
    "prix unitaire",
    "materiel",
    "fourniture",
    "equipement",
    "achat",
    "مواد",
    "منتج",
    "منتجات",
    "سلع",
    "كميه",
    "ثمن",
    "بند",
    "سطر",
    "مشتريات",
)

_MOTS_CLAUSE_OCR = (
    "paiement",
    "virement",
    "cheque",
    "condition",
    "conditions",
    "modalite",
    "delai",
    "rib",
    "iban",
    "banque",
    "adresse",
    "livraison",
    "penalite",
    "garantie",
    "mention",
    "دفع",
    "شروط",
    "تحويل",
    "شيك",
    "بنك",
    "عنوان",
    "تسليم",
    "اجل",
    "ضمان",
)

_MODELE_LOCK = threading.Lock()
_MODELE_CACHE: dict[str, Any] = {"chemin": None, "mtime": None, "bundle": None}


def detecter_intentions_question(question: str) -> dict[str, float]:
    """Extrait les signaux d'intention FR/AR de la question."""
    q_norm = stockage.normaliser_texte_recherche(question)
    est_article = 1.0 if any(m in q_norm for m in _MOTS_ARTICLE) else 0.0
    est_clause = 1.0 if any(m in q_norm for m in _MOTS_CLAUSE_OCR) else 0.0
    return {
        "intention_article": est_article,
        "intention_clause_ocr": est_clause,
    }


def _match_entite_exacte(question: str, chunk: dict) -> float:
    """Verifie si le numero, l'ICE ou un nom du chunk apparait dans la question."""
    q_norm = stockage.normaliser_texte_recherche(question)
    if not q_norm:
        return 0.0
    num = chunk.get("numero_document")
    if num and len(stockage.normaliser_texte_recherche(num)) >= 3:
        if stockage.normaliser_texte_recherche(num) in q_norm:
            return 1.0
    for champ in ("fournisseur", "client"):
        val = chunk.get(champ)
        if not val:
            continue
        v_norm = stockage.normaliser_texte_recherche(val)
        if len(v_norm) >= 3 and v_norm in q_norm:
            return 1.0
        mots = [
            m
            for m in v_norm.split()
            if len(m) >= 4
            and m
            not in {
                "sarl",
                "sas",
                "sa",
                "services",
                "service",
                "fournitures",
                "شركه",
                "مؤسسه",
                "للخدمات",
                "للتوريدات",
            }
        ]
        if any(re.search(rf"(?<!\w){re.escape(m)}(?!\w)", q_norm) for m in mots):
            return 1.0
    m_ice = re.search(r"\b\d{15}\b", question)
    if m_ice and m_ice.group(0) in str(chunk.get("texte") or ""):
        return 1.0
    return 0.0


def extraire_features_candidat(
    question: str,
    chunk: dict,
    *,
    score_vectoriel: float | None,
    score_lexical: float,
    a_filtres_sql: bool,
    est_dans_sql: bool,
    est_calcul: bool,
) -> dict[str, float]:
    """Construit les 10 features IR d'un couple (question, chunk) pour le re-ranker."""
    intentions = detecter_intentions_question(question)
    vec = (
        max(0.0, min(1.0, float(score_vectoriel)))
        if score_vectoriel is not None
        else max(0.0, min(1.0, float(score_lexical)))
    )
    lex = max(0.0, min(1.0, float(score_lexical)))
    if not a_filtres_sql:
        match_sql = 0.5
    else:
        match_sql = 1.0 if est_dans_sql else 0.0

    ts = str(chunk.get("type_source") or "")
    return {
        "score_vectoriel": round(vec, 4),
        "score_lexical": round(lex, 4),
        "match_filtre_sql": match_sql,
        "est_calcul": 1.0 if est_calcul else 0.0,
        "est_chunk_entete": 1.0 if ts == "facture" else 0.0,
        "est_chunk_ligne": 1.0 if ts == "ligne" else 0.0,
        "est_chunk_ocr": 1.0 if ts == "page_ocr" else 0.0,
        "match_entite_exacte": _match_entite_exacte(question, chunk),
        "intention_article": intentions["intention_article"],
        "intention_clause_ocr": intentions["intention_clause_ocr"],
    }


def _vecteur(feats: dict[str, float]) -> list[float]:
    return [float(feats[k]) for k in NOMS_FEATURES]


def _score_statique(feats: dict[str, float]) -> float:
    """Ancienne formule heuristique (baseline) : 0.70*vec + 0.25*lex + 0.15*sql."""
    bonus_sql = 0.15 if feats["match_filtre_sql"] >= 0.99 else 0.0
    return round(
        0.70 * feats["score_vectoriel"] + 0.25 * feats["score_lexical"] + bonus_sql, 4
    )


def _construire_dataset_ranking(
    *, seed: int = 42
) -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray, np.ndarray, dict]:
    """Genere un benchmark IR bilingue FR/AR realiste groupe par requete (query_id).

    Couvre 4 familles de requetes avec candidats concurrents realistes (facture,
    ligne, page_ocr, distracteurs d'autres factures) ou les interactions non
    lineaires entre intention et type de chunk sont determinantes.
    """
    rng = random.Random(seed)
    X_rows: list[list[float]] = []
    y_rows: list[int] = []
    qids: list[int] = []
    vec_scores: list[float] = []
    static_scores: list[float] = []

    nb_requetes = 60
    familles = ("calcul_total", "recherche_article", "clause_ocr", "entite_precise")

    for qid in range(nb_requetes):
        famille = familles[qid % len(familles)]
        a_filtre = famille in ("calcul_total", "entite_precise") or rng.random() < 0.45

        # 8 candidats par requete : 1-2 chunks pertinents + 6-7 distracteurs realistes
        candidats_spec: list[tuple[dict[str, float], int]] = []

        if famille == "calcul_total":
            # Chunk pertinent : en-tete 'facture' qui porte les totaux HT/TVA/TTC
            rel = {
                "score_vectoriel": round(rng.uniform(0.58, 0.86), 4),
                "score_lexical": round(rng.uniform(0.35, 0.85), 4),
                "match_filtre_sql": 1.0 if a_filtre else 0.5,
                "est_calcul": 1.0,
                "est_chunk_entete": 1.0,
                "est_chunk_ligne": 0.0,
                "est_chunk_ocr": 0.0,
                "match_entite_exacte": 1.0 if rng.random() < 0.80 else 0.0,
                "intention_article": 0.0,
                "intention_clause_ocr": 0.0,
            }
            candidats_spec.append((rel, 1))
            # Distracteur 1 : page_ocr meme facture, score vec comparable ou superieur
            candidats_spec.append(
                (
                    {
                        **rel,
                        "score_vectoriel": round(
                            min(
                                0.95,
                                max(
                                    0.35,
                                    rel["score_vectoriel"] + rng.uniform(-0.08, 0.12),
                                ),
                            ),
                            4,
                        ),
                        "score_lexical": round(rng.uniform(0.25, 0.70), 4),
                        "est_chunk_entete": 0.0,
                        "est_chunk_ocr": 1.0,
                    },
                    0,
                )
            )
            # Distracteur 2 : ligne de la meme facture (fournisseur + montant partiel)
            candidats_spec.append(
                (
                    {
                        **rel,
                        "score_vectoriel": round(rng.uniform(0.52, 0.84), 4),
                        "score_lexical": round(rng.uniform(0.20, 0.65), 4),
                        "est_chunk_entete": 0.0,
                        "est_chunk_ligne": 1.0,
                    },
                    0,
                )
            )

        elif famille == "recherche_article":
            # Chunk pertinent : 'ligne' contenant la designation/quantite/PU exacte
            rel = {
                "score_vectoriel": round(rng.uniform(0.56, 0.88), 4),
                "score_lexical": round(rng.uniform(0.40, 0.90), 4),
                "match_filtre_sql": 1.0 if a_filtre else 0.5,
                "est_calcul": 1.0 if rng.random() < 0.35 else 0.0,
                "est_chunk_entete": 0.0,
                "est_chunk_ligne": 1.0,
                "est_chunk_ocr": 0.0,
                "match_entite_exacte": 1.0 if rng.random() < 0.65 else 0.0,
                "intention_article": 1.0,
                "intention_clause_ocr": 0.0,
            }
            candidats_spec.append((rel, 1))
            # Distracteur 1 : en-tete facture (score vec proche ou superieur)
            candidats_spec.append(
                (
                    {
                        **rel,
                        "score_vectoriel": round(
                            min(
                                0.94,
                                max(
                                    0.35,
                                    rel["score_vectoriel"] + rng.uniform(-0.08, 0.12),
                                ),
                            ),
                            4,
                        ),
                        "score_lexical": round(rng.uniform(0.30, 0.70), 4),
                        "est_chunk_entete": 1.0,
                        "est_chunk_ligne": 0.0,
                    },
                    0,
                )
            )
            # Distracteur 2 : autre ligne meme facture, faible recouvrement lexical
            candidats_spec.append(
                (
                    {
                        **rel,
                        "score_vectoriel": round(rng.uniform(0.45, 0.76), 4),
                        "score_lexical": round(rng.uniform(0.0, 0.25), 4),
                    },
                    0,
                )
            )

        elif famille == "clause_ocr":
            # Chunk pertinent : 'page_ocr' avec conditions paiement/livraison/RIB
            rel = {
                "score_vectoriel": round(rng.uniform(0.50, 0.85), 4),
                "score_lexical": round(rng.uniform(0.35, 0.90), 4),
                "match_filtre_sql": 1.0 if a_filtre else 0.5,
                "est_calcul": 0.0,
                "est_chunk_entete": 0.0,
                "est_chunk_ligne": 0.0,
                "est_chunk_ocr": 1.0,
                "match_entite_exacte": 1.0 if rng.random() < 0.50 else 0.0,
                "intention_article": 0.0,
                "intention_clause_ocr": 1.0,
            }
            candidats_spec.append((rel, 1))
            # Distracteur 1 : en-tete facture fort score vec mais sans la clause
            candidats_spec.append(
                (
                    {
                        **rel,
                        "score_vectoriel": round(
                            min(
                                0.95,
                                max(
                                    0.35,
                                    rel["score_vectoriel"] + rng.uniform(-0.07, 0.14),
                                ),
                            ),
                            4,
                        ),
                        "score_lexical": round(rng.uniform(0.10, 0.45), 4),
                        "est_chunk_entete": 1.0,
                        "est_chunk_ocr": 0.0,
                    },
                    0,
                )
            )
            # Distracteur piege 2 : ligne de facture
            candidats_spec.append(
                (
                    {
                        **rel,
                        "score_vectoriel": round(rng.uniform(0.42, 0.75), 4),
                        "score_lexical": round(rng.uniform(0.0, 0.30), 4),
                        "est_chunk_ligne": 1.0,
                        "est_chunk_ocr": 0.0,
                    },
                    0,
                )
            )

        else:  # entite_precise (numero, ICE, fournisseur)
            rel = {
                "score_vectoriel": round(rng.uniform(0.55, 0.90), 4),
                "score_lexical": round(rng.uniform(0.45, 0.95), 4),
                "match_filtre_sql": 1.0,
                "est_calcul": 1.0 if rng.random() < 0.40 else 0.0,
                "est_chunk_entete": 1.0,
                "est_chunk_ligne": 0.0,
                "est_chunk_ocr": 0.0,
                "match_entite_exacte": 1.0,
                "intention_article": 0.0,
                "intention_clause_ocr": 0.0,
            }
            candidats_spec.append((rel, 1))
            # Distracteur : autre facture proche (meme secteur) hors filtre SQL
            candidats_spec.append(
                (
                    {
                        **rel,
                        "score_vectoriel": round(
                            min(
                                0.95,
                                max(
                                    0.35,
                                    rel["score_vectoriel"] + rng.uniform(-0.08, 0.12),
                                ),
                            ),
                            4,
                        ),
                        "score_lexical": round(rng.uniform(0.15, 0.50), 4),
                        "match_filtre_sql": 0.0,
                        "match_entite_exacte": 0.0,
                    },
                    0,
                )
            )
            # Distracteur : page OCR hors cible
            candidats_spec.append(
                (
                    {
                        **rel,
                        "score_vectoriel": round(rng.uniform(0.45, 0.78), 4),
                        "score_lexical": round(rng.uniform(0.10, 0.40), 4),
                        "match_filtre_sql": 0.0,
                        "est_chunk_entete": 0.0,
                        "est_chunk_ocr": 1.0,
                        "match_entite_exacte": 0.0,
                    },
                    0,
                )
            )

        # 5 distracteurs supplementaires issus d'autres factures du corpus
        for _ in range(5):
            ts = rng.choice(("facture", "ligne", "page_ocr"))
            distracteur = {
                "score_vectoriel": round(rng.uniform(0.18, 0.74), 4),
                "score_lexical": round(rng.uniform(0.0, 0.40), 4),
                "match_filtre_sql": 0.0 if a_filtre else 0.5,
                "est_calcul": candidats_spec[0][0]["est_calcul"],
                "est_chunk_entete": 1.0 if ts == "facture" else 0.0,
                "est_chunk_ligne": 1.0 if ts == "ligne" else 0.0,
                "est_chunk_ocr": 1.0 if ts == "page_ocr" else 0.0,
                "match_entite_exacte": 0.0,
                "intention_article": candidats_spec[0][0]["intention_article"],
                "intention_clause_ocr": candidats_spec[0][0]["intention_clause_ocr"],
            }
            candidats_spec.append((distracteur, 0))

        rng.shuffle(candidats_spec)
        for feats, label in candidats_spec:
            X_rows.append(_vecteur(feats))
            y_rows.append(label)
            qids.append(qid)
            vec_scores.append(feats["score_vectoriel"])
            static_scores.append(_score_statique(feats))

    X = np.asarray(X_rows, dtype=np.float64)
    y = np.asarray(y_rows, dtype=np.int64)
    g = np.asarray(qids, dtype=np.int64)
    v_arr = np.asarray(vec_scores, dtype=np.float64)
    s_arr = np.asarray(static_scores, dtype=np.float64)

    stats = {
        "nb_requetes": nb_requetes,
        "nb_couples_total": int(len(y)),
        "nb_pertinents": int(y.sum()),
        "nb_non_pertinents": int((y == 0).sum()),
        "familles_requetes": list(familles),
        "seed": seed,
        "protocole": (
            "Validation croisee GroupKFold (5 folds, groupes par query_id : 100 % "
            "requetes inedites en test) comparant FAISS seul, Fusion statique "
            "(0.70/0.25/0.15), Regression Logistique et RandomForest Re-ranker."
        ),
    }
    return X, y, g, v_arr, s_arr, stats


def _metriques_ranking(
    y_true: np.ndarray, scores: np.ndarray, qids: np.ndarray
) -> dict[str, Any]:
    """Calcule MRR, NDCG@3, Precision@1, Recall@3, F1 et ROC-AUC par requete."""
    mrrs: list[float] = []
    ndcg3s: list[float] = []
    p1s: list[float] = []
    r3s: list[float] = []

    for qid in np.unique(qids):
        mask = qids == qid
        yt = y_true[mask]
        sc = scores[mask]
        ordre = np.argsort(-sc, kind="mergesort")
        yt_ord = yt[ordre]
        total_rel = int(yt.sum())
        if total_rel == 0:
            continue

        # Precision@1
        p1s.append(float(yt_ord[0]))

        # MRR
        pos = np.where(yt_ord == 1)[0]
        mrrs.append(1.0 / float(pos[0] + 1) if len(pos) else 0.0)

        # Recall@3
        top3 = yt_ord[:3]
        r3s.append(float(top3.sum()) / float(total_rel))

        # NDCG@3
        dcg = sum(float(rel) / math.log2(rank + 2) for rank, rel in enumerate(top3))
        ideal = np.sort(yt)[::-1][:3]
        idcg = sum(float(rel) / math.log2(rank + 2) for rank, rel in enumerate(ideal))
        ndcg3s.append(dcg / idcg if idcg > 0 else 0.0)

    preds = (scores >= 0.50).astype(np.int64)
    return {
        "mrr": round(float(np.mean(mrrs)), 4) if mrrs else 0.0,
        "ndcg_at_3": round(float(np.mean(ndcg3s)), 4) if ndcg3s else 0.0,
        "precision_at_1": round(float(np.mean(p1s)), 4) if p1s else 0.0,
        "recall_at_3": round(float(np.mean(r3s)), 4) if r3s else 0.0,
        "f1": round(float(f1_score(y_true, preds, zero_division=0)), 4),
        "roc_auc": round(float(roc_auc_score(y_true, scores)), 4),
    }


def entrainer_modele(*, seed: int = 42) -> dict[str, Any]:
    """Entraine le RandomForest Re-ranker et evalue le benchmark 5-fold GroupKFold."""
    X, y, qids, vec_scores, static_scores, stats = _construire_dataset_ranking(
        seed=seed
    )
    cv = GroupKFold(n_splits=5)

    rf = RandomForestClassifier(
        n_estimators=200,
        max_depth=8,
        min_samples_leaf=2,
        class_weight="balanced",
        random_state=seed,
        n_jobs=1,
    )
    lr = make_pipeline(
        StandardScaler(),
        LogisticRegression(max_iter=500, class_weight="balanced", random_state=seed),
    )

    rf_cv_scores = cross_val_predict(
        rf, X, y, cv=cv, groups=qids, method="predict_proba"
    )[:, 1]
    lr_cv_scores = cross_val_predict(
        lr, X, y, cv=cv, groups=qids, method="predict_proba"
    )[:, 1]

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
        "modele": "RandomForestClassifier (Learning-to-Rank RAG)",
        "hyperparametres": {
            "n_estimators": 200,
            "max_depth": 8,
            "min_samples_leaf": 2,
            "class_weight": "balanced",
        },
        "entrainement_le": datetime.now(timezone.utc).isoformat(),
        "features": list(NOMS_FEATURES),
        "dataset": stats,
        "comparaison_modeles": {
            "faiss_seul": _metriques_ranking(y, vec_scores, qids),
            "fusion_statique": _metriques_ranking(y, static_scores, qids),
            "logistic_regression": _metriques_ranking(y, lr_cv_scores, qids),
            "random_forest": _metriques_ranking(y, rf_cv_scores, qids),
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
    chemin_modele: Path | None = None,
    chemin_meta: Path | None = None,
    *,
    seed: int = 42,
) -> dict[str, Any]:
    cible_modele = (
        Path(chemin_modele) if chemin_modele is not None else CHEMIN_MODELE_DEFAUT
    )
    cible_meta = (
        Path(chemin_meta)
        if chemin_meta is not None
        else cible_modele.with_name("modele_reranker_meta.json")
    )

    bundle = entrainer_modele(seed=seed)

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
    """Charge le re-ranker depuis le disque (lecture seule) ou l'entraine en memoire."""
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

        bundle = entrainer_modele()
        _MODELE_CACHE["chemin"] = "__memoire__"
        _MODELE_CACHE["mtime"] = None
        _MODELE_CACHE["bundle"] = bundle
        return bundle


def obtenir_metriques(chemin_modele: Path | None = None) -> dict[str, Any]:
    return dict(obtenir_bundle(chemin_modele=chemin_modele)["metriques"])


def reranker_candidats(
    question: str,
    candidats: list[dict],
    *,
    a_filtres_sql: bool,
    factures_sql_ids: set[int],
    est_calcul: bool,
    chemin_modele: Path | None = None,
) -> list[dict]:
    """Calcule le score Learning-to-Rank RandomForest pour chaque candidat RAG."""
    if not candidats:
        return []

    bundle = obtenir_bundle(chemin_modele=chemin_modele)
    modele: RandomForestClassifier = bundle["modele"]

    feats_list = [
        extraire_features_candidat(
            question,
            c,
            score_vectoriel=c.get("score_vectoriel"),
            score_lexical=float(c.get("score_lexical") or 0.0),
            a_filtres_sql=a_filtres_sql,
            est_dans_sql=c.get("facture_id") in factures_sql_ids,
            est_calcul=est_calcul,
        )
        for c in candidats
    ]
    X = np.asarray([_vecteur(f) for f in feats_list], dtype=np.float64)
    probas = modele.predict_proba(X)[:, 1]

    enrichis: list[dict] = []
    for cand, feats, proba in zip(candidats, feats_list, probas):
        p = float(proba)
        statique = float(cand.get("score") or _score_statique(feats))
        # Combinaison 80% proba RandomForest + 20% score continu pour departage fin.
        score_final = round(0.80 * p + 0.20 * min(1.0, max(0.0, statique)), 4)
        enrichis.append(
            {
                **cand,
                "score_statique": round(statique, 4),
                "score_reranker": round(p, 4),
                "score": score_final,
            }
        )
    return enrichis


def main() -> None:
    metriques = entrainer_et_sauvegarder()
    print("=== Modele RandomForest Re-ranker RAG entraine ===")
    print(f"Sauvegarde : {CHEMIN_MODELE_DEFAUT}")
    ds = metriques["dataset"]
    print(
        f"Dataset    : {ds['nb_requetes']} requetes "
        f"({ds['nb_couples_total']} couples question-chunk)"
    )
    print("\nComparaison IR 5-fold GroupKFold :")
    for nom, m in metriques["comparaison_modeles"].items():
        print(
            f"  - {nom:20s} | MRR={m['mrr']:.4f} | NDCG@3={m['ndcg_at_3']:.4f} | "
            f"P@1={m['precision_at_1']:.4f} | R@3={m['recall_at_3']:.4f} | "
            f"AUC={m['roc_auc']:.4f}"
        )
    print("\nTop 5 Feature Importances (RandomForest Re-ranker) :")
    for feat, imp in list(metriques["importances_variables"].items())[:5]:
        print(f"  - {feat:22s} : {imp * 100:5.2f} %")


if __name__ == "__main__":
    main()
