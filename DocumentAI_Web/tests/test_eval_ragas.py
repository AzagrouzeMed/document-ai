"""Tests unitaires hors-ligne pour le module d'evaluation RAGAS + MLflow."""

from __future__ import annotations

import json
import tempfile
from pathlib import Path

import stockage
from moteur import eval_ragas


def _creer_base_test(dossier: Path) -> Path:
    base = dossier / "document_ai.db"
    stockage.initialiser_base(base)
    factures = [
        {
            "document_id": "DOC-29",
            "type_document": "facture",
            "numero_document": "DEMO-2025-00029",
            "fournisseur": "BAHJA Fournitures SARL / بهجة للتوريدات",
            "client": "SAFA Services SARL",
            "date": "2025-01-29",
            "date_echeance": "2025-03-15",
            "devise": "MAD",
            "total_ht": 336.69,
            "montant_tva": 67.34,
            "total_ttc": 404.03,
            "lignes": [{"designation": "Ramette papier A4", "quantite": 1}],
        },
        {
            "document_id": "DOC-08",
            "type_document": "facture",
            "numero_document": "DEMO-2025-00008",
            "fournisseur": "الريف للتوريدات",
            "client": "شركة النور",
            "date": "2025-09-19",
            "devise": "MAD",
            "total_ht": 714.84,
            "montant_tva": 142.97,
            "total_ttc": 857.81,
            "lignes": [{"designation": "ورق طباعة", "quantite": 2}],
        },
    ]
    for doc in factures:
        stockage.enregistrer_facture(
            json.dumps(doc, ensure_ascii=False),
            base,
            traitement_id=doc["document_id"],
            chemin_original=f"/tmp/{doc['document_id']}.pdf",
        )
    return base


def test_construire_cas_evaluation_bilingue_fr_ar():
    with tempfile.TemporaryDirectory() as tmp:
        base = _creer_base_test(Path(tmp))
        cas = eval_ragas.construire_cas_evaluation(base)
        assert len(cas) >= 4
        langues = {c["langue"] for c in cas}
        assert langues == {"fr", "ar"}
        assert any("DEMO-2025-00029" in c["question"] for c in cas)
        assert any("DEMO-2025-00008" in c["question"] for c in cas)


def test_extraire_contextes_rag_combine_sql_et_sources():
    res_rag = {
        "calculs": {
            "nombre_factures": 2,
            "par_devise": {
                "MAD": {
                    "nombre_factures": 2,
                    "total_ht": "1051.53",
                    "montant_tva": "210.31",
                    "total_ttc": "1261.84",
                    "moyenne_ttc": "630.92",
                }
            },
        },
        "sources": [
            {"id": "S1", "extrait": "Conditions : 45 jours, cheque."},
            {"id": "S2", "extrait": "Livraison : 27/01/2025."},
        ],
    }
    ctxs = eval_ragas.extraire_contextes_rag(res_rag)
    assert len(ctxs) == 3
    assert "Total TTC=1261.84" in ctxs[0]
    assert "45 jours" in ctxs[1]


def test_agreger_scores_ignore_none_et_calcule_moyenne():
    details = [
        {
            "scores": {
                "faithfulness": 1.0,
                "answer_relevancy": 0.9,
                "context_precision": 0.8,
                "context_recall": 1.0,
            }
        },
        {
            "scores": {
                "faithfulness": 0.8,
                "answer_relevancy": None,
                "context_precision": 1.0,
                "context_recall": 0.8,
            }
        },
    ]
    moy = eval_ragas.agreger_scores(details)
    assert moy["faithfulness"] == 0.9
    assert moy["answer_relevancy"] == 0.9
    assert moy["context_precision"] == 0.9
    assert moy["context_recall"] == 0.9
    assert moy["score_moyen"] == 0.9
