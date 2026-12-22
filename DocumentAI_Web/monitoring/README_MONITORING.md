# Monitoring Prometheus & Grafana — DocumentAI MLOps

## 1. Démarrage en local
1. Lancer l'application DocumentAI :
   ```powershell
   & ".\.venv\Scripts\python.exe" "DocumentAI_Web\lancer_web.py"
   ```
2. Vérifier l'endpoint des métriques : `http://127.0.0.1:8000/metrics` et `http://127.0.0.1:8000/health`
3. Démarrer Prometheus + Grafana :
   ```powershell
   cd DocumentAI_Web\monitoring
   docker compose up -d
   ```
   - **Prometheus :** `http://localhost:9090` (menu *Status > Targets* → `documentai-api-local` doit être **UP**)
   - **Grafana :** `http://localhost:3000` (identifiants initiaux : `admin` / `admin`, data source Prometheus : `http://prometheus:9090`)

## 2. Requêtes PromQL prêtes pour Grafana

- **Disponibilité de l'API :**
  ```promql
  up{job="documentai-api-local"}
  ```
- **Prédictions RandomForest Doublons (total & par classe) :**
  ```promql
  sum(documentai_doublons_predictions_total)
  sum by (resultat) (documentai_doublons_predictions_total)
  ```
- **Questions RAG Hybride par langue (FR / AR) et état :**
  ```promql
  sum by (langue, etat) (documentai_rag_questions_total)
  ```
- **Transitions de workflow comptable (confirmées / réglées / litiges) :**
  ```promql
  sum by (etat) (documentai_workflow_transitions_total)
  ```
- **Temps de réponse moyen sur `/api/rag/question` :**
  ```promql
  sum(rate(http_request_duration_seconds_sum{handler="/api/rag/question"}[5m]))
  /
  sum(rate(http_request_duration_seconds_count{handler="/api/rag/question"}[5m]))
  ```
- **Temps de réponse P95 global :**
  ```promql
  histogram_quantile(0.95, sum by (le) (rate(http_request_duration_seconds_bucket[5m])))
  ```
- **Taux d'erreur serveur HTTP 5xx (%) :**
  ```promql
  100 * sum(rate(http_requests_total{status=~"5.."}[5m])) / sum(rate(http_requests_total[5m]))
  ```
