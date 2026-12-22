"""Tests unitaires pour le cockpit decisionnel du tableau de bord et le workflow de reglement."""
import socket
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import app as web
import stockage
from fastapi.testclient import TestClient


class DashboardDecisionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.data = Path(self.tmp.name)
        self.base = self.data / 'document_ai.db'
        stockage.initialiser_base(self.base)

        self.id1 = stockage.enregistrer_facture({
            'numero_document': 'DEC-001',
            'fournisseur': 'NOUR Fournitures',
            'date': '2025-09-01',
            'date_echeance': '2025-10-01',
            'devise': 'MAD',
            'total_ttc': '1000.00',
            'statut': 'a_verifier',
            'lignes': [{'designation': 'Article 1'}],
        }, self.base, traitement_id='1' * 32)
        self.id2 = stockage.enregistrer_facture({
            'numero_document': 'DEC-002',
            'fournisseur': 'NOUR Fournitures',
            'date': '2025-10-01',
            'date_echeance': '2099-12-31',
            'devise': 'MAD',
            'total_ttc': '2000.00',
            'statut': 'a_verifier',
            'lignes': [{'designation': 'Article 2'}],
        }, self.base, traitement_id='2' * 32)
        self.id3 = stockage.enregistrer_facture({
            'numero_document': 'DEC-003',
            'fournisseur': 'BAHJA SARL',
            'date': '2025-11-01',
            'devise': 'MAD',
            'total_ttc': '500.00',
            'statut': 'partiel',
            'lignes': [{'designation': 'Article 3'}],
        }, self.base, traitement_id='3' * 32)

        for m in (
            patch.object(web, 'DATA', self.data),
            patch.object(socket, 'create_connection', side_effect=AssertionError('Reseau interdit')),
        ):
            m.start()
            self.addCleanup(m.stop)

        self.client = TestClient(web.app)
        self.addCleanup(self.client.close)
        self.headers = {'X-DocumentAI-Token': web.TOKEN}

    def test_workflow_confirmation_reglement_litige_et_dashboard_decision(self):
        # 1. Protection CSRF sur POST /workflow
        self.assertEqual(
            self.client.post(f'/api/factures/{self.id1}/workflow', json={'etat_paiement': 'reglee'}).status_code,
            403,
        )
        # Valeur invalide -> 422
        self.assertEqual(
            self.client.post(f'/api/factures/{self.id1}/workflow', headers=self.headers, json={'etat_paiement': 'inconnu'}).status_code,
            422,
        )

        # 2. Transitions metier : id1 -> reglee, id2 -> confirmee, id3 -> litige
        r1 = self.client.post(
            f'/api/factures/{self.id1}/workflow',
            headers=self.headers,
            json={'etat_paiement': 'reglee', 'date_reglement': '2025-10-05'},
        )
        self.assertEqual(r1.status_code, 200)
        self.assertEqual(r1.json()['etat_paiement'], 'reglee')
        self.assertEqual(r1.json()['date_reglement'], '2025-10-05')

        r2 = self.client.post(
            f'/api/factures/{self.id2}/workflow',
            headers=self.headers,
            json={'etat_paiement': 'confirmee'},
        )
        self.assertEqual(r2.status_code, 200)

        r3 = self.client.post(
            f'/api/factures/{self.id3}/workflow',
            headers=self.headers,
            json={'etat_paiement': 'litige'},
        )
        self.assertEqual(r3.status_code, 200)

        # Le statut technique d'extraction reste intact, et la decision est tracee dans validations
        f1 = stockage.lire_facture(self.id1, self.base)
        self.assertEqual(f1['statut'], 'a_verifier')
        self.assertEqual(f1['etat_paiement'], 'reglee')
        hist = stockage.lire_validations(self.id1, self.base)
        self.assertEqual(hist[-1]['champ'], 'etat_paiement')
        self.assertEqual(hist[-1]['action'], 'confirmation')

        # 3. Verification du cockpit decisionnel /api/dashboard
        dash = self.client.get('/api/dashboard').json()
        sd = dash['suivi_decision']
        self.assertEqual(sd['compteurs'], {'a_confirmer': 0, 'confirmee': 1, 'reglee': 1, 'litige': 1})
        self.assertEqual(sd['taux_reglement_pct'], 33.3)
        self.assertEqual(sd['taux_confirmation_pct'], 66.7)
        mad = sd['montants_par_etat']['MAD']
        self.assertEqual(mad['reglee'], '1000.00')
        self.assertEqual(mad['confirmee'], '2000.00')
        self.assertEqual(mad['litige'], '500.00')
        self.assertEqual(mad['total_a_decaisser'], '2000.00')
        # La facture id1 etant reglee, son echeance passee ne doit plus etre en retard !
        ech_id1 = next(e for e in dash['echeances'] if e['facture_id'] == self.id1)
        self.assertFalse(ech_id1['en_retard'])
        # Concentration fournisseur NOUR (3000 / 3500 = 85.7 %) dans top_fournisseurs et recommandations
        self.assertGreater(dash['top_fournisseurs'][0]['part_pct'], 80.0)
        self.assertTrue(any('Concentration fournisseur' in rec['titre'] for rec in sd['recommandations']))


if __name__ == '__main__':
    unittest.main()
