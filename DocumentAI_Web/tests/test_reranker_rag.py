"""Tests unitaires et API pour le Re-ranker Learning-to-Rank (RandomForest) du RAG."""
import socket
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import app as web
import rag_hybride
import stockage
from fastapi.testclient import TestClient
from moteur import reranker_rag as rr


class RerankerRagModuleTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.model_path = Path(cls.tmp.name) / 'modele_reranker_test.joblib'
        cls.metriques = rr.entrainer_et_sauvegarder(chemin_modele=cls.model_path, seed=42)

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def test_metriques_groupkfold_rf_surpasse_baselines(self):
        comp = self.metriques['comparaison_modeles']
        for nom in ('faiss_seul', 'fusion_statique', 'logistic_regression', 'random_forest'):
            self.assertIn(nom, comp)
        self.assertGreater(comp['random_forest']['mrr'], comp['faiss_seul']['mrr'])
        self.assertGreater(comp['random_forest']['mrr'], comp['fusion_statique']['mrr'])
        self.assertGreater(comp['random_forest']['ndcg_at_3'], comp['fusion_statique']['ndcg_at_3'])
        self.assertGreater(comp['random_forest']['precision_at_1'], comp['logistic_regression']['precision_at_1'])
        self.assertEqual(set(self.metriques['importances_variables']), set(rr.NOMS_FEATURES))

    def test_reranker_priorise_bon_type_de_chunk_selon_intention(self):
        # 1. Question de calcul total -> doit prioriser le chunk 'facture' devant une page OCR a score vec legerement superieur
        candidats_calcul = [
            {
                'chunk_id': 'f1_p1_fr_1', 'facture_id': 1, 'numero_document': 'FACT-001',
                'fournisseur': 'SAFA Fournitures', 'type_source': 'page_ocr',
                'score_vectoriel': 0.84, 'score_lexical': 0.45, 'score': 0.85,
                'texte': 'Page 1 SAFA Fournitures mentions generales...',
            },
            {
                'chunk_id': 'f1_entete', 'facture_id': 1, 'numero_document': 'FACT-001',
                'fournisseur': 'SAFA Fournitures', 'type_source': 'facture',
                'score_vectoriel': 0.78, 'score_lexical': 0.70, 'score': 0.87,
                'texte': 'Facture FACT-001 | Fournisseur SAFA Fournitures | Total TTC : 1200.00 MAD',
            },
        ]
        res_calc = rr.reranker_candidats(
            'Quel est le total TTC de SAFA Fournitures ?',
            candidats_calcul,
            a_filtres_sql=True,
            factures_sql_ids={1},
            est_calcul=True,
            chemin_modele=self.model_path,
        )
        res_calc.sort(key=lambda c: c['score'], reverse=True)
        self.assertEqual(res_calc[0]['chunk_id'], 'f1_entete')
        self.assertGreater(res_calc[0]['score_reranker'], res_calc[1]['score_reranker'])

        # 2. Question sur les conditions de paiement -> doit prioriser 'page_ocr' devant 'facture'
        candidats_clause = [
            {
                'chunk_id': 'f1_entete', 'facture_id': 1, 'numero_document': 'FACT-001',
                'fournisseur': 'SAFA Fournitures', 'type_source': 'facture',
                'score_vectoriel': 0.82, 'score_lexical': 0.25, 'score': 0.78,
                'texte': 'Facture FACT-001 | Fournisseur SAFA Fournitures | Total TTC : 1200.00 MAD',
            },
            {
                'chunk_id': 'f1_p1_fr_1', 'facture_id': 1, 'numero_document': 'FACT-001',
                'fournisseur': 'SAFA Fournitures', 'type_source': 'page_ocr',
                'score_vectoriel': 0.74, 'score_lexical': 0.75, 'score': 0.85,
                'texte': 'Conditions de paiement par virement bancaire a 30 jours.',
            },
        ]
        res_clause = rr.reranker_candidats(
            'Quelles sont les conditions de paiement par virement ?',
            candidats_clause,
            a_filtres_sql=True,
            factures_sql_ids={1},
            est_calcul=False,
            chemin_modele=self.model_path,
        )
        res_clause.sort(key=lambda c: c['score'], reverse=True)
        self.assertEqual(res_clause[0]['chunk_id'], 'f1_p1_fr_1')
        self.assertGreater(res_clause[0]['score_reranker'], res_clause[1]['score_reranker'])

        # 3. Question en arabe sur les articles -> detecte intention_article
        intentions_ar = rr.detecter_intentions_question('ما هي المواد والمنتجات في الفاتورة؟')
        self.assertEqual(intentions_ar['intention_article'], 1.0)


class RerankerRagWebTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.data = Path(self.tmp.name)
        self.base = self.data / 'document_ai.db'
        stockage.initialiser_base(self.base)
        stockage.enregistrer_facture({
            'numero_document': 'FACT-2025-100',
            'fournisseur': 'ATLAS Services',
            'client': 'Client Test',
            'date': '2025-10-10',
            'devise': 'MAD',
            'total_ttc': '2400.00',
            'lignes': [{'designation': 'Imprimante multifonction', 'quantite': '1', 'montant_ttc': '2400.00'}],
        }, self.base, traitement_id='9' * 32)
        for m in (
            patch.object(web, 'DATA', self.data),
            patch.object(socket, 'create_connection', side_effect=AssertionError('Reseau interdit')),
        ):
            m.start()
            self.addCleanup(m.stop)
        self.client = TestClient(web.app)
        self.addCleanup(self.client.close)
        self.headers = {'X-DocumentAI-Token': web.TOKEN}

    def test_endpoints_ml_rag_et_score_reranker(self):
        r_met = self.client.get('/api/ml/rag/metriques')
        self.assertEqual(r_met.status_code, 200)
        self.assertIn('random_forest', r_met.json()['comparaison_modeles'])

        self.assertEqual(self.client.post('/api/ml/rag/entrainer').status_code, 403)
        r_tr = self.client.post('/api/ml/rag/entrainer', headers=self.headers)
        self.assertEqual(r_tr.status_code, 200)
        self.assertTrue((self.data / 'modele_reranker_rf.joblib').is_file())
        self.assertTrue((self.data / 'modele_reranker_meta.json').is_file())

        with patch.object(rag_hybride, 'synchroniser_index', side_effect=ModuleNotFoundError("No module named 'faiss'")):
            res = rag_hybride.rechercher_hybride('Quel est le total TTC de ATLAS Services ?', self.base, self.data / 'rag_index')
        self.assertTrue(res['moteur_vectoriel']['reranker']['actif'])
        self.assertTrue(res['sources'])
        self.assertIsNotNone(res['sources'][0]['score_reranker'])


if __name__ == '__main__':
    unittest.main()
