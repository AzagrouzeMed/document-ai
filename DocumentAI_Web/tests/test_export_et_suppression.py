"""Tests unitaires pour les exports comptables (CSV/XLSX) et la suppression de factures."""
import io
import socket
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import app as web
import export_comptable
import stockage
from fastapi.testclient import TestClient


class ExportEtSuppressionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.data = Path(self.tmp.name)
        self.base = self.data / 'document_ai.db'
        stockage.initialiser_base(self.base)

        self.id1 = stockage.enregistrer_facture({
            'numero_document': 'FACT-2025-001',
            'type_document': 'facture',
            'fournisseur': 'SAFA Fournitures SARL',
            'ice_fournisseur': '001234567890123',
            'client': 'AMANA Services',
            'date': '2025-09-17',
            'devise': 'MAD',
            'total_ht': '1000.00',
            'montant_tva': '200.00',
            'total_ttc': '1200.00',
            'statut': 'a_verifier',
            'lignes': [{'designation': 'Imprimante laser', 'quantite': '1', 'prix_unitaire_ht': '1000.00', 'montant_ht': '1000.00', 'page': 1}],
        }, self.base, traitement_id='1' * 32)
        stockage.enregistrer_pages_document(
            self.id1,
            [dict(numero_page=1, langue='fr', texte_ocr='SAFA Fournitures 1200 MAD', source='ocr/page_1_fr.json')],
            self.base,
            traitement_id='1' * 32,
        )

        self.id2 = stockage.enregistrer_facture({
            'numero_document': 'FACT-2025-002',
            'type_document': 'facture',
            'fournisseur': 'صفاء للتوريدات',
            'client': 'شركة الريف',
            'date': '2025-11-20',
            'devise': 'MAD',
            'total_ht': '500.00',
            'montant_tva': '100.00',
            'total_ttc': '600.00',
            'statut': 'partiel',
            'lignes': [{'designation': 'ورق طباعة A4', 'quantite': '5', 'montant_ttc': '600.00', 'page': 1}],
        }, self.base, traitement_id='2' * 32)

        for m in (
            patch.object(web, 'DATA', self.data),
            patch.object(socket, 'create_connection', side_effect=AssertionError('Reseau interdit')),
        ):
            m.start()
            self.addCleanup(m.stop)

        self.client = TestClient(web.app)
        self.addCleanup(self.client.close)
        self.headers = {'X-DocumentAI-Token': web.TOKEN}

    def test_export_csv_utf8_bom_fr_ar_et_filtres(self):
        avant = self.base.read_bytes()
        r_all = self.client.get('/api/factures/export/csv')
        self.assertEqual(r_all.status_code, 200)
        self.assertTrue(r_all.content.startswith(b'\xef\xbb\xbf'))
        texte = r_all.content.decode('utf-8-sig')
        self.assertIn('SAFA Fournitures SARL', texte)
        self.assertIn('صفاء للتوريدات', texte)
        self.assertIn('1200.00', texte)
        self.assertEqual(self.base.read_bytes(), avant)

        r_filtre = self.client.get('/api/factures/export/csv', params={'fournisseur': 'SAFA'})
        self.assertEqual(r_filtre.status_code, 200)
        texte_f = r_filtre.content.decode('utf-8-sig')
        self.assertIn('FACT-2025-001', texte_f)
        self.assertNotIn('FACT-2025-002', texte_f)

        self.assertEqual(self.client.get('/api/factures/export/pdf').status_code, 422)

    def test_export_xlsx_multi_onglets_valide_fr_ar(self):
        r = self.client.get('/api/factures/export/xlsx')
        self.assertEqual(r.status_code, 200)
        self.assertIn('spreadsheetml', r.headers['content-type'])
        with zipfile.ZipFile(io.BytesIO(r.content), 'r') as zf:
            noms = set(zf.namelist())
            for attendu in (
                '[Content_Types].xml',
                'xl/workbook.xml',
                'xl/styles.xml',
                'xl/worksheets/sheet1.xml',
                'xl/worksheets/sheet2.xml',
                'xl/worksheets/sheet3.xml',
            ):
                self.assertIn(attendu, noms)
            s1 = zf.read('xl/worksheets/sheet1.xml').decode('utf-8')
            s2 = zf.read('xl/worksheets/sheet2.xml').decode('utf-8')
            s3 = zf.read('xl/worksheets/sheet3.xml').decode('utf-8')
            self.assertIn('SAFA Fournitures SARL', s1)
            self.assertIn('صفاء للتوريدات', s1)
            self.assertIn('Imprimante laser', s2)
            self.assertIn('ورق طباعة A4', s2)
            self.assertIn('1800.00', s3)  # Cumul 1200 + 600 MAD

    def test_suppression_facture_protegee_et_atomique(self):
        # DELETE refuse sans token CSRF
        self.assertEqual(self.client.delete(f'/api/factures/{self.id1}').status_code, 403)
        self.assertEqual(len(stockage.lister_factures(self.base)), 2)

        # Ajout d'une correction pour verifier la suppression en cascade propre
        stockage.corriger_champ(self.id1, 'client', 'AMANA Modifie', chemin_base=self.base)

        r_del = self.client.delete(f'/api/factures/{self.id1}', headers=self.headers)
        self.assertEqual(r_del.status_code, 200)
        self.assertEqual(r_del.json()['etat'], 'supprimee')
        self.assertIsNone(stockage.lire_facture(self.id1, self.base))
        self.assertEqual(stockage.lire_articles(self.id1, self.base), [])
        self.assertEqual(stockage.lire_validations(self.id1, self.base), [])
        # L'autre facture est intacte
        restantes = stockage.lister_factures(self.base)
        self.assertEqual(len(restantes), 1)
        self.assertEqual(restantes[0]['id'], self.id2)

        # Supprimer une facture deja supprimee -> 404
        self.assertEqual(self.client.delete(f'/api/factures/{self.id1}', headers=self.headers).status_code, 404)


if __name__ == '__main__':
    unittest.main()
