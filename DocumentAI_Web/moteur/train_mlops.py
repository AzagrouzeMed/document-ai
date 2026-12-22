"""Pipeline d'entrainement continu (CT) avec MLflow pour les 2 modeles ML DocumentAI.

1. Detection de doublons flous (Entity Resolution) : LogisticRegression vs RandomForest
2. Re-ranker Learning-to-Rank RAG (FR / AR) : LogisticRegression vs RandomForest

Execution locale :
    python -m moteur.train_mlops
Interface MLflow :
    mlflow ui --backend-store-uri sqlite:///mlflow.db --port 5000
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

import mlflow
import mlflow.sklearn
from sklearn.ensemble import RandomForestClassifier
from sklearn.linear_model import LogisticRegression
from sklearn.model_selection import GroupKFold, cross_val_predict
from sklearn.pipeline import make_pipeline
from sklearn.preprocessing import StandardScaler

from moteur import detection_doublons as dd
from moteur import reranker_rag as rr

ROOT = Path(__file__).resolve().parent.parent
SEUIL_F1_DOUBLONS = float(os.environ.get("DOCUMENTAI_MIN_F1_DOUBLONS", "0.90"))
SEUIL_MRR_RERANKER = float(os.environ.get("DOCUMENTAI_MIN_MRR_RERANKER", "0.90"))


def _configurer_mlflow(tracking_uri: str | None = None) -> str:
    uri = tracking_uri or os.environ.get(
        "DOCUMENTAI_MLFLOW_URI",
        f"sqlite:///{(ROOT / 'mlflow.db').as_posix()}",
    )
    mlflow.set_tracking_uri(uri)
    mlflow.set_experiment("DocumentAI-MLOps")
    return uri


def entrainer_et_valider_doublons(
    chemin_base: Path | None = None,
    chemin_modele: Path | None = None,
    *,
    seuil_f1: float = SEUIL_F1_DOUBLONS,
    seed: int = 42,
) -> dict[str, Any]:
    """Compare LogisticRegression vs RandomForest sous MLflow et valide F1."""
    X, y, y_regle, groups, stats = dd.construire_dataset_paires(chemin_base, seed=seed)
    cv = GroupKFold(n_splits=5)

    candidats = {
        "Doublons-LogisticRegression": make_pipeline(
            StandardScaler(),
            LogisticRegression(
                max_iter=500, class_weight="balanced", random_state=seed
            ),
        ),
        "Doublons-RandomForest": RandomForestClassifier(
            n_estimators=200,
            max_depth=10,
            min_samples_leaf=2,
            class_weight="balanced",
            random_state=seed,
            n_jobs=1,
        ),
    }

    best_f1 = -1.0
    best_name = ""

    # Baseline SQL exacte loggee comme reference
    met_sql = dd._calculer_metriques(y, y_regle, None)
    with mlflow.start_run(run_name="Doublons-Baseline-SQL-Exact"):
        mlflow.log_param("task", "duplicate_detection")
        mlflow.log_param("model_type", "exact_sql_rule")
        mlflow.log_metric("accuracy", met_sql["accuracy"])
        mlflow.log_metric("precision", met_sql["precision"])
        mlflow.log_metric("recall", met_sql["recall"])
        mlflow.log_metric("f1_score", met_sql["f1"])

    for name, model in candidats.items():
        with mlflow.start_run(run_name=name):
            probas = cross_val_predict(
                model, X, y, cv=cv, groups=groups, method="predict_proba"
            )[:, 1]
            preds = (probas >= dd.SEUIL_DEFAUT).astype("int64")
            met = dd._calculer_metriques(y, preds, probas)
            model.fit(X, y)

            mlflow.log_param("task", "duplicate_detection")
            mlflow.log_param("model_type", name)
            mlflow.log_param("nb_paires", stats["nb_paires_total"])
            mlflow.log_metric("accuracy", met["accuracy"])
            mlflow.log_metric("precision", met["precision"])
            mlflow.log_metric("recall", met["recall"])
            mlflow.log_metric("f1_score", met["f1"])
            if met["roc_auc"] is not None:
                mlflow.log_metric("roc_auc", met["roc_auc"])
            mlflow.sklearn.log_model(
                model, name="model", serialization_format="cloudpickle"
            )

            if met["f1"] >= best_f1:
                best_f1 = met["f1"]
                best_name = name

    print(f"[Doublons] Best model: {best_name} | F1-score: {best_f1:.4f}")
    if best_f1 < seuil_f1:
        raise ValueError(
            f"Validation Doublons echouee : F1={best_f1:.4f} < {seuil_f1:.2f}"
        )

    metriques = dd.entrainer_et_sauvegarder(
        chemin_base=chemin_base, chemin_modele=chemin_modele, seed=seed
    )
    return {"best_model": best_name, "best_f1": best_f1, "metriques": metriques}


def entrainer_et_valider_reranker(
    chemin_modele: Path | None = None,
    *,
    seuil_mrr: float = SEUIL_MRR_RERANKER,
    seed: int = 42,
) -> dict[str, Any]:
    """Compare baselines et modeles Learning-to-Rank sous MLflow et valide MRR."""
    X, y, qids, vec_scores, static_scores, stats = rr._construire_dataset_ranking(
        seed=seed
    )
    cv = GroupKFold(n_splits=5)

    for base_name, scores in (
        ("RAG-Baseline-FAISS-Seul", vec_scores),
        ("RAG-Baseline-Fusion-Statique", static_scores),
    ):
        met_b = rr._metriques_ranking(y, scores, qids)
        with mlflow.start_run(run_name=base_name):
            mlflow.log_param("task", "rag_reranking")
            mlflow.log_param("model_type", base_name)
            mlflow.log_metric("mrr", met_b["mrr"])
            mlflow.log_metric("ndcg_at_3", met_b["ndcg_at_3"])
            mlflow.log_metric("precision_at_1", met_b["precision_at_1"])
            mlflow.log_metric("roc_auc", met_b["roc_auc"])

    candidats = {
        "RAG-Reranker-LogisticRegression": make_pipeline(
            StandardScaler(),
            LogisticRegression(
                max_iter=500, class_weight="balanced", random_state=seed
            ),
        ),
        "RAG-Reranker-RandomForest": RandomForestClassifier(
            n_estimators=200,
            max_depth=8,
            min_samples_leaf=2,
            class_weight="balanced",
            random_state=seed,
            n_jobs=1,
        ),
    }

    best_mrr = -1.0
    best_name = ""

    for name, model in candidats.items():
        with mlflow.start_run(run_name=name):
            scores = cross_val_predict(
                model, X, y, cv=cv, groups=qids, method="predict_proba"
            )[:, 1]
            met = rr._metriques_ranking(y, scores, qids)
            model.fit(X, y)

            mlflow.log_param("task", "rag_reranking")
            mlflow.log_param("model_type", name)
            mlflow.log_param("nb_requetes", stats["nb_requetes"])
            mlflow.log_metric("mrr", met["mrr"])
            mlflow.log_metric("ndcg_at_3", met["ndcg_at_3"])
            mlflow.log_metric("precision_at_1", met["precision_at_1"])
            mlflow.log_metric("recall_at_3", met["recall_at_3"])
            mlflow.log_metric("f1_score", met["f1"])
            mlflow.log_metric("roc_auc", met["roc_auc"])
            mlflow.sklearn.log_model(
                model, name="model", serialization_format="cloudpickle"
            )

            if met["mrr"] >= best_mrr:
                best_mrr = met["mrr"]
                best_name = name

    print(f"[RAG Re-ranker] Best model: {best_name} | MRR: {best_mrr:.4f}")
    if best_mrr < seuil_mrr:
        raise ValueError(
            f"Validation RAG Re-ranker echouee : MRR={best_mrr:.4f} < {seuil_mrr:.2f}"
        )

    metriques = rr.entrainer_et_sauvegarder(chemin_modele=chemin_modele, seed=seed)
    return {"best_model": best_name, "best_mrr": best_mrr, "metriques": metriques}


def train(
    *,
    tracking_uri: str | None = None,
    chemin_base: Path | None = None,
) -> dict[str, Any]:
    """Point d'entree MLOps complet (Doublons RF + RAG Re-ranker RF + MLflow)."""
    uri = _configurer_mlflow(tracking_uri)
    base = chemin_base if chemin_base is not None else ROOT / "data" / "document_ai.db"
    res_dup = entrainer_et_valider_doublons(chemin_base=base)
    res_rr = entrainer_et_valider_reranker()
    return {
        "mlflow_tracking_uri": uri,
        "doublons": res_dup,
        "reranker_rag": res_rr,
    }


if __name__ == "__main__":
    train()
