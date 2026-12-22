"""Tests unitaires du Lot B : Dashboard analytique et Bounding Boxes OCR interactives."""
import io
import json
import socket
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import app as web
import stockage
from fastapi.testclient import TestClient


class LotBDashboardEtOcrTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.data = Path(self.tmp.name)
        self.base = self.data / 'document_ai.db'
        stockage.initialiser_base(self.base)

        self.id1 = stockage.enregistrer_facture({
            'numero_document': 'FACT-2025-001',
            'type_document': 'facture',
            'fournisseur': 'SAFA Fournitures',
            'client': 'Client A',
            'date': '2025-09-10',
            'date_echeance': '2025-10-10',
            'devise': 'MAD',
            'total_ht': '1000.00',
            'montant_tva': '200.00',
            'total_ttc': '1200.00',
            'statut': 'a_verifier',
            'lignes': [{'designation': 'Papier A4'}],
        }, self.base, traitement_id='1' * 32)
        self.id2 = stockage.enregistrer_facture({
            'numero_document': 'FACT-2025-001',  # Doublon volontaire
            'type_document': 'facture',
            'fournisseur': 'SAFA Fournitures',
            'client': 'Client A',
            'date': '2025-09-10',
            'devise': 'MAD',
            'total_ht': '1000.00',
            'montant_tva': '200.00',
            'total_ttc': '1200.00',
            'statut': 'a_verifier',
            'lignes': [{'designation': 'Papier A4'}],
        }, self.base, traitement_id='2' * 32)
        self.id3 = stockage.enregistrer_facture({
            'numero_document': 'FACT-2025-099',
            'type_document': 'devis',
            'fournisseur': 'شركة النور',
            'client': 'الزبون ب',
            'date': '2025-11-05',
            'date_echeance': '2099-12-31',
            'devise': 'MAD',
            'total_ht': '500.00',
            'montant_tva': '100.00',
            'total_ttc': '600.00',
            'statut': 'partiel',
            'lignes': [{'designation': 'طابعة'}, {'designation': 'ورق'}],
        }, self.base, traitement_id='3' * 32)

        # Job termine avec image PNG + archive OCR + preuves.json
        self.job_id = 'a' * 32
        job_dir = self.data / self.job_id
        run_dir = job_dir / 'resultats' / 'DOC-OCR-BOX'
        (run_dir / 'ocr').mkdir(parents=True)
        img = Image.new('RGB', (1000, 1400), color=(255, 255, 255))
        img.save(job_dir / 'source.png', format='PNG')
        (job_dir / 'statut.json').write_text(json.dumps({
            'id': self.job_id, 'etat': 'termine', 'nom_fichier': 'facture.png',
            'source': 'source.png', 'run_path': 'resultats/DOC-OCR-BOX',
        }), encoding='utf-8')
        (run_dir / 'document.json').write_text(json.dumps({
            'document_id': 'DOC-OCR-BOX', 'fournisseur': 'SAFA Fournitures',
            'numero_document': 'FACT-2025-001', 'total_ttc': 1200.0, 'devise': 'MAD',
            'statut': 'a_verifier', 'lignes': [],
        }), encoding='utf-8')
        (run_dir / 'controles.json').write_text(json.dumps({'alertes': []}), encoding='utf-8')
        (run_dir / 'preuves.json').write_text(json.dumps({
            'page_1': {'fournisseur': {'blocs_ocr_correspondance_textuelle': [1]}}
        }), encoding='utf-8')
        (run_dir / 'ocr' / 'page_1_fr.json').write_text(json.dumps({
            'rec_texts': ['SAFA Fournitures', 'FACT-2025-001', 'Total TTC : 1200.00 MAD'],
            'rec_boxes': [[100, 140, 400, 210], [600, 140, 900, 210], [500, 1120, 900, 1190]],
            'rec_scores': [0.99, 0.97, 0.96],
            'page_index': 0,
        }), encoding='utf-8')

        for m in (
            patch.object(web, 'DATA', self.data),
            patch.object(socket, 'create_connection', side_effect=AssertionError('Reseau interdit')),
        ):
            m.start()
            self.addCleanup(m.stop)

        self.client = TestClient(web.app)
        self.addCleanup(self.client.close)

    def test_dashboard_analytique_complet_et_lecture_seule(self):
        avant = self.base.read_bytes()
        r = self.client.get('/api/dashboard')
        self.assertEqual(r.status_code, 200)
        body = r.json()
        self.assertEqual(body['resume']['nombre_factures'], 3)
        self.assertEqual(body['resume']['nombre_lignes'], 4)
        self.assertGreaterEqual(body['resume']['nombre_doublons_detectes'], 1)
        self.assertEqual(body['par_devise']['MAD']['total_ttc'], '3000.00')
        self.assertEqual([m['mois'] for m in body['par_mois']], ['2025-09', '2025-11'])
        self.assertEqual(body['top_fournisseurs'][0]['fournisseur'], 'SAFA Fournitures')
        self.assertEqual(len(body['echeances']), 2)
        self.assertTrue(body['echeances'][0]['en_retard'])
        self.assertFalse(body['echeances'][1]['en_retard'])
        self.assertEqual(body['sante']['statut'], 'ok')
        self.assertEqual(self.base.read_bytes(), avant)

    def test_ocr_blocs_normalises_et_image_page(self):
        r_blocs = self.client.get(f'/api/traitements/{self.job_id}/ocr-blocs')
        self.assertEqual(r_blocs.status_code, 200)
        data = r_blocs.json()
        self.assertEqual(data['nombre_pages'], 1)
        page = data['pages'][0]
        self.assertEqual(len(page['blocs']), 3)
        # Bloc 1 : x=[100..400]/1000 = [0.1..0.4], y=[140..210]/1400 = [0.1..0.15]
        self.assertEqual(page['blocs'][0]['bbox_rel'], [0.1, 0.1, 0.4, 0.15])
        self.assertIn('fournisseur', page['blocs'][0]['champs'])
        self.assertIn('numero_document', page['blocs'][1]['champs'])
        self.assertIn('total_ttc', page['blocs'][2]['champs'])

        r_img = self.client.get(f'/api/traitements/{self.job_id}/page/1/image')
        self.assertEqual(r_img.status_code, 200)
        self.assertEqual(r_img.headers['content-type'], 'image/png')
        with Image.open(io.BytesIO(r_img.content)) as im:
            self.assertEqual(im.size, (1000, 1400))

        self.assertEqual(self.client.get(f'/api/traitements/{self.job_id}/page/9/image').status_code, 404)


if __name__ == '__main__':
    unittest.main()
