# Contexte & Règles du Projet — DocumentAI (Factures FR / AR / Bilingue + RAG)

## 1. Objectif du Projet
Application web locale d'extraction structurée, de validation comptable et de recherche intelligente (**RAG hybride**) sur des factures et devis marocains/internationaux (**Français, Arabe, Bilingue**) aux formats PDF et image.
- **Contrainte stricte :** Aucun entraînement ou fine-tuning de modèle. Utilisation exclusive d'OCR (`PaddleOCR`), de VLM (`Gemini API` avec sortie JSON structurée, secours local `Ollama` et secours OCR local), et d'un moteur RAG hybride (**SQLite + FAISS**).

## 2. Architecture Active & Environnement
- **OS & Shell :** Windows (PowerShell).
- **Environnement Python :** utiliser l'environnement virtuel unique du projet (`.venv-documentai` s'il est configuré, sinon `.venv`) sans jamais créer d'environnement virtuel secondaire.
- **Dossier applicatif actif unique : `DocumentAI_Web/`**
  - `lancer_web.py` : point d'entrée de lancement du serveur Uvicorn (`127.0.0.1:8000`).
  - `app.py` : backend FastAPI (upload/traitements, consultation/correction SQLite, endpoints RAG et exports).
  - `traitement_document.py` : pipeline OCR + routage d'extraction par page + agrégation + contrôles.
  - `stockage.py` : persistance SQLite principale (`data/document_ai.db` : `factures`, `lignes_facture`, `validations`, `pages_document`, `pages_document_fts`).
  - `rag_hybride.py` : RAG hybride global (requêtes/agrégations `Decimal` sur `stockage.py` + index vectoriel FAISS `data/rag_index/` via `BAAI/bge-m3` + synthèse citée Gemini).
  - `rag_document.py` : RAG mono-facture sur extraits FTS5 + Gemini.
  - `rapport_pdf.py` : export PDF bilingue FR/AR (ReportLab + `arabic-reshaper` + `python-bidi`).
  - `moteur/` : logique d'extraction et validation (`extraction_gemini.py`, `validation_donnees.py`, `extraction_ocr_prioritaire.py`, `corroboration_ocr.py`, `extraction_vision.py`, `extraction_souple.py`, `extract_devis_multipage.py`).
  - `static/` : interface web SPA (`index.html`, `app.js`, `styles.css` — pas de dossier `templates/` dans `DocumentAI_Web/`).
  - `tests/` : tests unitaires Python (`unittest`) et test UI Node (`test_factures_ui.cjs`).
  - `data/` : stockage local des jobs, `document_ai.db` et `rag_index/`.
  - `.env` : contient `GEMINI_API_KEY` et `GEMINI_MODEL` (ne jamais exposer ni commiter).

## 3. Règles Impératives pour Toutes les Tâches

### Règle 1 — Périmètre actif uniquement
- Travailler **uniquement dans `DocumentAI_Web/`**.
- **Ne jamais modifier ni toucher** à `Integration_Gemini/`, `scripts/`, `dataset_document_ai/`, `templates/`, `demo/`, ni aux anciens benchmarks/moteurs V6 figés (`extract_json.py`, `extract_demo_v2.py`, `fusion_ocr.py`).
- Ne pas recréer de dossiers de benchmark, d'environnements virtuels secondaires ni de scripts `essai_*.py` à la racine.

### Règle 2 — Source de vérité unique (Stockage & RAG)
- La pile active de référence est **`DocumentAI_Web/stockage.py` (`data/document_ai.db`) + `DocumentAI_Web/rag_hybride.py` (`data/rag_index/` FAISS)** (ainsi que `rag_document.py` sur `pages_document_fts`).
- **Ne pas développer de nouvelles lectures, routes ou fonctionnalités** sur `moteur/base_sql.py` (`data/factures.db`) ni sur `moteur/index_vectoriel.py` (`data/chroma_db/`).

### Règle 3 — Contrats intouchables
- **Ne jamais supprimer** `DocumentAI_Web/moteur/extraction_vision.py` (fournit `Line` et `validate_output()` utilisés par `traitement_document.py` et `extraction_ocr_prioritaire.py`) ni `DocumentAI_Web/moteur/extraction_souple.py` (fournit `norm()`, `number()` et `extract()` utilisés par `traitement_document.py`, `corroboration_ocr.py`, `extraction_ocr_prioritaire.py` et `extraction_vision.py`).
- **Ne pas modifier les signatures** ni le format de retour de `configuration()`, `request_json()` et `_charger_env()` dans `DocumentAI_Web/moteur/extraction_gemini.py` (partagés par `lancer_web.py`, `app.py`, `rag_document.py`, `rag_hybride.py`, `verifier_gemini.py` et `moteur/index_vectoriel.py`).
- **Ne pas renommer** `rag_hybride._EMBEDDER` ni `rag_hybride._EMBEDDER_NAME` (référencés directement par `app.py` et `moteur/index_vectoriel.py`).
- Dans `DocumentAI_Web/static/app.js`, **conserver intacte la ligne commentaire `// Consultation SQLite :`** ainsi que les symboles `node()` et `lineLabels` (ancres de découpage de `tests/test_factures_ui.cjs`).
- Dans `DocumentAI_Web/moteur/validation_donnees.py`, préserver le contrat de `valider_calculs()` (dernier élément = `TOTAL_HT_TVA_TTC` avec clés `etat` et `ecart`, attendu par `app.py:validate_amounts()`).

### Règle 4 — Discipline d'exécution & Vérification
- **Avant toute modification :** lister explicitement les fichiers impactés (et vérifier s'ils existent déjà dans `DocumentAI_Web/` ou `DocumentAI_Web/moteur/` avant toute création).
- **Après chaque tâche :** exécuter les tests unitaires concernés (`DocumentAI_Web/tests/test_*.py` et/ou `node DocumentAI_Web/tests/test_factures_ui.cjs`) et rapporter le résultat exact.
- Toujours charger `.env` au démarrage (`lancer_web.py` et `app.py`) sans exposer de secrets.
- Préserver la compatibilité stricte **Français / Arabe** (UTF-8 partout : JSON, SQLite, FTS5, FAISS, PDF et `dir="auto"` côté UI) et ne jamais inventer ni recalculer les montants absents.
