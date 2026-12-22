"""Tests unitaires pour la conversation RAG multi-tours et les preuves visuelles (cadre rouge)."""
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
import rag_hybride
import stockage
from fastapi.testclient import TestClient


class ChatEtPreuveVisuelleTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.data = Path(self.tmp.name)
        self.base = self.data / 'document_ai.db'
        stockage.initialiser_base(self.base)

        self.job_id = 'b' * 32
        job_dir = self.data / self.job_id
        run_dir = job_dir / 'resultats' / 'DOC-PROOF-29'
        (run_dir / 'ocr').mkdir(parents=True)
        Image.new('RGB', (1000, 1500), color=(255, 255, 255)).save(job_dir / 'source.png', format='PNG')
        (job_dir / 'statut.json').write_text(json.dumps({
            'id': self.job_id, 'etat': 'termine', 'nom_fichier': 'demo_29.png',
            'source': 'source.png', 'run_path': 'resultats/DOC-PROOF-29',
        }), encoding='utf-8')
        (run_dir / 'ocr' / 'page_1_fr.json').write_text(json.dumps({
            'rec_texts': [
                'DEMO-2025-00029',
                'BAHJA Fournitures SARL',
                'Chèque',
                'Conditions : 45 jours',
                'Livraison : 2025-01-27',
                'Total TTC 404,03',
                'DONNÉES FICTIVES · SPECIMEN',
            ],
            'rec_boxes': [
                [100, 100, 400, 150],
                [100, 180, 500, 230],
                [120, 900, 280, 950],
                [120, 970, 450, 1020],
                [120, 1040, 480, 1090],
                [600, 1120, 900, 1180],
                [100, 1400, 800, 1460],
            ],
            'page_index': 0,
        }), encoding='utf-8')

        self.fid = stockage.enregistrer_facture({
            'document_id': 'DOC-PROOF-29',
            'numero_document': 'DEMO-2025-00029',
            'fournisseur': 'BAHJA Fournitures SARL',
            'client': 'SAFA Services SARL',
            'date': '2025-01-29',
            'devise': 'MAD',
            'total_ht': '336.69',
            'montant_tva': '67.34',
            'total_ttc': '404.03',
            'statut': 'a_verifier',
            'lignes': [{'designation': 'Ramette papier A4', 'quantite': '1', 'montant_ht': '50.57', 'page': 1}],
        }, self.base, traitement_id=self.job_id)
        stockage.enregistrer_pages_document(
            self.fid,
            [dict(numero_page=1, langue='fr', texte_ocr='DEMO-2025-00029 Chèque Conditions 45 jours Livraison 2025-01-27', source='ocr/page_1_fr.json')],
            self.base,
            traitement_id=self.job_id,
        )

        # Seconde facture pour verifier l'heritage du contexte multi-tours
        self.fid2 = stockage.enregistrer_facture({
            'numero_document': 'DEMO-2025-00099',
            'fournisseur': 'AUTRE SOCIETE',
            'date': '2025-05-01',
            'devise': 'MAD',
            'total_ttc': '9999.00',
            'lignes': [{'designation': 'Serveur'}],
        }, self.base, traitement_id='c' * 32)

        for m in (
            patch.object(web, 'DATA', self.data),
            patch.object(socket, 'create_connection', side_effect=AssertionError('Reseau interdit')),
        ):
            m.start()
            self.addCleanup(m.stop)

        self.client = TestClient(web.app)
        self.addCleanup(self.client.close)
        self.headers = {'X-DocumentAI-Token': web.TOKEN}

    def test_preuve_visuelle_cadres_rouges_et_image_facture(self):
        r_img = self.client.get(f'/api/factures/{self.fid}/page/1/image')
        self.assertEqual(r_img.status_code, 200)
        self.assertEqual(r_img.headers['content-type'], 'image/png')
        with Image.open(io.BytesIO(r_img.content)) as im:
            self.assertEqual(im.size, (1000, 1500))

        r_pv = self.client.get(
            f'/api/factures/{self.fid}/preuve-visuelle',
            params={
                'page': 1,
                'question': 'Quelles sont les conditions de paiement et livraison ?',
                'reponse': 'Mode de règlement : Chèque, 45 jours, livraison le 27/01/2025.',
            },
        )
        self.assertEqual(r_pv.status_code, 200)
        pv = r_pv.json()
        self.assertTrue(pv['disponible'])
        self.assertEqual(pv['image_url'], f'/api/factures/{self.fid}/page/1/image')
        textes = ' | '.join(b['texte'] for b in pv['boites_rouges'])
        self.assertIn('Chèque', textes)
        self.assertIn('45 jours', textes)
        self.assertIn('2025-01-27', textes)
        self.assertNotIn('SPECIMEN', textes)

    def test_conversation_multi_tours_et_preuves_visuelles_dans_rag(self):
        historique = [
            {'role': 'user', 'texte': 'Parle-moi de la facture DEMO-2025-00029'},
            {'role': 'assistant', 'texte': 'Facture DEMO-2025-00029 de BAHJA.', 'numero_document': 'DEMO-2025-00029', 'fournisseur': 'BAHJA Fournitures SARL'},
        ]
        with patch.object(rag_hybride, 'synchroniser_index', side_effect=ModuleNotFoundError('faiss')):
            r = self.client.post(
                '/api/rag/question',
                headers=self.headers,
                json={
                    'question': 'Et quelles sont les conditions de paiement sur cette facture ?',
                    'utiliser_llm': False,
                    'historique': historique,
                },
            )
        self.assertEqual(r.status_code, 200)
        body = r.json()
        # Le contexte DEMO-2025-00029 a ete herite automatiquement (1 seule facture au lieu de 2)
        self.assertEqual(body['filtres_appliques'].get('numero_document'), 'DEMO-2025-00029')
        self.assertEqual(body['calculs']['nombre_factures'], 1)
        self.assertEqual(body['calculs']['par_devise']['MAD']['total_ttc'], '404.03')
        # Preuve visuelle automatiquement jointe avec cadres rouges
        self.assertTrue(body['preuves_visuelles'])
        self.assertEqual(body['preuves_visuelles'][0]['facture_id'], self.fid)
        self.assertTrue(body['preuves_visuelles'][0]['boites_rouges'])

    def test_salutations_repondent_sans_recherche_ni_extraits(self):
        with patch.object(rag_hybride, 'rechercher_hybride', side_effect=AssertionError('Recherche interdite sur salutation')):
            for msg, langue_att in (('bonjours', 'fr'), ('السلام عليكم', 'ar'), ('merci beaucoup', 'fr')):
                r = self.client.post(
                    '/api/rag/question',
                    headers=self.headers,
                    json={'question': msg},
                )
                self.assertEqual(r.status_code, 200)
                body = r.json()
                self.assertEqual(body['etat'], 'conversation')
                self.assertEqual(body['langue_question'], langue_att)
                self.assertEqual(body['sources'], [])
                self.assertEqual(body['preuves_visuelles'], [])
                self.assertTrue(body['reponse'])

        # En revanche "Bonjour, quel est le total TTC ?" doit bien declencher la recherche RAG !
        with patch.object(rag_hybride, 'synchroniser_index', side_effect=ModuleNotFoundError('faiss')):
            r_mixte = self.client.post(
                '/api/rag/question',
                headers=self.headers,
                json={'question': 'Bonjour, quel est le total TTC ?', 'utiliser_llm': False},
            )
        self.assertEqual(r_mixte.status_code, 200)
        self.assertNotEqual(r_mixte.json()['etat'], 'conversation')
        self.assertGreater(r_mixte.json()['calculs']['nombre_factures'], 0)

    def test_tolerance_fautes_orthographe_rag(self):
        # 1. Salutations avec fautes de frappe (binjours, bnjour, mercc)
        with patch.object(rag_hybride, 'rechercher_hybride', side_effect=AssertionError('Recherche interdite')):
            for msg in ('binjours', 'bnjour', 'mercc', 'مرحباا'):
                r = self.client.post('/api/rag/question', headers=self.headers, json={'question': msg})
                self.assertEqual(r.status_code, 200)
                self.assertEqual(r.json()['etat'], 'conversation')

        # 2. Faute sur le fournisseur ("Bhaja" -> "BAHJA Fournitures SARL") et numero ("DEMO-2025-0029")
        factures = [
            {'numero_document': 'DEMO-2025-00029', 'fournisseur': 'BAHJA Fournitures SARL', 'client': 'SAFA Services'},
            {'numero_document': 'DEMO-2025-00008', 'fournisseur': 'الريف للتوريدات', 'client': 'صفاء للخدمات'},
        ]
        f_fourn = rag_hybride._extraire_filtres_question('Quel est le total TTC de Bhaja ?', factures)
        self.assertEqual(f_fourn['filtres'].get('fournisseur'), 'BAHJA Fournitures SARL')

        f_num = rag_hybride._extraire_filtres_question('Conditions de paiment sur DEMO-2025-0029', factures)
        self.assertEqual(f_num['filtres'].get('numero_document'), 'DEMO-2025-00029')

        # Un numero inexistant (DEMO-2025-00077) ne doit PAS se rabattre sur DEMO-2025-00008
        f_inexistant = rag_hybride._extraire_filtres_question('Total DEMO-2025-00077', factures)
        self.assertNotIn('numero_document', f_inexistant['filtres'])

        # 3. Score lexical tolerant aux fautes ("condtions de paiment" vs "Conditions de paiement")
        sc = rag_hybride._score_lexical('condtions de paiment', 'Conditions de paiement : 45 jours')
        self.assertGreaterEqual(sc, 0.55)


if __name__ == '__main__':
    unittest.main()
