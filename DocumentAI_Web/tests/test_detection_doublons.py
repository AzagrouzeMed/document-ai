"""Tests unitaires et API pour la detection de doublons flous (RandomForest)."""
import json
import socket
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import app as web
from fastapi.testclient import TestClient
from moteur import detection_doublons as dd


class DetectionDoublonsModuleTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp_model_dir = tempfile.TemporaryDirectory()
        cls.model_path = Path(cls.tmp_model_dir.name) / 'modele_test.joblib'
        cls.metriques = dd.entrainer_et_sauvegarder(chemin_base=None, chemin_modele=cls.model_path, seed=42)

    @classmethod
    def tearDownClass(cls):
        cls.tmp_model_dir.cleanup()

    def test_metriques_cv_rf_surpasse_regle_exacte(self):
        comp = self.metriques['comparaison_modeles']
        self.assertIn('regle_sql_exacte', comp)
        self.assertIn('logistic_regression', comp)
        self.assertIn('random_forest', comp)
        # Le RandomForest doit nettement surpasser la regle SQL exacte en rappel et F1 sur bruit OCR.
        self.assertGreater(comp['random_forest']['recall'], comp['regle_sql_exacte']['recall'] + 0.30)
        self.assertGreater(comp['random_forest']['f1'], 0.90)
        self.assertGreater(comp['random_forest']['roc_auc'], 0.95)
        self.assertEqual(set(self.metriques['importances_variables']), set(dd.NOMS_FEATURES))

    def test_features_bilingues_fr_ar_et_bruit_ocr(self):
        a = {
            'numero_document': 'DEMO-2025-00029',
            'fournisseur': 'BAHJA Fournitures SARL / بهجة للتوريدات',
            'client': 'شركة الريف',
            'ice_fournisseur': '001523489000012',
            'date_facture': '2025-01-29',
            'devise': 'MAD',
            'total_ht': '336.69',
            'total_ttc': '404.03',
            'lignes': [{'designation': 'ورق طباعة A4'}],
        }
        b = {
            'numero_document': 'DEMO-2025-OOO29',  # Confusion OCR 0 -> O
            'fournisseur': 'بهجه للتوريدات',       # Variante arabe ة -> ه + troncature FR
            'client': 'شركه الريف',
            'ice_fournisseur': '001523489000013',  # 1 chiffre OCR different
            'date_facture': '2025-01-29',
            'devise': 'DH',
            'total_ht': '336.69',
            'total_ttc': '404.03',
            'lignes': [{'designation': 'ورق طباعة A4'}],
        }
        feats = dd.extraire_features_paire(a, b)
        self.assertGreaterEqual(feats['sim_numero'], 0.95)
        self.assertGreaterEqual(feats['sim_fournisseur'], 0.95)
        self.assertEqual(feats['match_ice'], 0.85)
        self.assertEqual(feats['match_devise'], 1.0)
        self.assertEqual(feats['prox_montant_ttc'], 1.0)

    def test_detection_doublon_bruite_et_rejet_faux_positifs(self):
        originale = {
            'id': 10,
            'numero_document': 'FA-2025-00104',
            'fournisseur': 'ATLAS Bureautique SARL',
            'client': 'Cabinet Bennani',
            'ice_fournisseur': '001523489000012',
            'date_facture': '2025-01-12',
            'devise': 'MAD',
            'total_ht': '4500.00',
            'total_ttc': '5400.00',
            'lignes': [{'designation': 'Ramettes papier A4 80g'}, {'designation': 'Cartouches toner HP'}],
        }
        doublon_ocr = {
            'id': 11,
            'numero_document': 'FA-2025-OO104',     # Erreur OCR 0 -> O (rate par SQL exact)
            'fournisseur': 'ATLAS Bureautique',    # Forme juridique manquante
            'client': 'Cabinet Bennani',
            'ice_fournisseur': None,               # ICE non extrait sur le 2e scan
            'date_facture': '2025-01-12',
            'devise': 'MAD',
            'total_ht': '4500.00',
            'total_ttc': '5400.00',
            'lignes': [{'designation': 'Ramettes papier A4 80g'}],
        }
        abonnement_mois_suivant = {
            'id': 12,
            'numero_document': 'FA-2025-00842',
            'fournisseur': 'ATLAS Bureautique SARL',
            'client': 'Cabinet Bennani',
            'ice_fournisseur': '001523489000012',
            'date_facture': '2025-03-15',          # +62 jours, autre numero
            'devise': 'MAD',
            'total_ht': '4500.00',
            'total_ttc': '5400.00',
            'lignes': [{'designation': 'Ramettes papier A4 80g'}, {'designation': 'Cartouches toner HP'}],
        }
        autre_facture_meme_jour = {
            'id': 13,
            'numero_document': 'FA-2025-00105',    # Numero consecutif le meme jour
            'fournisseur': 'ATLAS Bureautique SARL',
            'client': 'Cabinet Bennani',
            'ice_fournisseur': '001523489000012',
            'date_facture': '2025-01-12',
            'devise': 'MAD',
            'total_ht': '1250.00',
            'total_ttc': '1500.00',
            'lignes': [{'designation': 'Chaises visiteurs ergonomiques'}],
        }

        matches = dd.detecter_doublons_pour_facture(
            doublon_ocr,
            [originale, doublon_ocr, abonnement_mois_suivant, autre_facture_meme_jour],
            exclure_id=11,
            chemin_modele=self.model_path,
        )
        ids_detectes = [m['facture_id'] for m in matches]
        self.assertIn(10, ids_detectes)
        self.assertNotIn(11, ids_detectes)
        self.assertNotIn(12, ids_detectes)
        self.assertNotIn(13, ids_detectes)
        match_10 = next(m for m in matches if m['facture_id'] == 10)
        self.assertFalse(match_10['regle_exacte'])
        self.assertGreaterEqual(match_10['probabilite'], 0.75)
        self.assertTrue(match_10['raisons'])


class DetectionDoublonsWebTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.data = Path(self.tmp.name)
        self.base = self.data / 'document_ai.db'
        web.stockage.initialiser_base(self.base)
        self.id_ar = web.stockage.enregistrer_facture({
            'numero_document': 'DEMO-2025-00001',
            'fournisseur': 'صفاء للتوريدات',
            'client': 'الريف للخدمات',
            'date': '2025-11-20',
            'devise': 'MAD',
            'total_ht': '1143.91',
            'montant_tva': '228.78',
            'total_ttc': '1372.69',
            'statut': 'a_verifier',
            'lignes': [{'designation': 'لوازم مكتبية'}],
        }, self.base, traitement_id='1' * 32)
        self.id_ar_dup = web.stockage.enregistrer_facture({
            'numero_document': 'DEMO-2025-OOOO1',  # Bruit OCR 0 -> O
            'fournisseur': 'صفاء للتوريدات',
            'client': 'الريف للخدمات',
            'date': '2025-11-20',
            'devise': 'MAD',
            'total_ht': '1143.91',
            'montant_tva': '228.78',
            'total_ttc': '1372.69',
            'statut': 'a_verifier',
            'lignes': [{'designation': 'لوازم مكتبية'}],
        }, self.base, traitement_id='2' * 32)

        for mocker in (
            patch.object(web, 'DATA', self.data),
            patch.object(web, 'worker', side_effect=AssertionError('Extraction interdite')),
            patch.object(socket, 'create_connection', side_effect=AssertionError('Reseau interdit')),
        ):
            mocker.start()
            self.addCleanup(mocker.stop)

        self.client = TestClient(web.app)
        self.addCleanup(self.client.close)
        self.headers = {'X-DocumentAI-Token': web.TOKEN}

    def test_endpoints_doublons_et_metriques(self):
        avant_db = self.base.read_bytes()
        r_dup = self.client.get(f'/api/factures/{self.id_ar_dup}/doublons')
        self.assertEqual(r_dup.status_code, 200)
        payload = r_dup.json()
        self.assertTrue(payload['doublon_detecte'])
        self.assertEqual(payload['doublons'][0]['facture_id'], self.id_ar)
        self.assertEqual(self.base.read_bytes(), avant_db)  # Aucune ecriture sur GET

        self.assertEqual(self.client.get('/api/factures/9999/doublons').status_code, 404)

        r_met = self.client.get('/api/ml/doublons/metriques')
        self.assertEqual(r_met.status_code, 200)
        self.assertIn('random_forest', r_met.json()['comparaison_modeles'])

        # POST protege par token
        self.assertEqual(self.client.post('/api/ml/doublons/entrainer').status_code, 403)
        r_train = self.client.post('/api/ml/doublons/entrainer', headers=self.headers)
        self.assertEqual(r_train.status_code, 200)
        self.assertTrue((self.data / 'modele_doublons_rf.joblib').is_file())
        self.assertTrue((self.data / 'modele_doublons_meta.json').is_file())

    def test_resultat_traitement_inclut_doublons(self):
        job_id = '3' * 32
        run = self.data / job_id / 'resultats' / 'DOC-NEW'
        run.mkdir(parents=True)
        doc = {
            'document_id': 'DOC-NEW',
            'numero_document': 'DEMO-2025-00001',
            'fournisseur': 'صفاء للتوريدات',
            'client': 'الريف للخدمات',
            'date': '2025-11-20',
            'devise': 'MAD',
            'total_ht': 1143.91,
            'montant_tva': 228.78,
            'total_ttc': 1372.69,
            'statut': 'a_verifier',
            'lignes': [{'designation': 'لوازم مكتبية'}],
        }
        (run / 'document.json').write_text(json.dumps(doc, ensure_ascii=False), encoding='utf-8')
        (run / 'controles.json').write_text(json.dumps({'alertes': []}), encoding='utf-8')
        (self.data / job_id / 'statut.json').write_text(
            json.dumps({'id': job_id, 'etat': 'termine', 'nom_fichier': 'copie.pdf', 'run_path': 'resultats/DOC-NEW'}),
            encoding='utf-8',
        )
        res = self.client.get(f'/api/traitements/{job_id}/resultat')
        self.assertEqual(res.status_code, 200)
        body = res.json()
        self.assertTrue(body['doublons']['doublon_detecte'])
        self.assertGreaterEqual(body['doublons']['nombre_doublons'], 1)


if __name__ == '__main__':
    unittest.main()
