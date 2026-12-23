"""Evaluation du pipeline RAG hybride FR/AR avec RAGAS et suivi MLflow.

Evalue 4 metriques RAGAS standard sur le vrai pipeline `rag_hybride.py` :
- Faithfulness (fidelite de la reponse aux extraits recuperes)
- Answer Relevancy (pertinence de la reponse par rapport a la question)
- Context Precision (classement des extraits pertinents en tete)
- Context Recall (couverture de la verite terrain dans les extraits)

Execution locale :
    python -m moteur.eval_ragas
Visualisation dans MLflow :
    mlflow ui --backend-store-uri sqlite:///mlflow.db --port 5000
"""

from __future__ import annotations

import asyncio
import json
import math
import os
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import rag_hybride
import stockage
from moteur import extraction_gemini as gemini

ROOT = Path(__file__).resolve().parent.parent
CHEMIN_BASE_DEFAUT = ROOT / "data" / "document_ai.db"
CHEMIN_INDEX_DEFAUT = ROOT / "data" / "rag_index"
CHEMIN_RAPPORT_DEFAUT = ROOT / "data" / "eval_ragas_meta.json"


def _sauvegarder_atomique_json(chemin: Path, obj: dict[str, Any]) -> None:
    chemin.parent.mkdir(parents=True, exist_ok=True)
    tmp = chemin.with_name(chemin.name + "." + uuid.uuid4().hex + ".tmp")
    try:
        tmp.write_text(json.dumps(obj, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(chemin)
    finally:
        tmp.unlink(missing_ok=True)


def construire_cas_evaluation(chemin_base: Path) -> list[dict[str, str]]:
    """Construit un jeu de questions FR/AR avec references exactes depuis SQLite."""
    if not Path(chemin_base).is_file():
        return []

    factures = stockage.lister_factures_avec_lignes(
        chemin_base, lecture_seule=True, inclure_pages=False
    )
    if not factures:
        return []

    par_num: dict[str, dict[str, Any]] = {}
    for f in factures:
        num = str(f.get("numero_document") or "").strip()
        if num and num not in par_num:
            par_num[num] = f

    calculs_globaux = stockage.calculer_agregats_factures(factures)
    par_devise = calculs_globaux.get("par_devise") or {}
    resume_global_fr = "; ".join(
        f"{dev}: {agg['nombre_factures']} factures, Total HT {agg['total_ht']} {dev}, "
        f"TVA {agg['montant_tva']} {dev}, Total TTC {agg['total_ttc']} {dev}"
        for dev, agg in par_devise.items()
    )

    cas: list[dict[str, str]] = []

    # 1. Clause documentaire FR sur facture bilingue DEMO-2025-00029 si presente
    if "DEMO-2025-00029" in par_num:
        f29 = par_num["DEMO-2025-00029"]
        cas.append(
            {
                "id": "fr_clause_paiement",
                "langue": "fr",
                "question": (
                    "Quelles sont les conditions de paiement et de livraison "
                    "mentionnees sur la facture DEMO-2025-00029 ?"
                ),
                "reference": (
                    f"Sur la facture DEMO-2025-00029 de {f29.get('fournisseur')}, "
                    "le reglement est par cheque, les conditions de paiement sont "
                    f"45 jours (echeance {f29.get('date_echeance') or '2025-03-15'}), "
                    "la date de livraison est le 27/01/2025 et le total TTC est "
                    f"{f29.get('total_ttc')} {f29.get('devise') or 'MAD'}."
                ),
            }
        )

    # 2. Question FR sur facture francaise (ex. DEMO-2025-00016 ou premiere facture)
    f_fr = par_num.get("DEMO-2025-00016") or factures[0]
    num_fr = f_fr.get("numero_document") or f"#{f_fr['id']}"
    cas.append(
        {
            "id": "fr_detail_facture",
            "langue": "fr",
            "question": (
                f"Qui est le fournisseur et quel est le montant total TTC "
                f"de la facture {num_fr} ?"
            ),
            "reference": (
                f"La facture {num_fr} a ete emise par {f_fr.get('fournisseur')} "
                f"le {f_fr.get('date_facture')} pour un montant total TTC de "
                f"{f_fr.get('total_ttc')} {f_fr.get('devise') or 'MAD'}."
            ),
        }
    )

    # 3. Question FR sur facture bilingue multi-lignes (ex. DEMO-2025-00006)
    if "DEMO-2025-00006" in par_num:
        f06 = par_num["DEMO-2025-00006"]
        cas.append(
            {
                "id": "fr_bilingue_montants",
                "langue": "fr",
                "question": (
                    "Quels sont le fournisseur, la date et le total TTC "
                    "de la facture DEMO-2025-00006 ?"
                ),
                "reference": (
                    f"La facture DEMO-2025-00006 de {f06.get('fournisseur')} "
                    f"datee du {f06.get('date_facture')} a un total TTC de "
                    f"{f06.get('total_ttc')} {f06.get('devise') or 'MAD'}."
                ),
            }
        )

    # 4. Question globale chiffres exacts FR (SQLite Decimal)
    if resume_global_fr:
        cas.append(
            {
                "id": "fr_calcul_global",
                "langue": "fr",
                "question": (
                    "Quel est le total HT, TVA et TTC de toutes les factures "
                    "enregistrees ?"
                ),
                "reference": f"Totaux globaux enregistres : {resume_global_fr}.",
            }
        )

    # 5. Question en arabe sur facture arabe (ex. DEMO-2025-00008)
    f_ar = par_num.get("DEMO-2025-00008") or par_num.get("DEMO-2025-00001")
    if f_ar is not None:
        num_ar = f_ar.get("numero_document")
        cas.append(
            {
                "id": "ar_detail_facture",
                "langue": "ar",
                "question": (
                    f"من هو المورد وما هو المبلغ الإجمالي شامل الضريبة "
                    f"للفاتورة {num_ar}؟"
                ),
                "reference": (
                    f"المورد للفاتورة {num_ar} هو {f_ar.get('fournisseur')} "
                    f"بتاريخ {f_ar.get('date_facture')} والمبلغ الإجمالي شامل الضريبة "
                    f"هو {f_ar.get('total_ttc')} {f_ar.get('devise') or 'MAD'}."
                ),
            }
        )

    # 6. Question globale en arabe
    if resume_global_fr:
        cas.append(
            {
                "id": "ar_calcul_global",
                "langue": "ar",
                "question": (
                    "كم عدد الفواتير المسجلة وما هو المبلغ الإجمالي شامل الضريبة؟"
                ),
                "reference": (
                    f"عدد الفواتير المسجلة هو {len(factures)} فواتير، "
                    f"والمجاميع هي : {resume_global_fr}."
                ),
            }
        )

    return cas


def extraire_contextes_rag(resultat_rag: dict[str, Any]) -> list[str]:
    """Assemble les contextes reels transmis au LLM (calculs SQLite + sources RAG)."""
    contextes: list[str] = []

    calculs = resultat_rag.get("calculs") or {}
    par_devise = calculs.get("par_devise") or {}
    if par_devise:
        lignes_calc = [
            f"Calcul exact SQLite ({calculs.get('nombre_factures', 0)} facture(s)) :"
        ]
        for dev, agg in par_devise.items():
            lignes_calc.append(
                f"{dev}: {agg.get('nombre_factures')} factures, "
                f"Total HT={agg.get('total_ht')}, TVA={agg.get('montant_tva')}, "
                f"Total TTC={agg.get('total_ttc')}, "
                f"Moyenne TTC={agg.get('moyenne_ttc')}"
            )
        contextes.append(" | ".join(lignes_calc))

    for src in (resultat_rag.get("sources") or [])[:5]:
        extrait = str(src.get("extrait") or "").strip()
        if extrait:
            contextes.append(extrait)

    return contextes or ["Aucun extrait trouve."]


def _score_valide(val: Any) -> float | None:
    try:
        f = float(val)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(f):
        return None
    return round(max(0.0, min(1.0, f)), 4)


def agreger_scores(details: list[dict[str, Any]]) -> dict[str, float | None]:
    """Calcule la moyenne de chaque metrique RAGAS sur les cas valides."""
    cles = (
        "faithfulness",
        "answer_relevancy",
        "context_precision",
        "context_recall",
        "semantic_similarity",
    )
    moyennes: dict[str, float | None] = {}
    valeurs_globales: list[float] = []
    for cle in cles:
        vals = [
            d["scores"][cle]
            for d in details
            if isinstance(d.get("scores"), dict) and d["scores"].get(cle) is not None
        ]
        if vals:
            moy = round(sum(vals) / len(vals), 4)
            moyennes[cle] = moy
            valeurs_globales.append(moy)
        else:
            moyennes[cle] = None

    moyennes["score_moyen"] = (
        round(sum(valeurs_globales) / len(valeurs_globales), 4)
        if valeurs_globales
        else None
    )
    return moyennes


def _creer_embedder_ragas():
    """Encapsule le modele local BAAI/bge-m3 dans l'interface BaseRagasEmbedding."""
    from ragas.embeddings.base import BaseRagasEmbedding

    class BgeM3RagasEmbedding(BaseRagasEmbedding):
        def embed_text(self, text: str, **kwargs: Any) -> list[float]:
            vec = rag_hybride.encoder_textes([text])[0]
            return [float(x) for x in vec.tolist()]

        async def aembed_text(self, text: str, **kwargs: Any) -> list[float]:
            return await asyncio.to_thread(self.embed_text, text, **kwargs)

    return BgeM3RagasEmbedding()


def _choisir_modele_juge_disponible(
    client: Any, modele_demande: str | None, modele_defaut: str
) -> str:
    """Selectionne le premier modele Gemini avec quota libre pour le juge RAGAS."""
    env_juge = os.environ.get("GEMINI_RAGAS_MODEL", "").strip()
    candidats_bruts = [
        modele_demande or "",
        env_juge,
        "gemini-3.1-flash-lite",
        "gemini-3.5-flash-lite",
        "gemini-3.5-flash",
        modele_defaut,
    ]
    candidats: list[str] = []
    for m in candidats_bruts:
        propre = m.strip().removeprefix("models/")
        if propre and propre not in candidats:
            candidats.append(propre)

    for candidat in candidats:
        try:
            client.models.generate_content(model=candidat, contents="OK")
            return candidat
        except Exception:
            continue
    return candidats[0]


def _creer_juge_gemini(modele_juge: str | None = None):
    """Cree le juge LLM RAGAS via google-genai et la cle GEMINI_API_KEY du .env."""
    from google import genai
    from ragas.llms import llm_factory

    api_key, modele_defaut = gemini.configuration()
    client = genai.Client(api_key=api_key)
    modele = _choisir_modele_juge_disponible(client, modele_juge, modele_defaut)
    llm = llm_factory(model=modele, provider="google", client=client)
    return llm, modele


async def _evaluer_cas_avec_ragas(
    echantillons: list[dict[str, Any]],
    *,
    modele_juge: str | None = None,
) -> tuple[list[dict[str, Any]], str]:
    """Calcule les 5 metriques RAGAS (ragas 0.4.x) sur chaque echantillon."""
    from ragas.metrics.collections import (
        AnswerRelevancy,
        ContextPrecision,
        ContextRecall,
        Faithfulness,
        SemanticSimilarity,
    )

    llm, nom_juge = _creer_juge_gemini(modele_juge=modele_juge)
    embeddings = _creer_embedder_ragas()

    m_faith = Faithfulness(llm=llm)
    m_relev = AnswerRelevancy(llm=llm, embeddings=embeddings, strictness=1)
    m_cprec = ContextPrecision(llm=llm)
    m_crec = ContextRecall(llm=llm)
    m_sim = SemanticSimilarity(embeddings=embeddings)

    details: list[dict[str, Any]] = []
    for item in echantillons:
        q = item["question"]
        rep = item["response"]
        ref = item["reference"]
        ctxs = item["retrieved_contexts"]

        scores: dict[str, float | None] = {}
        erreurs: dict[str, str] = {}

        for cle, coro in (
            ("faithfulness", m_faith.ascore(q, rep, ctxs)),
            ("answer_relevancy", m_relev.ascore(q, rep)),
            ("context_precision", m_cprec.ascore(q, ref, ctxs)),
            ("context_recall", m_crec.ascore(q, ctxs, ref)),
            ("semantic_similarity", m_sim.ascore(ref, rep)),
        ):
            try:
                res = await asyncio.wait_for(coro, timeout=25.0)
                scores[cle] = _score_valide(getattr(res, "value", res))
            except Exception as exc:
                scores[cle] = None
                erreurs[cle] = f"{type(exc).__name__}: {exc}"
        print(
            f"  [RAGAS] {item['id']} ({item['langue']}) -> {scores}",
            flush=True,
        )

        details.append(
            {
                "id": item["id"],
                "langue": item["langue"],
                "question": q,
                "reference": ref,
                "response": rep,
                "etat_rag": item["etat_rag"],
                "nb_contextes": len(ctxs),
                "scores": scores,
                "erreurs": erreurs,
            }
        )

    return details, nom_juge


def _logger_dans_mlflow(
    rapport: dict[str, Any],
    chemin_rapport: Path,
    *,
    tracking_uri: str | None = None,
) -> str | None:
    """Enregistre les metriques RAGAS et le rapport JSON dans l'experience MLflow."""
    try:
        import mlflow
    except ImportError:
        return None

    uri = tracking_uri or os.environ.get(
        "DOCUMENTAI_MLFLOW_URI",
        f"sqlite:///{(ROOT / 'mlflow.db').as_posix()}",
    )
    mlflow.set_tracking_uri(uri)
    mlflow.set_experiment("DocumentAI-MLOps")

    with mlflow.start_run(run_name="RAG-Evaluation-RAGAS"):
        mlflow.log_param("task", "rag_evaluation")
        mlflow.log_param("framework", "ragas")
        mlflow.log_param("judge_model", rapport["modele_juge"])
        mlflow.log_param("embedding_model", rapport["modele_embedding"])
        mlflow.log_param("nb_questions", rapport["nb_questions"])
        mlflow.log_param("langues", "fr,ar,bilingue")

        for cle, val in (rapport.get("metriques_moyennes") or {}).items():
            if val is not None:
                mlflow.log_metric(f"ragas_{cle}", float(val))

        if chemin_rapport.is_file():
            mlflow.log_artifact(str(chemin_rapport))

    return uri


def evaluer_pipeline_rag(
    chemin_base: Path = CHEMIN_BASE_DEFAUT,
    dossier_index: Path = CHEMIN_INDEX_DEFAUT,
    chemin_rapport: Path = CHEMIN_RAPPORT_DEFAUT,
    *,
    modele_juge: str | None = None,
    tracking_uri: str | None = None,
    logger_mlflow: bool = True,
    max_questions: int = 4,
) -> dict[str, Any]:
    """Execute le pipeline RAG sur le benchmark FR/AR et evalue via RAGAS + MLflow."""
    gemini._charger_env()
    cas = construire_cas_evaluation(chemin_base)
    if not cas:
        raise ValueError(f"Aucune facture exploitable dans {chemin_base}.")

    # Selection equilibree FR + AR si limitee pour rester dans le quota Free Tier
    if max_questions and len(cas) > max_questions:
        fr_cas = [c for c in cas if c["langue"] == "fr"]
        ar_cas = [c for c in cas if c["langue"] == "ar"]
        nb_ar = min(len(ar_cas), max(1, max_questions // 3))
        cas = fr_cas[: max_questions - nb_ar] + ar_cas[:nb_ar]

    # Garantit un index FAISS a jour avant l'evaluation
    print(f"[1/4] Synchronisation FAISS ({len(cas)} questions FR/AR)...", flush=True)
    rag_hybride.synchroniser_index(chemin_base, dossier_index)

    # Utilise temporairement un modele Gemini avec quota libre pour la synthese RAG
    ancien_modele = os.environ.get("GEMINI_MODEL")
    try:
        from google import genai

        api_key, modele_defaut = gemini.configuration()
        dispo = _choisir_modele_juge_disponible(
            genai.Client(api_key=api_key), modele_juge, modele_defaut
        )
        os.environ["GEMINI_MODEL"] = dispo
        modele_juge_effectif = dispo
    except Exception:
        modele_juge_effectif = modele_juge
    print(
        f"[2/4] Execution du RAG hybride (modele={modele_juge_effectif})...", flush=True
    )

    echantillons: list[dict[str, Any]] = []
    try:
        for idx, c in enumerate(cas, 1):
            print(f"  [RAG {idx}/{len(cas)}] {c['id']} ({c['langue']})...", flush=True)
            res_rag = rag_hybride.poser_question_hybride(
                c["question"],
                chemin_base,
                dossier_index,
                top_k=5,
                utiliser_llm=True,
            )
            echantillons.append(
                {
                    "id": c["id"],
                    "langue": c["langue"],
                    "question": c["question"],
                    "reference": c["reference"],
                    "response": str(res_rag.get("reponse") or "").strip(),
                    "etat_rag": str(res_rag.get("etat") or ""),
                    "retrieved_contexts": extraire_contextes_rag(res_rag),
                }
            )
    finally:
        if ancien_modele is None:
            os.environ.pop("GEMINI_MODEL", None)
        else:
            os.environ["GEMINI_MODEL"] = ancien_modele

    print("[3/4] Calcul des 5 metriques RAGAS...", flush=True)
    details, nom_juge = asyncio.run(
        _evaluer_cas_avec_ragas(echantillons, modele_juge=modele_juge_effectif)
    )
    moyennes = agreger_scores(details)
    print("[4/4] Sauvegarde rapport JSON + enregistrement MLflow...", flush=True)

    rapport: dict[str, Any] = {
        "framework": "RAGAS",
        "evalue_le": datetime.now(timezone.utc).isoformat(),
        "modele_juge": nom_juge,
        "modele_embedding": rag_hybride.modele_embedding_nom(),
        "nb_questions": len(details),
        "metriques_moyennes": moyennes,
        "details": details,
    }
    _sauvegarder_atomique_json(chemin_rapport, rapport)

    if logger_mlflow and moyennes.get("score_moyen") is not None:
        rapport["mlflow_tracking_uri"] = _logger_dans_mlflow(
            rapport, chemin_rapport, tracking_uri=tracking_uri
        )

    return rapport


def main() -> None:
    rapport = evaluer_pipeline_rag()
    print("=== Evaluation RAGAS du pipeline RAG hybride FR/AR ===")
    print(f"Juge LLM   : {rapport['modele_juge']}")
    print(f"Embeddings : {rapport['modele_embedding']}")
    print(f"Questions  : {rapport['nb_questions']}")
    print("\nScores moyens RAGAS :")
    for cle, val in rapport["metriques_moyennes"].items():
        txt = f"{val:.4f}" if val is not None else "N/A"
        print(f"  - {cle:20s} : {txt}")
    print(f"\nRapport    : {CHEMIN_RAPPORT_DEFAUT}")
    if rapport.get("mlflow_tracking_uri"):
        print(f"MLflow URI : {rapport['mlflow_tracking_uri']}")


if __name__ == "__main__":
    main()
