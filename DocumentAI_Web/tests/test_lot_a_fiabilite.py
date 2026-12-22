"""Tests unitaires du Lot A : controles comptables marocains, RAG FR/AR, cache FAISS, Ollama RAG, WAL et /api/health."""
import copy
import json
import socket
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import app as web
import rag_document
import rag_hybride
import stockage
from fastapi.testclient import TestClient
from moteur import extraction_gemini as gemini
from moteur.validation_donnees import controles_comptables_avances, valider_calculs


class LotAFiabiliteTests(unittest.TestCase):
    def test_controles_comptables_marocains_sans_mutation(self):
        doc_incoherent = {
            'devise': 'MAD',
            'date': '2025-11-20',
            'date_echeance': '2025-11-10',  # Anterieure a la date de facture
            'ice_fournisseur': '0012345',   # Pas 15 chiffres
            'total_ht': 1000.0,
            'taux_tva': 20.0,
            'montant_tva': 185.0,           # 18.5 % (hors bareme et != 200)
            'total_ttc': 1185.0,
            'lignes': [
                {'designation': 'A', 'montant_ht': 400.0},
                {'designation': 'B', 'montant_ht': 500.0},  # Somme 900 != 1000
            ],
        }
        avant = copy.deepcopy(doc_incoherent)
        res = controles_comptables_avances(doc_incoherent)
        self.assertEqual(doc_incoherent, avant)
        codes = {c['code']: c['etat'] for c in res['controles']}
        self.assertEqual(codes['SOMME_LIGNES_HT'], 'a_verifier')
        self.assertEqual(codes['COHERENCE_TAUX_TVA'], 'a_verifier')
        self.assertEqual(codes['BAREME_TVA_MAROC'], 'a_verifier')
        self.assertEqual(codes['COHERENCE_DATES'], 'a_verifier')
        self.assertEqual(codes['FORMAT_ICE_FOURNISSEUR'], 'a_verifier')
        self.assertGreaterEqual(len(res['alertes']), 5)

        doc_coherent = {
            'devise': 'MAD',
            'date': '2025-11-20',
            'date_echeance': '2025-12-20',
            'ice_fournisseur': '001234567890123',
            'total_ht': 1000.0,
            'taux_tva': 20.0,
            'montant_tva': 200.0,
            'total_ttc': 1200.0,
            'lignes': [
                {'designation': 'A', 'montant_ht': 400.0},
                {'designation': 'B', 'montant_ht': 600.0},
            ],
        }
        res_ok = controles_comptables_avances(doc_coherent)
        self.assertEqual(res_ok['alertes'], [])
        self.assertTrue(all(c['etat'] == 'coherent' for c in res_ok['controles']))
        # Contrat historique de valider_calculs preserve
        self.assertEqual(valider_calculs(doc_coherent)[-1]['code'], 'TOTAL_HT_TVA_TTC')

    def test_rag_document_bilingue_arabe(self):
        passages = [{'id': 'E1', 'passage': 'شروط الدفع : تحويل بنكي خلال 30 يوما'}]
        rep_vide = {'candidates': [{'finishReason': 'STOP', 'content': {'parts': [{'text': json.dumps({'reponse': 'غير متوفر', 'references': []})}]}}]}
        with (
            patch.object(gemini, 'configuration', return_value=('k', 'm')),
            patch.object(gemini, 'request_json', return_value=rep_vide),
        ):
            r = rag_document.generer('ما هي شروط الدفع في هذه الفاتورة؟', passages)
        self.assertEqual(r['references'], [])
        self.assertIn('المعلومة المطلوبة غير متوفرة', r['reponse'])

    def test_sqlite_wal_et_repli_ollama_rag_et_health(self):
        with tempfile.TemporaryDirectory() as tmp:
            data = Path(tmp)
            base = data / 'document_ai.db'
            index_dir = data / 'rag_index'
            stockage.initialiser_base(base)

            # Verifie WAL mode et busy_timeout
            conn = stockage.ouvrir_connexion(base)
            try:
                mode = conn.execute('PRAGMA journal_mode').fetchone()[0]
                timeout = conn.execute('PRAGMA busy_timeout').fetchone()[0]
            finally:
                conn.close()
            self.assertEqual(mode.lower(), 'wal')
            self.assertEqual(timeout, 5000)

            stockage.enregistrer_facture({
                'numero_document': 'FACT-WAL-01',
                'fournisseur': 'SAFA Fournitures',
                'date': '2025-10-01',
                'devise': 'MAD',
                'total_ttc': '1200.00',
                'lignes': [{'designation': 'Papier A4', 'quantite': '10', 'montant_ttc': '1200.00'}],
            }, base, traitement_id='7' * 32)

            # Repli Ollama RAG quand Gemini echoue
            with (
                patch.object(rag_hybride, 'synchroniser_index', side_effect=ModuleNotFoundError('faiss')),
                patch.object(gemini, 'configuration', return_value=('k', 'm')),
                patch.object(gemini, 'request_json', side_effect=RuntimeError('Gemini HTTP 503 : indisponible')),
                patch.object(rag_hybride, '_generer_rag_ollama', return_value={
                    'reponse': 'Le total TTC est de 1200.00 MAD selon S1.',
                    'references': ['S1'],
                }),
            ):
                rep = rag_hybride.poser_question_hybride(
                    'Quel est le total TTC de SAFA ?', base, index_dir, utiliser_llm=True
                )
            self.assertEqual(rep['etat'], 'reponse_ollama')
            self.assertEqual(rep['references'], ['S1'])
            self.assertIn('1200.00', rep['reponse'])

            # Endpoint /api/health en lecture seule sans reseau
            with (
                patch.object(web, 'DATA', data),
                patch.object(socket, 'create_connection', side_effect=AssertionError('Reseau interdit')),
            ):
                client = TestClient(web.app)
                try:
                    h = client.get('/api/health')
                    self.assertEqual(h.status_code, 200)
                    body = h.json()
                    self.assertEqual(body['statut'], 'ok')
                    self.assertTrue(body['sqlite']['disponible'])
                    self.assertEqual(body['sqlite']['nombre_factures'], 1)
                    self.assertTrue(body['ml_doublons']['disponible'])
                    self.assertTrue(body['ml_reranker_rag']['disponible'])
                finally:
                    client.close()


if __name__ == '__main__':
    unittest.main()
