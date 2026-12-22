"""Serveur local Document AI. Lancement : python lancer_web.py"""
import importlib
import json
import math
import os
import re
import secrets
import sqlite3
import subprocess
import sys
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from datetime import date, datetime, timezone
from pathlib import Path

from fastapi import FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, Response
from fastapi.staticfiles import StaticFiles
from starlette.concurrency import run_in_threadpool
from starlette.middleware.trustedhost import TrustedHostMiddleware
from rapport_pdf import export_pdf
import export_comptable
import stockage
import rag_document
import rag_hybride
from moteur import base_sql, detection_doublons, index_vectoriel, reranker_rag
from moteur.extraction_gemini import _charger_env, ollama_disponible, ollama_modele
from moteur.validation_donnees import controles_comptables_avances, valider_calculs

_charger_env()

ROOT=Path(__file__).resolve().parent
DATA=Path(os.environ.get('DOCUMENTAI_DATA_DIR',str(ROOT/'data'))).resolve()
MAX_BYTES=25*1024*1024
TOKEN=secrets.token_urlsafe(32)
POOL=ThreadPoolExecutor(max_workers=1,thread_name_prefix='documentai')
SLOTS=threading.BoundedSemaphore(5)
ALLOWED={'.pdf','.png','.jpg','.jpeg','.webp','.bmp','.tif','.tiff'}
ARTIFACTS={'json':'document.json','pdf':'rapport.pdf','controles':'controles.json',
           'preuves':'preuves.json','texte':'texte_ocr.txt'}
@asynccontextmanager
async def lifespan(_app):
    _charger_env()
    DATA.mkdir(parents=True,exist_ok=True)
    for p in DATA.iterdir():
        if p.is_dir() and (p/'statut.json').exists():
            try:
                if load(p/'statut.json').get('etat') in ['attente','analyse','export']:
                    write_status(p,etat='echec',message='Ce traitement a été interrompu par un arrêt du serveur. Relancez-le avec le document original.')
            except (OSError,ValueError):pass
    yield


def gemini_config():
    key=os.environ.get('GEMINI_API_KEY','').strip()
    model=(os.environ.get('GEMINI_MODEL','').strip() or ('gemini-3.5-flash' if key else '')).removeprefix('models/')
    return bool(key and model),model


def rag_index_dir():
    return DATA/'rag_index'


def modele_doublons_path():
    return DATA/'modele_doublons_rf.joblib'


def modele_reranker_path():
    return DATA/'modele_reranker_rf.joblib'

app=FastAPI(title='Document AI local',docs_url=None,redoc_url=None,lifespan=lifespan)
_extra_hosts=[h.strip() for h in os.environ.get('DOCUMENTAI_ALLOWED_HOSTS','').split(',') if h.strip()]
app.add_middleware(TrustedHostMiddleware,allowed_hosts=['*'] if os.environ.get('DOCUMENTAI_PREVIEW')=='1' else ['127.0.0.1','localhost','testserver','host.docker.internal',*_extra_hosts])
app.mount('/static',StaticFiles(directory=ROOT/'static'),name='static')

# Instrumentation Prometheus (/metrics) et compteurs metier MLOps
try:
    from prometheus_client import Counter as _PromCounter
    from prometheus_fastapi_instrumentator import Instrumentator as _PromInstrumentator

    _PromInstrumentator().instrument(app).expose(app,endpoint='/metrics',include_in_schema=False)
    PROM_DOUBLONS=_PromCounter(
        'documentai_doublons_predictions_total',
        'Nombre de predictions RandomForest de detection de doublons',
        ['resultat'],
    )
    PROM_RAG_QUESTIONS=_PromCounter(
        'documentai_rag_questions_total',
        'Nombre de questions traitees par le RAG hybride',
        ['langue','etat'],
    )
    PROM_WORKFLOW=_PromCounter(
        'documentai_workflow_transitions_total',
        'Nombre de transitions de statut metier des factures',
        ['etat'],
    )
except ImportError:
    PROM_DOUBLONS=None
    PROM_RAG_QUESTIONS=None
    PROM_WORKFLOW=None


def now():return datetime.now(timezone.utc).isoformat()


def folder(job_id):
    if not re.fullmatch(r'[a-f0-9]{32}',job_id):raise HTTPException(404,'Traitement introuvable.')
    p=DATA/job_id
    if not (p/'statut.json').is_file():raise HTTPException(404,'Traitement introuvable.')
    return p


def load(path):return json.loads(path.read_text(encoding='utf-8'))


def write_status(p,**changes):
    path=p/'statut.json';value=load(path) if path.exists() else {}
    value.update(changes,updated_at=now());temp=p/'statut.tmp'
    temp.write_text(json.dumps(value,ensure_ascii=False,indent=2),encoding='utf-8');temp.replace(path)
    return value


def public_status(p):
    value=load(p/'statut.json');value.pop('run_path',None)
    return value


def result_folder(p):
    value=load(p/'statut.json')
    if value.get('etat')!='termine':raise HTTPException(409,'Le résultat est encore indisponible.')
    run=p/value['run_path']
    if not run.resolve().is_relative_to(p.resolve()):raise HTTPException(404,'Résultat invalide.')
    return run


def build_command(p,source,lang,sans_llm):
    cmd=[sys.executable,str(ROOT/'traitement_document.py'),'--input',str(source),
         '--output',str(p/'resultats'),'--lang',lang]
    if sans_llm:cmd.append('--sans-llm')
    return cmd


def lire_archives_ocr(run):
    """Lit exclusivement les archives FR/AR du resultat courant, sans OCR."""
    pages=[]
    for chemin in sorted((run/'ocr').glob('page_*.json')):
        match=re.fullmatch(r'page_([1-9][0-9]*)_(fr|ar)\.json',chemin.name)
        if not match:continue
        if not chemin.resolve().is_relative_to(run.resolve()):
            raise ValueError('Archive OCR hors du resultat courant.')
        numero=int(match[1]);langue=match[2]
        brut=json.loads(chemin.read_text(encoding='utf-8-sig'))
        if not isinstance(brut,dict):raise ValueError('Archive OCR invalide.')
        brut=brut.get('res',brut)
        if not isinstance(brut,dict):raise ValueError('Lecture OCR invalide.')
        textes=brut.get('rec_texts')
        if not isinstance(textes,list) or any(not isinstance(texte,str) for texte in textes):
            raise ValueError('Texte OCR invalide.')
        if 'page_index' in brut and (type(brut['page_index']) is not int or brut['page_index']!=numero-1):
            raise ValueError('Numero de page OCR incoherent.')
        pages.append(dict(numero_page=numero,langue=langue,texte_ocr='\n'.join(textes),source=f'ocr/{chemin.name}'))
    return pages


def sauvegarder_textes_ocr(p,facture_id,run):
    try:
        pages=lire_archives_ocr(run)
        if not pages:return dict(etat='absent',message='Aucun texte OCR enregistré')
        nombre=stockage.enregistrer_pages_document(facture_id,pages,DATA/'document_ai.db',traitement_id=p.name)
        return dict(etat='enregistre',nombre_lectures=nombre,message='Lectures OCR enregistrées.')
    except Exception as exc:
        # L'archivage OCR ne doit pas annuler la facture ni masquer l'extraction.
        try:(p/'stockage_ocr_erreur.log').write_text(f'{type(exc).__name__}: {exc}',encoding='utf-8')
        except OSError:pass
        return dict(etat='echec',message="La facture est enregistrée, mais ses textes OCR n'ont pas pu être sauvegardés. Les archives sont conservées.")


def sauvegarder_resultat(p,source,json_brut,*,run=None):
    """Sauvegarde independante du PDF ; retourne un diagnostic pour statut.json."""
    try:
        chemin_base=DATA/'document_ai.db'
        # Initialisation reexecutable et connexion locale a chaque operation.
        stockage.initialiser_base(chemin_base)
        facture_id=stockage.enregistrer_facture(json_brut,chemin_base,
            traitement_id=p.name,chemin_original=str(source.resolve()))
        if run is None:
            document_id=json.loads(json_brut).get('document_id')
            if isinstance(document_id,str) and re.fullmatch(r'DOC-[A-Za-z0-9_-]+',document_id):
                run=p/'resultats'/document_id
        textes_ocr=sauvegarder_textes_ocr(p,facture_id,run) if run is not None else dict(etat='absent',message='Aucun texte OCR enregistré')
        if rag_hybride._EMBEDDER is not None:
            try:rag_hybride.synchroniser_index(chemin_base,rag_index_dir())
            except Exception:pass
        nom_source=source.name
        try:
            if (p/'statut.json').is_file():
                nom_source=load(p/'statut.json').get('nom_fichier') or source.name
        except (OSError,ValueError):pass
        doc_dict=json.loads(json_brut)
        base_sql_info=dict(etat='echec',facture_id=None)
        try:
            sql_id=base_sql.enregistrer_facture(doc_dict,source_fichier=nom_source,json_complet=json_brut,chemin_base=DATA/'factures.db')
            base_sql_info=dict(etat='enregistre',facture_id=sql_id)
        except Exception as exc:
            base_sql_info['diagnostic']=f'{type(exc).__name__}: {exc}'
        chroma_info=dict(etat='echec',nombre_chunks=0)
        try:
            idx_res=index_vectoriel.indexer_facture(doc_dict,source_fichier=nom_source,chroma_dir=DATA/'chroma_db',local_files_only=True)
            chroma_info=dict(etat='indexe',nombre_chunks=idx_res['nombre_chunks'])
        except Exception as exc:
            chroma_info['diagnostic']=f'{type(exc).__name__}: {exc}'
        return dict(etat='enregistre',facture_id=facture_id,textes_ocr=textes_ocr,
            base_sql=base_sql_info,chroma=chroma_info,
            message='Extraction enregistrée. Les valeurs restent à vérifier.',diagnostic=None)
    except Exception as exc:
        diagnostic=f'{type(exc).__name__}: {exc}'
        # Un journal indisponible ne doit pas masquer le resultat d'extraction.
        try:(p/'stockage_erreur.log').write_text(diagnostic,encoding='utf-8')
        except OSError:pass
        return dict(etat='echec',facture_id=None,
            message="L'extraction est disponible, mais l'enregistrement a échoué. Les fichiers sont conservés.",
            diagnostic=diagnostic)


def worker(p,source,lang,sans_llm):
    try:
        write_status(p,etat='analyse',message='Lecture des pages et extraction en cours…')
        env=os.environ.copy();env['PYTHONUTF8']='1';env['PYTHONUNBUFFERED']='1'
        env.setdefault('PADDLE_PDX_DISABLE_MODEL_SOURCE_CHECK','True')
        with (p/'traitement.log').open('w',encoding='utf-8') as stream:
            process=subprocess.run(build_command(p,source,lang,sans_llm),stdout=stream,
                stderr=subprocess.STDOUT,env=env,timeout=3600)
        files=list((p/'resultats').glob('DOC-*/document.json'))
        if process.returncode or len(files)!=1:
            raise RuntimeError('Le traitement a échoué. Le diagnostic est conservé dans le dossier de ce traitement.')
        run=files[0].parent;json_brut=files[0].read_bytes().decode('utf-8')
        data=json.loads(json_brut);controls=load(run/'controles.json')
        if not isinstance(data,dict) or not isinstance(data.get('document_id'),str) or not data['document_id']:
            raise ValueError('Le JSON final ne contient pas un document exploitable.')
        # Display the uploaded name, not the canonical storage basename.
        data['fichier_source']=load(p/'statut.json')['nom_fichier']
        # Le nom affiche reste en memoire ; le JSON final n'est plus reecrit.
        sauvegarde=sauvegarder_resultat(p,source,json_brut,run=run)
        write_status(p,etat='export',message='Création du rapport PDF…')
        pdf_error=None
        try:export_pdf(data,controls,run/'rapport.pdf')
        except Exception as exc:
            pdf_error='Le PDF n’a pas pu être créé. Le JSON reste disponible.'
            (p/'export_erreur.log').write_text(str(exc),encoding='utf-8')
        write_status(p,etat='termine',message='Analyse disponible. Vérifiez les valeurs et les alertes.',
            run_path=str(run.relative_to(p)),document_id=data['document_id'],
            resultat_statut=data.get('statut','a_verifier'),pdf_disponible=(run/'rapport.pdf').exists(),
            avertissement_pdf=pdf_error,sauvegarde=sauvegarde,nombre_articles=len(data.get('lignes',[])),
            nombre_pages=len(data.get('pages_traitees',[])))
    except subprocess.TimeoutExpired:
        write_status(p,etat='echec',message='Temps maximal de traitement dépassé. Vous pouvez réessayer avec moins de pages.')
    except Exception as exc:
        write_status(p,etat='echec',message=str(exc))
    finally:SLOTS.release()


@app.middleware('http')
async def protect(request:Request,call_next):
    if request.method in ('POST','DELETE') and request.headers.get('x-documentai-token')!=TOKEN:
        from fastapi.responses import JSONResponse
        return JSONResponse(status_code=403,content={'detail':'Rechargez la page avant de lancer le traitement.'})
    response=await call_next(request)
    response.headers['X-Content-Type-Options']='nosniff'
    response.headers['X-Frame-Options']='SAMEORIGIN'
    response.headers['Cache-Control']='no-store'
    return response


@app.get('/')
def home():return FileResponse(ROOT/'static/index.html')


@app.get('/api/config')
def config():
    ok,modele=gemini_config()
    return dict(token=TOKEN,taille_max_mo=25,pages_max=20,fournisseur='gemini',gemini_configure=ok,modele=modele)


@app.get('/health')
def health_simple():
    """Sonde legere standard (TP MLOps / JMeter / Prometheus)."""
    detection_doublons.obtenir_bundle(chemin_modele=modele_doublons_path())
    reranker_rag.obtenir_bundle(chemin_modele=modele_reranker_path())
    return {'status':'UP'}


@app.get('/api/health')
def health(verifier_ollama:bool=False):
    ok_gemini,modele_gemini=gemini_config()
    base=DATA/'document_ai.db'
    sqlite_ok=base.is_file()
    nb_factures=len(stockage.lister_factures(base,lecture_seule=True)) if sqlite_ok else 0
    rag_stat=rag_hybride.statut_index(base,rag_index_dir())
    try:
        met_dup=detection_doublons.obtenir_metriques(chemin_modele=modele_doublons_path())
        rf_dup=dict(disponible=True,f1=met_dup['comparaison_modeles']['random_forest']['f1'])
    except Exception:
        rf_dup=dict(disponible=False,f1=None)
    try:
        met_rr=reranker_rag.obtenir_metriques(chemin_modele=modele_reranker_path())
        rf_rr=dict(disponible=True,mrr=met_rr['comparaison_modeles']['random_forest']['mrr'])
    except Exception:
        rf_rr=dict(disponible=False,mrr=None)
    return dict(
        statut='ok',
        sqlite=dict(disponible=sqlite_ok,nombre_factures=nb_factures),
        faiss=rag_stat,
        ml_doublons=rf_dup,
        ml_reranker_rag=rf_rr,
        gemini=dict(configure=ok_gemini,modele=modele_gemini),
        ollama=dict(
            disponible=ollama_disponible(timeout=1.0) if verifier_ollama else None,
            modele=ollama_modele(),
        ),
    )


_DASHBOARD_DOUBLONS_LOCK=threading.Lock()
_DASHBOARD_DOUBLONS_CACHE={'cle':None,'valeur':None}


def _scanner_doublons_dashboard(factures_ech,chemin_modele):
    """Scan vectorise en 1 appel RandomForest + cache invalide des que les factures changent."""
    from decimal import Decimal, InvalidOperation

    def _dec(val):
        if val is None:return None
        try:
            d=Decimal(str(val).strip().replace(',','.'))
            return d if d.is_finite() else None
        except (InvalidOperation,ValueError):return None

    if len(factures_ech)<2:
        return [],set(),{}

    mtime_mod=chemin_modele.stat().st_mtime_ns if chemin_modele.is_file() else None
    cle=(
        str(chemin_modele),
        mtime_mod,
        tuple(
            (
                f.get('id'),f.get('numero_document'),f.get('fournisseur'),
                f.get('client'),f.get('ice_fournisseur'),f.get('date_facture'),
                f.get('total_ttc'),f.get('total_document'),f.get('devise'),
                len(f.get('lignes') or ()),
            )
            for f in factures_ech
        ),
    )
    with _DASHBOARD_DOUBLONS_LOCK:
        if _DASHBOARD_DOUBLONS_CACHE['cle']==cle and _DASHBOARD_DOUBLONS_CACHE['valeur'] is not None:
            paires_c,ids_c,risque_c=_DASHBOARD_DOUBLONS_CACHE['valeur']
            return [dict(p) for p in paires_c],set(ids_c),dict(risque_c)

    paires_eval=[]
    feats_eval=[]
    for i in range(len(factures_ech)):
        fa=factures_ech[i]
        for j in range(i+1,len(factures_ech)):
            fb=factures_ech[j]
            if detection_doublons._est_meme_facture(fa,fb,exclure_id=fa.get('id')):
                continue
            paires_eval.append((fa,fb))
            feats_eval.append(detection_doublons.extraire_features_paire(fa,fb))

    doublons_paires=[]
    ids_doublons=set()
    risque_par_devise={}
    if paires_eval:
        import numpy as np
        bundle=detection_doublons.obtenir_bundle(chemin_modele=chemin_modele)
        modele=bundle['modele']
        X=np.asarray([detection_doublons._vecteur(ft) for ft in feats_eval],dtype=np.float64)
        probas=modele.predict_proba(X)[:,1]
        seuil=detection_doublons.SEUIL_DEFAUT
        for (fa,fb),feats,proba in zip(paires_eval,feats_eval,probas):
            p=float(proba)
            if p<seuil:
                continue
            paire=tuple(sorted((fa['id'],fb['id'])))
            ids_doublons.update(paire)
            dev_p=(fa.get('devise') or fb.get('devise') or 'NON_PRECISEE').strip().upper() or 'NON_PRECISEE'
            ttc_p=_dec(fa.get('total_ttc') or fb.get('total_ttc'))
            if ttc_p is not None:
                risque_par_devise[dev_p]=risque_par_devise.get(dev_p,Decimal('0'))+ttc_p
            doublons_paires.append(dict(
                facture_a_id=paire[0],facture_b_id=paire[1],
                numero_document=fa.get('numero_document') or fb.get('numero_document'),
                fournisseur=fa.get('fournisseur') or fb.get('fournisseur'),
                total_ttc=fa.get('total_ttc') or fb.get('total_ttc'),
                devise=fa.get('devise') or fb.get('devise'),
                pourcentage=int(round(p*100)),
                raisons=detection_doublons._expliquer_match(fa,fb,feats),
            ))
        doublons_paires.sort(key=lambda item:item['pourcentage'],reverse=True)

    with _DASHBOARD_DOUBLONS_LOCK:
        _DASHBOARD_DOUBLONS_CACHE['cle']=cle
        _DASHBOARD_DOUBLONS_CACHE['valeur']=(doublons_paires,ids_doublons,risque_par_devise)

    return [dict(p) for p in doublons_paires],set(ids_doublons),dict(risque_par_devise)


@app.get('/api/dashboard')
def dashboard_analytique():
    """Tableau de bord financier et ML en lecture seule depuis SQLite."""
    from decimal import Decimal, InvalidOperation

    base=DATA/'document_ai.db'
    factures=stockage.lister_factures_avec_lignes(base,lecture_seule=True,inclure_pages=False) if base.is_file() else []
    calculs=stockage.calculer_agregats_factures(factures)

    def _dec(val):
        if val is None:return None
        try:
            d=Decimal(str(val).strip().replace(',','.'))
            return d if d.is_finite() else None
        except (InvalidOperation,ValueError):return None

    par_statut={}
    par_type={}
    mois_map={}
    fourn_map={}
    echeances=[]
    nb_lignes=0
    aujourdhui=date.today().isoformat()
    compteurs_workflow={k:0 for k in stockage.ETATS_PAIEMENT}
    montants_workflow={}
    totaux_par_devise_dec={}

    for f in factures:
        nb_lignes+=len(f.get('lignes') or [])
        st=(f.get('statut') or 'non_renseigne').strip()
        par_statut[st]=par_statut.get(st,0)+1
        td=(f.get('type_document') or 'inconnu').strip()
        par_type[td]=par_type.get(td,0)+1
        ep=(f.get('etat_paiement') or 'a_confirmer').strip()
        if ep not in compteurs_workflow:ep='a_confirmer'
        compteurs_workflow[ep]+=1

        dev=(f.get('devise') or 'NON_PRECISEE').strip().upper() or 'NON_PRECISEE'
        montant=_dec(f.get('total_ttc'))
        if montant is None:montant=_dec(f.get('total_document'))
        mw=montants_workflow.setdefault(dev,{k:Decimal('0') for k in stockage.ETATS_PAIEMENT})
        if montant is not None:
            mw[ep]+=montant
            totaux_par_devise_dec[dev]=totaux_par_devise_dec.get(dev,Decimal('0'))+montant

        df=(f.get('date_facture') or '').strip()
        if len(df)>=7 and re.fullmatch(r'\d{4}-\d{2}',df[:7]):
            cle_mois=(df[:7],dev)
            slot=mois_map.setdefault(cle_mois,{'mois':df[:7],'devise':dev,'nombre':0,'total_ttc':Decimal('0')})
            slot['nombre']+=1
            if montant is not None:slot['total_ttc']+=montant

        fourn=(f.get('fournisseur') or 'Non renseigné').strip()
        cle_f=(fourn,dev)
        fslot=fourn_map.setdefault(cle_f,{'fournisseur':fourn,'devise':dev,'nombre':0,'total_ttc':Decimal('0')})
        fslot['nombre']+=1
        if montant is not None:fslot['total_ttc']+=montant

        de=(f.get('date_echeance') or '').strip()
        if len(de)>=10 and re.fullmatch(r'\d{4}-\d{2}-\d{2}',de[:10]):
            echeances.append(dict(
                facture_id=f['id'],numero_document=f.get('numero_document'),
                fournisseur=f.get('fournisseur'),date_echeance=de[:10],
                total_ttc=f.get('total_ttc') or f.get('total_document'),devise=f.get('devise'),
                etat_paiement=ep,
                en_retard=(de[:10]<aujourdhui and ep!='reglee'),
            ))

    par_mois=[
        dict(mois=v['mois'],devise=v['devise'],nombre=v['nombre'],total_ttc=format(v['total_ttc'],'f'))
        for v in sorted(mois_map.values(),key=lambda x:(x['mois'],x['devise']))
    ]
    top_fournisseurs=[]
    for v in sorted(fourn_map.values(),key=lambda x:(x['total_ttc'],x['nombre']),reverse=True)[:8]:
        tot_dev=totaux_par_devise_dec.get(v['devise'],Decimal('0'))
        part=round(float(v['total_ttc']*Decimal('100')/tot_dev),1) if tot_dev>0 else 0.0
        top_fournisseurs.append(dict(
            fournisseur=v['fournisseur'],devise=v['devise'],nombre=v['nombre'],
            total_ttc=format(v['total_ttc'],'f'),part_pct=part,
        ))
    echeances.sort(key=lambda x:x['date_echeance'])

    # Scan vectorise + cache RandomForest des doublons potentiels (plafonne a 60 factures)
    try:
        doublons_paires,ids_doublons,risque_doublons_par_devise=_scanner_doublons_dashboard(
            factures[:60],modele_doublons_path()
        )
    except Exception:
        doublons_paires=[]
        ids_doublons=set()
        risque_doublons_par_devise={}

    # Construction du cockpit d'aide a la decision
    total_n=max(len(factures),1)
    taux_conf=round(((compteurs_workflow['confirmee']+compteurs_workflow['reglee'])/total_n)*100,1) if factures else 0.0
    taux_reg=round((compteurs_workflow['reglee']/total_n)*100,1) if factures else 0.0

    montants_par_etat={}
    for dev,mw in montants_workflow.items():
        a_decaisser=mw['a_confirmer']+mw['confirmee']
        montants_par_etat[dev]=dict(
            a_confirmer=format(mw['a_confirmer'],'f'),
            confirmee=format(mw['confirmee'],'f'),
            reglee=format(mw['reglee'],'f'),
            litige=format(mw['litige'],'f'),
            total_a_decaisser=format(a_decaisser,'f'),
            risque_doublons=format(risque_doublons_par_devise.get(dev,Decimal('0')),'f'),
        )

    ordre_urgence={'retard':0,'litige':1,'doublon':2,'a_confirmer':3,'confirmee':4,'reglee':5}
    actions_prioritaires=[]
    for f in factures:
        ep=(f.get('etat_paiement') or 'a_confirmer').strip()
        if ep not in compteurs_workflow:ep='a_confirmer'
        de=(f.get('date_echeance') or '').strip()[:10]
        en_retard=bool(de and re.fullmatch(r'\d{4}-\d{2}-\d{2}',de) and de<aujourdhui and ep!='reglee')
        est_dup=f['id'] in ids_doublons
        urgence='retard' if en_retard else ('litige' if ep=='litige' else ('doublon' if est_dup and ep!='reglee' else ep))
        actions_prioritaires.append(dict(
            facture_id=f['id'],
            numero_document=f.get('numero_document'),
            fournisseur=f.get('fournisseur'),
            date_facture=f.get('date_facture'),
            date_echeance=de or None,
            total_ttc=f.get('total_ttc') or f.get('total_document'),
            devise=f.get('devise') or '',
            statut=f.get('statut'),
            etat_paiement=ep,
            date_reglement=f.get('date_reglement'),
            en_retard=en_retard,
            est_doublon=est_dup,
            urgence=urgence,
        ))
    actions_prioritaires.sort(key=lambda x:(ordre_urgence.get(x['urgence'],9),x['date_echeance'] or '9999-12-31',-x['facture_id']))

    # Recommandations automatiques d'aide a la decision
    recommandations=[]
    if doublons_paires:
        resume_risque=', '.join(f'{format(v,"f")} {d}' for d,v in risque_doublons_par_devise.items() if v>0)
        recommandations.append(dict(
            niveau='danger',
            titre='Risque de double paiement détecté (RandomForest)',
            detail=f'{len(doublons_paires)} paire(s) suspecte(s) — jusqu’à {resume_risque or "un doublon"} à vérifier avant tout règlement.',
        ))
    nb_retards=sum(1 for a in actions_prioritaires if a['en_retard'])
    if nb_retards:
        recommandations.append(dict(
            niveau='danger',
            titre='Échéances dépassées non réglées',
            detail=f'{nb_retards} facture(s) ont dépassé leur date d’échéance et nécessitent un règlement prioritaire.',
        ))
    if compteurs_workflow['a_confirmer']>0:
        recommandations.append(dict(
            niveau='warn',
            titre='Factures en attente de confirmation comptable',
            detail=f'{compteurs_workflow["a_confirmer"]} facture(s) sont encore « À confirmer » avant d’être engagées en paiement.',
        ))
    if compteurs_workflow['confirmee']>0:
        recommandations.append(dict(
            niveau='info',
            titre='Engagements confirmés prêts au règlement',
            detail=f'{compteurs_workflow["confirmee"]} facture(s) confirmée(s) sont prêtes à être réglées.',
        ))
    if top_fournisseurs and top_fournisseurs[0]['part_pct']>=40.0 and len(factures)>=3:
        tf=top_fournisseurs[0]
        recommandations.append(dict(
            niveau='info',
            titre='Concentration fournisseur élevée (levier de négociation)',
            detail=f'{tf["fournisseur"]} représente {tf["part_pct"]} % de vos dépenses {tf["devise"]} ({tf["total_ttc"]} {tf["devise"]}).',
        ))
    if not recommandations and factures:
        recommandations.append(dict(
            niveau='ok',
            titre='Portefeuille de factures maîtrisé',
            detail=f'Taux de règlement : {taux_reg} %. Aucune anomalie critique ou échéance en retard.',
        ))

    return dict(
        resume=dict(
            nombre_factures=len(factures),
            nombre_lignes=nb_lignes,
            nombre_doublons_detectes=len(doublons_paires),
            par_statut=par_statut,
            par_type=par_type,
        ),
        par_devise=calculs.get('par_devise',{}),
        par_mois=par_mois,
        top_fournisseurs=top_fournisseurs,
        echeances=echeances[:12],
        doublons_paires=doublons_paires,
        suivi_decision=dict(
            compteurs=compteurs_workflow,
            taux_confirmation_pct=taux_conf,
            taux_reglement_pct=taux_reg,
            montants_par_etat=montants_par_etat,
            actions_prioritaires=actions_prioritaires,
            recommandations=recommandations,
        ),
        sante=health(verifier_ollama=False),
    )


@app.get('/api/traitements')
def history():
    if not DATA.is_dir():return []
    rows=[]
    for p in DATA.iterdir():
        if p.is_dir() and (p/'statut.json').is_file():
            try:rows.append(public_status(p))
            except (OSError,ValueError):continue
    return sorted(rows,key=lambda v:v.get('created_at',''),reverse=True)[:50]


# Projection explicite : aucune metadonnee technique ni JSON brut dans ces GET.
CHAMPS_LISTE_FACTURES=('id','numero_document','fournisseur','client','date_facture','devise','statut')
CHAMPS_DETAIL_FACTURE=CHAMPS_LISTE_FACTURES + (
    'type_document','document_id','ice_fournisseur','ice_client','date_echeance',
    'adresse_fournisseur','adresse_client','adresse_livraison',*stockage.CHAMPS_NOMBRES)
CHAMPS_ARTICLE=('numero_ligne','designation','unite',*stockage.NOMBRES_ARTICLE,'page')
# Sous-ensemble metier explicite ; les montants gardent leur formulaire existant.
CHAMPS_ENTETE=tuple(champ for champ in (
    'fournisseur','client','ice_fournisseur','ice_client','numero_document',
    'date_facture','date_echeance','adresse_fournisseur','adresse_client','adresse_livraison')
    if champ in stockage.CHAMPS_MODIFIABLES)



def lire_factures_enregistrees(facture_id=None):
    try:
        base=DATA/'document_ai.db'
        if not base.exists():
            return [] if facture_id is None else None
        # Ne pas initialiser/migrer la base pendant une consultation.
        if facture_id is None:
            return stockage.lister_factures(base,lecture_seule=True)
        return stockage.lire_facture(facture_id,base,lecture_seule=True)
    except (sqlite3.Error,OSError):
        raise HTTPException(503,'Lecture des factures enregistrées indisponible. Réessayez plus tard.') from None


@app.get('/api/factures')
def factures_enregistrees():
    return [{champ:f.get(champ) for champ in CHAMPS_LISTE_FACTURES}
            for f in lire_factures_enregistrees()]


@app.get('/api/factures/export/{fmt}')
def exporter_factures_comptable(
    fmt:str,
    fournisseur:str|None=None,
    client:str|None=None,
    ice:str|None=None,
    numero_document:str|None=None,
    date_debut:str|None=None,
    date_fin:str|None=None,
    devise:str|None=None,
    statut:str|None=None,
    article:str|None=None,
):
    fmt=fmt.strip().lower()
    if fmt not in ('csv','xlsx'):
        raise HTTPException(422,'Format d’export invalide : choisissez csv ou xlsx.')
    try:
        res=stockage.rechercher_factures_structurees(
            DATA/'document_ai.db',fournisseur=fournisseur,client=client,ice=ice,
            numero_document=numero_document,date_debut=date_debut,date_fin=date_fin,
            devise=devise,statut=statut,article=article,
        )
    except (sqlite3.Error,OSError):
        raise HTTPException(503,'Export comptable indisponible. Réessayez plus tard.') from None
    horodatage=datetime.now(timezone.utc).strftime('%Y%m%d')
    if fmt=='csv':
        contenu=export_comptable.exporter_csv(res['factures'])
        return Response(
            content=contenu,
            media_type='text/csv; charset=utf-8',
            headers={'Content-Disposition':f'attachment; filename="documentai_factures_{horodatage}.csv"'},
        )
    contenu=export_comptable.exporter_xlsx(res['factures'],res['lignes'],res['calculs'])
    return Response(
        content=contenu,
        media_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
        headers={'Content-Disposition':f'attachment; filename="documentai_factures_{horodatage}.xlsx"'},
    )


@app.delete('/api/factures/{facture_id}')
def supprimer_facture_enregistree(facture_id:int):
    exiger_facture_enregistree(facture_id)
    try:
        ok=stockage.supprimer_facture(facture_id,DATA/'document_ai.db')
    except (sqlite3.Error,OSError):
        raise HTTPException(503,'Suppression indisponible. Réessayez plus tard.') from None
    if not ok:
        raise HTTPException(404,'Facture introuvable.')
    if rag_hybride._EMBEDDER is not None:
        try:rag_hybride.synchroniser_index(DATA/'document_ai.db',rag_index_dir())
        except Exception:pass
    return dict(etat='supprimee',facture_id=facture_id,message=f'Facture #{facture_id} supprimée de SQLite.')


@app.post('/api/factures/{facture_id}/workflow')
async def mettre_a_jour_workflow_facture(facture_id:int,request:Request):
    try:payload=await request.json()
    except ValueError:raise HTTPException(422,'Saisie JSON invalide.') from None
    if not isinstance(payload,dict) or not set(payload).issubset({'etat_paiement','date_reglement'}) or 'etat_paiement' not in payload:
        raise HTTPException(422,'Fournissez etat_paiement (a_confirmer, confirmee, reglee ou litige).')
    exiger_facture_enregistree(facture_id)
    try:
        res=stockage.definir_etat_paiement(
            facture_id,
            payload['etat_paiement'],
            date_reglement=payload.get('date_reglement'),
            chemin_base=DATA/'document_ai.db',
        )
    except ValueError as exc:
        raise HTTPException(422,str(exc)) from None
    except (sqlite3.Error,OSError):
        raise HTTPException(503,'Mise à jour du statut métier indisponible.') from None
    libelles={'a_confirmer':'À confirmer','confirmee':'Confirmée (à payer)','reglee':'Réglée','litige':'En litige'}
    res['message']=f'Statut mis à jour : {libelles.get(res["etat_paiement"],res["etat_paiement"])}.'
    if PROM_WORKFLOW is not None:
        PROM_WORKFLOW.labels(etat=res['etat_paiement']).inc()
    return res


@app.get('/api/factures/{facture_id}')
def facture_enregistree(facture_id:int):
    facture=lire_factures_enregistrees(facture_id)
    if facture is None:
        raise HTTPException(404,'Facture introuvable.')
    detail={champ:facture.get(champ) for champ in CHAMPS_DETAIL_FACTURE}
    detail['champs_modifiables']=list(CHAMPS_ENTETE)
    detail['lignes']=[{champ:ligne.get(champ) for champ in CHAMPS_ARTICLE}
                      for ligne in facture['lignes']]
    return detail


def exiger_facture_enregistree(facture_id):
    facture=lire_factures_enregistrees(facture_id)
    if facture is None:
        raise HTTPException(404,'Facture introuvable.')
    return facture


# Codes fixes : choix d'un champ autorise, sans SQL ni generation de texte libre.
QUESTIONS_FACTURE={
    'fournisseur':('fournisseur','Fournisseur'),
    'client':('client','Client'),
    'date_facture':('date_facture','Date de facture'),
    'total_ttc':('total_ttc','Total TTC'),
}


@app.get('/api/factures/{facture_id}/questions/{code_question}')
def question_facture(facture_id:int,code_question:str):
    if code_question not in QUESTIONS_FACTURE:
        raise HTTPException(422,'Question non autorisée. Choisissez une des quatre questions proposées.')
    facture=exiger_facture_enregistree(facture_id)
    champ,libelle=QUESTIONS_FACTURE[code_question]
    valeur=facture.get(champ)
    def texte(value):
        return 'Information non disponible' if value is None or isinstance(value,str) and not value.strip() else str(value)
    numero=facture.get('numero_document')
    statut=facture.get('statut')
    statut_affiche='à vérifier' if statut=='a_verifier' else texte(statut)
    information=texte(valeur)
    if champ=='total_ttc' and information!='Information non disponible' and facture.get('devise'):
        information+=' '+facture['devise']
    reponse=f'Facture {texte(numero)}. Statut : {statut_affiche}. {libelle} : {information}.'
    if statut=='partiel':
        reponse+=' Résultat partiel : cette facture reste à vérifier avec le document original.'
    elif statut=='a_verifier':
        reponse+=' Cette facture reste à vérifier avec le document original.'
    elif statut is None or isinstance(statut,str) and not statut.strip():
        reponse+=' Statut non renseigné : vérifiez les données avec le document original.'
    return dict(facture_id=facture_id,question=code_question,numero_document=numero,
                statut=statut,valeur=valeur,reponse=reponse)


@app.get('/api/factures/{facture_id}/recherche')
def rechercher_document_facture(facture_id:int,q:str=''):
    exiger_facture_enregistree(facture_id)
    try:
        return stockage.rechercher_pages_document(facture_id,q,DATA/'document_ai.db')
    except ValueError as exc:
        raise HTTPException(422,str(exc)) from None
    except (sqlite3.Error,OSError):
        raise HTTPException(503,'Recherche documentaire indisponible. Réessayez plus tard.') from None


@app.post('/api/factures/{facture_id}/question-document')
def question_document(facture_id:int,payload:dict):
    exiger_facture_enregistree(facture_id)
    if set(payload)!={'question'} or not isinstance(payload['question'],str):
        raise HTTPException(422,'Fournissez uniquement une question texte.')
    question=payload['question'].strip()
    try:
        recherche=stockage.rechercher_pages_document(facture_id,question,DATA/'document_ai.db',question=True)
    except ValueError as exc:
        raise HTTPException(422,str(exc)) from None
    except (sqlite3.Error,OSError):
        raise HTTPException(503,'Recherche documentaire indisponible.') from None
    passages=[dict(p,id=f'E{i+1}') for i,p in enumerate(recherche['passages'][:5])]
    resultat=dict(etat=recherche['etat'],message=recherche['message'],reponse=None,passages=passages,references=[])
    if not passages:return resultat
    try:
        genere=rag_document.generer(question,passages)
        resultat.update(genere,etat='reponse',message='Réponse fondée sur les extraits OCR ; vérifiez le document original.')
    except Exception:
        resultat.update(etat='generation_indisponible',message='Réponse générée indisponible. Consultez les extraits trouvés.')
    return resultat


@app.get('/api/factures/{facture_id}/doublons')
def doublons_facture(facture_id:int):
    facture=exiger_facture_enregistree(facture_id)
    try:
        res=detection_doublons.analyser_doublons_base(
            facture,
            DATA/'document_ai.db',
            exclure_id=facture_id,
            chemin_modele=modele_doublons_path(),
        )
        if PROM_DOUBLONS is not None:
            PROM_DOUBLONS.labels(resultat='doublon' if res.get('doublon_detecte') else 'unique').inc()
        return res
    except (sqlite3.Error,OSError):
        raise HTTPException(503,'Détection de doublons indisponible. Réessayez plus tard.') from None


@app.get('/api/ml/doublons/metriques')
def ml_doublons_metriques():
    try:
        return detection_doublons.obtenir_metriques(chemin_modele=modele_doublons_path())
    except Exception as exc:
        raise HTTPException(503,f'Métriques RandomForest indisponibles : {exc}') from None


@app.post('/api/ml/doublons/entrainer')
async def ml_doublons_entrainer():
    try:
        return await run_in_threadpool(
            detection_doublons.entrainer_et_sauvegarder,
            DATA/'document_ai.db',
            modele_doublons_path(),
        )
    except Exception as exc:
        raise HTTPException(503,f'Entraînement RandomForest indisponible : {exc}') from None


@app.get('/api/ml/rag/metriques')
def ml_rag_metriques():
    try:
        return reranker_rag.obtenir_metriques(chemin_modele=modele_reranker_path())
    except Exception as exc:
        raise HTTPException(503,f'Métriques Re-ranker RAG indisponibles : {exc}') from None


@app.post('/api/ml/rag/entrainer')
async def ml_rag_entrainer():
    try:
        return await run_in_threadpool(
            reranker_rag.entrainer_et_sauvegarder,
            modele_reranker_path(),
        )
    except Exception as exc:
        raise HTTPException(503,f'Entraînement Re-ranker RAG indisponible : {exc}') from None


@app.get('/api/factures/{facture_id}/historique')
def historique_facture(facture_id:int):
    exiger_facture_enregistree(facture_id)
    try:
        historique=stockage.lire_validations(facture_id,DATA/'document_ai.db',lecture_seule=True)
    except (sqlite3.Error,OSError):
        raise HTTPException(503,'Historique indisponible. Réessayez plus tard.') from None
    # Ne pas publier d'anciennes corrections de chemins ou de metadonnees internes.
    champs=('id','champ','ancienne_valeur','nouvelle_valeur','date_action','action')
    return [{champ:ligne.get(champ) for champ in champs} for ligne in historique
            if ligne['champ'] in CHAMPS_DETAIL_FACTURE]


def valider_correction_entete(payload):
    if not isinstance(payload,dict) or set(payload)!={'champ','nouvelle_valeur'}:
        raise HTTPException(422,'Fournissez uniquement champ et nouvelle_valeur.')
    champ=payload['champ']
    if not isinstance(champ,str) or champ not in CHAMPS_ENTETE:
        raise HTTPException(422,"Ce champ ne peut pas être corrigé dans l'en-tête.")
    valeur=payload['nouvelle_valeur']
    if valeur is not None:
        if not isinstance(valeur,str):
            raise HTTPException(422,'La valeur doit être un texte ou null.')
        valeur=valeur.strip() or None
    if valeur is not None:
        limite=4000 if champ.startswith('adresse_') else 500
        if len(valeur)>limite or any(ord(c)<32 and c not in '\n\t' for c in valeur):
            raise HTTPException(422,'Texte trop long ou contenant des caractères de contrôle interdits.')
        if champ in ('date_facture','date_echeance'):
            try:
                if not re.fullmatch(r'[0-9]{4}-[0-9]{2}-[0-9]{2}',valeur):raise ValueError()
                date.fromisoformat(valeur)
            except ValueError:
                raise HTTPException(422,'Date invalide : utilisez AAAA-MM-JJ.') from None
    return champ,valeur


@app.post('/api/factures/{facture_id}/corrections')
async def corriger_entete_facture(facture_id:int,request:Request):
    try:payload=await request.json()
    except ValueError:raise HTTPException(422,'Saisie JSON invalide.') from None
    champ,valeur=valider_correction_entete(payload)
    exiger_facture_enregistree(facture_id)
    try:
        validation_id=stockage.corriger_champ(facture_id,champ,valeur,chemin_base=DATA/'document_ai.db')
    except ValueError:
        raise HTTPException(422,'Correction refusée. Vérifiez le champ et sa valeur.') from None
    except (sqlite3.Error,OSError):
        raise HTTPException(503,"Enregistrement impossible. La correction n'a pas été sauvegardée.") from None
    if rag_hybride._EMBEDDER is not None:
        try:rag_hybride.synchroniser_index(DATA/'document_ai.db',rag_index_dir())
        except Exception:pass
    return dict(validation_id=validation_id,champ=champ,nouvelle_valeur=valeur,
                message='Correction enregistrée. La facture reste à vérifier.')


@app.get('/api/rag/statut')
def rag_statut():
    try:
        return rag_hybride.statut_index(DATA/'document_ai.db',rag_index_dir())
    except (sqlite3.Error,OSError):
        raise HTTPException(503,'Statut RAG indisponible.') from None


def _executer_rag_indexation(base,index_dir,forcer):
    if not base.exists():
        return dict(etat='vide',nombre_factures=0,nombre_vecteurs=0,
                    statut=rag_hybride.statut_index(base,index_dir))
    sync=rag_hybride.synchroniser_index(base,index_dir,forcer=forcer)
    return dict(**sync,statut=rag_hybride.statut_index(base,index_dir))


@app.post('/api/rag/indexer')
async def rag_indexer(request:Request):
    forcer=False
    try:
        brut=await request.body()
        if brut.strip():
            payload=json.loads(brut)
            if isinstance(payload,dict):
                forcer=bool(payload.get('forcer',False))
    except ValueError:
        raise HTTPException(422,'JSON invalide.') from None
    try:
        return await run_in_threadpool(_executer_rag_indexation,DATA/'document_ai.db',rag_index_dir(),forcer)
    except (sqlite3.Error,OSError,ImportError,RuntimeError) as exc:
        raise HTTPException(503,f'Indexation vectorielle indisponible : {exc}') from None


@app.get('/api/rag/factures')
def rag_filtrer_factures(
    fournisseur:str|None=None,
    client:str|None=None,
    ice:str|None=None,
    numero_document:str|None=None,
    date_debut:str|None=None,
    date_fin:str|None=None,
    devise:str|None=None,
    statut:str|None=None,
    article:str|None=None,
):
    try:
        base=DATA/'document_ai.db'
        res=stockage.rechercher_factures_structurees(
            base,fournisseur=fournisseur,client=client,ice=ice,
            numero_document=numero_document,date_debut=date_debut,date_fin=date_fin,
            devise=devise,statut=statut,article=article,
        )
        champs=('id','numero_document','document_id','type_document','fournisseur','ice_fournisseur',
                'client','ice_client','date_facture','devise','total_ht','montant_tva','total_ttc',
                'total_document','statut')
        return dict(
            factures=[{k:f.get(k) for k in champs} for f in res['factures']],
            calculs=res['calculs'],
        )
    except (sqlite3.Error,OSError):
        raise HTTPException(503,'Consultation SQLite indisponible.') from None


@app.post('/api/rag/question')
async def rag_question_globale(request:Request):
    try:payload=await request.json()
    except ValueError:raise HTTPException(422,'Saisie JSON invalide.') from None
    if not isinstance(payload,dict) or not isinstance(payload.get('question'),str):
        raise HTTPException(422,'Fournissez un objet JSON avec le champ question.')
    facture_id=payload.get('facture_id')
    if facture_id is not None:
        if isinstance(facture_id,bool) or not isinstance(facture_id,int) or facture_id<1:
            raise HTTPException(422,'facture_id invalide.')
        await run_in_threadpool(exiger_facture_enregistree,facture_id)
    top_k=payload.get('top_k',8)
    if isinstance(top_k,bool) or not isinstance(top_k,int) or not 1<=top_k<=20:
        raise HTTPException(422,'top_k doit être un entier entre 1 et 20.')
    utiliser_llm=bool(payload.get('utiliser_llm',True))
    historique=payload.get('historique')
    if historique is not None and not isinstance(historique,list):
        raise HTTPException(422,'historique doit être une liste.')
    try:
        res=await run_in_threadpool(
            rag_hybride.poser_question_hybride,
            payload['question'],DATA/'document_ai.db',rag_index_dir(),
            facture_id=facture_id,top_k=top_k,utiliser_llm=utiliser_llm,historique=historique,
        )
        # Enrichit les sources citees avec les preuves visuelles (image + cadres rouges OCR).
        try:
            res['preuves_visuelles']=await run_in_threadpool(
                _construire_preuves_visuelles_rag,
                res,
                payload['question'],
            )
        except Exception:
            res['preuves_visuelles']=[]
        if PROM_RAG_QUESTIONS is not None:
            PROM_RAG_QUESTIONS.labels(
                langue=str(res.get('langue_question') or 'fr'),
                etat=str(res.get('etat') or 'inconnu'),
            ).inc()
        return res
    except ValueError as exc:
        raise HTTPException(422,str(exc)) from None
    except (sqlite3.Error,OSError):
        raise HTTPException(503,'Recherche RAG hybride indisponible.') from None


@app.post('/api/reindexer')
def reindexer_toutes_factures():
    """Reindexe toutes les factures extraites de DATA dans factures.db (SQLite) et ChromaDB."""
    DATA.mkdir(parents=True,exist_ok=True)
    base_sql_path=DATA/'factures.db'
    chroma_path=DATA/'chroma_db'
    base_sql.initialiser_base(base_sql_path)

    par_doc_id={}
    erreurs=[]
    fichiers=sorted(DATA.glob('*/resultats/DOC-*/document.json'),key=lambda path:path.stat().st_mtime)
    for doc_path in fichiers:
        try:
            brut=doc_path.read_text(encoding='utf-8')
            doc=json.loads(brut)
            if not isinstance(doc,dict) or not isinstance(doc.get('document_id'),str) or not doc['document_id'].strip():
                continue
            run_dir=doc_path.parent
            job_dir=run_dir.parents[1]
            nom_source=doc.get('fichier_source')
            if (job_dir/'statut.json').is_file():
                try:
                    nom_source=load(job_dir/'statut.json').get('nom_fichier') or nom_source
                except (OSError,ValueError):pass
            if (run_dir/'montants_valides.json').is_file():
                try:
                    valides=load(run_dir/'montants_valides.json').get('montants',{})
                    if isinstance(valides,dict):
                        doc.update(valides)
                except (OSError,ValueError):pass
            if nom_source:
                doc['fichier_source']=nom_source
            par_doc_id[doc['document_id'].strip()]=(doc,brut,nom_source)
        except Exception as exc:
            erreurs.append(f'{doc_path.parent.name}: {type(exc).__name__}: {exc}')

    # Complete avec les factures deja enregistrees dans document_ai.db si absentes des dossiers.
    doc_ai_db=DATA/'document_ai.db'
    if doc_ai_db.is_file():
        try:
            for f in stockage.lister_factures_avec_lignes(doc_ai_db,lecture_seule=True,inclure_pages=False):
                did=f.get('document_id') or f'SQLITE-{f["id"]}'
                if did in par_doc_id:
                    continue
                doc=dict(f)
                doc['document_id']=did
                doc.setdefault('date',f.get('date_facture'))
                par_doc_id[did]=(doc,f.get('json_brut') or json.dumps(doc,ensure_ascii=False),f.get('chemin_original'))
        except Exception as exc:
            erreurs.append(f'document_ai.db: {type(exc).__name__}: {exc}')

    factures_a_indexer=[]
    for did,(doc,brut,nom_source) in par_doc_id.items():
        try:
            base_sql.enregistrer_facture(doc,source_fichier=nom_source,doc_id=did,json_complet=brut,chemin_base=base_sql_path)
            factures_a_indexer.append(doc)
        except Exception as exc:
            erreurs.append(f'{did}: {type(exc).__name__}: {exc}')

    chroma_res=index_vectoriel.indexer_lot(factures_a_indexer,chroma_dir=chroma_path,local_files_only=True)
    return dict(
        etat='ok',
        factures_traitees=len(factures_a_indexer),
        base_sql=base_sql.compter_factures(base_sql_path),
        chroma=dict(**chroma_res,chemin=str(chroma_path)),
        erreurs=erreurs,
    )


def validate_file(path,suffix):
    if suffix=='.pdf':
        PdfReader=importlib.import_module('pypdf').PdfReader
        if path.read_bytes()[:5]!=b'%PDF-':raise ValueError('Le fichier ne semble pas être un PDF valide.')
        reader=PdfReader(str(path))
        if reader.is_encrypted:raise ValueError('Les PDF protégés par mot de passe ne sont pas pris en charge.')
        count=len(reader.pages)
        if count<1 or count>20:raise ValueError('Le document doit contenir entre 1 et 20 pages.')
    else:
        from PIL import Image
        with Image.open(path) as im:
            if im.width*im.height>40_000_000:raise ValueError('Image trop grande : maximum 40 millions de pixels.')
            im.verify()


@app.post('/api/traitements',status_code=202)
async def create(file:UploadFile=File(...),lang:str=Form('auto'),sans_llm:bool=Form(False)):
    if lang not in ['auto','fr','ar']:raise HTTPException(422,'Langue invalide.')
    ok,_=gemini_config()
    if not sans_llm and not ok:
        raise HTTPException(503,'Configurer GEMINI_API_KEY et GEMINI_MODEL dans .env ou le terminal, puis relancer le serveur.')
    name=Path((file.filename or '').replace('\\','/')).name
    suffix=Path(name).suffix.lower()
    if suffix not in ALLOWED:raise HTTPException(415,'Choisissez un PDF, PNG, JPEG, WebP, BMP ou TIFF.')
    if not SLOTS.acquire(blocking=False):raise HTTPException(429,'La file est pleine. Attendez la fin d’un traitement.')
    job_id=uuid.uuid4().hex;p=DATA/job_id;p.mkdir(parents=True,exist_ok=False)
    source=p/('source'+suffix);size=0
    try:
        with source.open('wb') as stream:
            while chunk:=await file.read(1024*1024):
                size+=len(chunk)
                if size>MAX_BYTES:raise HTTPException(413,'Fichier trop volumineux : maximum 25 Mo.')
                stream.write(chunk)
        if not size:raise HTTPException(422,'Le fichier est vide.')
        try:validate_file(source,suffix)
        except Exception as exc:raise HTTPException(422,str(exc)) from exc
        write_status(p,id=job_id,nom_fichier=name,source=source.name,created_at=now(),
            taille_octets=size,etat='attente',message='Document en attente de traitement.',langue=lang,sans_llm=sans_llm)
        POOL.submit(worker,p,source,lang,sans_llm)
    except Exception:
        SLOTS.release()
        import shutil
        shutil.rmtree(p,ignore_errors=True)
        raise
    finally:await file.close()
    return dict(id=job_id)


@app.get('/api/traitements/{job_id}')
def status(job_id:str):return public_status(folder(job_id))


@app.get('/api/traitements/{job_id}/resultat')
def result(job_id:str):
    p=folder(job_id);run=result_folder(p)
    document=load(run/'document.json')
    nom_fichier=load(p/'statut.json').get('nom_fichier')
    if nom_fichier is not None:document['fichier_source']=nom_fichier
    saved=load(run/'montants_valides.json') if (run/'montants_valides.json').is_file() else None
    if saved:
        document.update(saved['montants'])
    try:
        doublons=detection_doublons.analyser_doublons_base(
            document,
            DATA/'document_ai.db',
            exclure_traitement_id=job_id,
            chemin_modele=modele_doublons_path(),
        )
    except Exception:
        doublons=dict(doublon_detecte=False,nombre_doublons=0,modele='RandomForestClassifier',doublons=[])
    controles_avances=controles_comptables_avances(document)
    return dict(
        document=document,
        controles=load(run/'controles.json'),
        controles_avances=controles_avances,
        montants_validation=saved,
        doublons=doublons,
    )


MONTANTS=('total_ht','montant_tva','total_ttc')


def parse_montant(value):
    if value is None or isinstance(value,str) and not value.strip():return None
    if isinstance(value,str):
        value=value.strip()
        if not re.fullmatch(r'[+-]?[0-9]+(?:[.,][0-9]+)?',value):
            raise HTTPException(422,'Montant invalide : utilisez un nombre avec une virgule ou un point décimal.')
        value=value.replace(',','.')
    elif type(value) not in (int,float):
        raise HTTPException(422,'Montant invalide.')
    try:value=float(value)
    except (ValueError,OverflowError):raise HTTPException(422,'Montant invalide.')
    if not math.isfinite(value):raise HTTPException(422,'Montant invalide.')
    return value


def _montant_exact(raw,parsed):
    if parsed is None:return None
    if isinstance(raw,str):return raw.strip().replace(',','.')
    return parsed


@app.post('/api/traitements/{job_id}/valider-montants')
async def validate_amounts(job_id:str,request:Request):
    run=result_folder(folder(job_id))
    try:payload=await request.json()
    except ValueError:raise HTTPException(422,'Saisie JSON invalide.')
    if not isinstance(payload,dict) or set(payload)!=set(MONTANTS):
        raise HTTPException(422,'Fournissez uniquement total_ht, montant_tva et total_ttc.')
    montants={key:parse_montant(payload[key]) for key in MONTANTS}
    controle=valider_calculs(montants)[-1]
    if controle['etat']!='coherent':
        from fastapi.responses import JSONResponse
        message='Contrôle incomplet' if controle['etat']=='non_verifiable' else f"Montants incohérents : écart de {controle['ecart']}."
        return JSONResponse(status_code=422,content=dict(detail=message,controle=controle,montants=montants))
    montants_exacts={key:_montant_exact(payload[key],montants[key]) for key in MONTANTS}
    chemin_base=DATA/'document_ai.db'
    facture_id=None
    if chemin_base.is_file():
        try:
            stockage.initialiser_base(chemin_base)
            facture_id=stockage.valider_montants_par_traitement(job_id,montants_exacts,chemin_base=chemin_base)
        except ValueError:
            raise HTTPException(422,'Montants refusés lors de la sauvegarde.') from None
        except (sqlite3.Error,OSError):
            raise HTTPException(503,"Enregistrement impossible. Les montants n'ont pas été sauvegardés.") from None
    saved=dict(montants=montants,controle=controle,validated_at=now(),statut='montants_valides')
    # A unique temporary file keeps concurrent submissions atomic.
    temp=run/('montants-'+uuid.uuid4().hex+'.tmp')
    try:
        temp.write_text(json.dumps(saved,ensure_ascii=False,indent=2,allow_nan=False),encoding='utf-8')
        temp.replace(run/'montants_valides.json')
    finally:temp.unlink(missing_ok=True)
    if facture_id is not None and rag_hybride._EMBEDDER is not None:
        try:rag_hybride.synchroniser_index(chemin_base,rag_index_dir())
        except Exception:pass
    return saved


@app.get('/api/traitements/{job_id}/source')
def source(job_id:str):
    p=folder(job_id);value=load(p/'statut.json');name=value['source']
    return FileResponse(p/name,filename=value['nom_fichier'],content_disposition_type='inline')


def _dimensions_page_source(source_path:Path,page_index:int,moteur_ocr:str=''):
    """Retourne (largeur, hauteur) correspondant au repere des boites OCR."""
    if source_path.suffix.lower()=='.pdf':
        pymupdf=importlib.import_module('pymupdf')
        with pymupdf.open(source_path) as doc:
            if not 0<=page_index<len(doc):return None,None
            pg=doc[page_index]
            if moteur_ocr=='pymupdf_texte_ou_visuel':
                return float(pg.rect.width),float(pg.rect.height)
            scale=min(2.5,2600/max(pg.rect.width,pg.rect.height,1))
            return float(pg.rect.width*scale),float(pg.rect.height*scale)
    from PIL import Image, ImageOps
    with Image.open(source_path) as im:
        n_frames=getattr(im,'n_frames',1)
        if not 0<=page_index<n_frames:return None,None
        im.seek(page_index)
        im=ImageOps.exif_transpose(im)
        return float(im.width),float(im.height)


@app.get('/api/traitements/{job_id}/page/{page_num}/image')
def page_image(job_id:str,page_num:int):
    import io
    if page_num<1 or page_num>50:raise HTTPException(404,'Page invalide.')
    p=folder(job_id);value=load(p/'statut.json');src=p/value['source']
    if not src.is_file():raise HTTPException(404,'Document source introuvable.')
    idx=page_num-1
    from PIL import Image, ImageOps
    if src.suffix.lower()=='.pdf':
        pymupdf=importlib.import_module('pymupdf')
        with pymupdf.open(src) as doc:
            if not 0<=idx<len(doc):raise HTTPException(404,'Page introuvable.')
            pg=doc[idx]
            scale=min(2.5,2600/max(pg.rect.width,pg.rect.height,1))
            pix=pg.get_pixmap(matrix=pymupdf.Matrix(scale,scale),alpha=False)
            im=Image.frombytes('RGB',(pix.width,pix.height),pix.samples)
    else:
        with Image.open(src) as original:
            n_frames=getattr(original,'n_frames',1)
            if not 0<=idx<n_frames:raise HTTPException(404,'Page introuvable.')
            original.seek(idx)
            im=ImageOps.exif_transpose(original).convert('RGB')
    buf=io.BytesIO()
    im.save(buf,format='PNG')
    return Response(content=buf.getvalue(),media_type='image/png')


@app.get('/api/traitements/{job_id}/ocr-blocs')
def ocr_blocs_traitement(job_id:str,lang:str='auto'):
    p=folder(job_id);run=result_folder(p)
    src=p/load(p/'statut.json')['source']
    doc=load(run/'document.json')
    preuves=load(run/'preuves.json') if (run/'preuves.json').is_file() else {}
    ocr_dir=run/'ocr'
    par_page={}
    if ocr_dir.is_dir():
        for chemin in sorted(ocr_dir.glob('page_*.json')):
            m=re.fullmatch(r'page_([1-9][0-9]*)_(fr|ar)\.json',chemin.name)
            if not m:continue
            par_page.setdefault(int(m[1]),{})[m[2]]=chemin

    champs_valeurs={}
    for k in ('fournisseur','ice_fournisseur','client','ice_client','numero_document','date','date_echeance','total_ht','montant_tva','total_ttc','total_document'):
        v=doc.get(k)
        if v is not None and str(v).strip():
            champs_valeurs[k]=stockage.normaliser_texte_recherche(str(v))

    pages_sortie=[]
    for num_page,variantes in sorted(par_page.items()):
        langues=sorted(variantes.keys())
        if lang in variantes:
            langue_active=lang
        else:
            # Prefere la lecture avec le plus de caracteres arabes si document arabe, sinon fr
            langue_active='ar' if ('ar' in variantes and 'fr' not in variantes) else ('fr' if 'fr' in variantes else langues[0])
            if 'ar' in variantes and 'fr' in variantes:
                raw_ar=json.loads(variantes['ar'].read_text(encoding='utf-8-sig'))
                txt_ar=' '.join((raw_ar.get('res',raw_ar)).get('rec_texts',[]))
                if sum('\u0600'<=c<='\u06ff' for c in txt_ar)>=15:
                    langue_active='ar'

        brut=json.loads(variantes[langue_active].read_text(encoding='utf-8-sig'))
        brut=brut.get('res',brut)
        textes=brut.get('rec_texts') or []
        boxes=brut.get('rec_boxes') or []
        scores=brut.get('rec_scores') or []
        moteur=str(brut.get('moteur_ocr') or '')

        w,h=(None,None)
        if src.is_file():
            try:w,h=_dimensions_page_source(src,num_page-1,moteur)
            except Exception:w,h=None,None
        max_x=max((float(b[2]) for b in boxes if isinstance(b,list) and len(b)==4),default=1000.0)
        max_y=max((float(b[3]) for b in boxes if isinstance(b,list) and len(b)==4),default=1000.0)
        if not w or w<max_x*0.95:w=max(max_x*1.03,1.0)
        if not h or h<max_y*0.95:h=max(max_y*1.03,1.0)

        # Liens champs -> ids blocs depuis preuves.json
        preuves_page=preuves.get(f'page_{num_page}') if isinstance(preuves,dict) else None
        bloc_vers_champs={}
        if isinstance(preuves_page,dict):
            for champ,info in preuves_page.items():
                if not isinstance(info,dict) or champ.startswith('lignes.'):continue
                ids=info.get('blocs_ocr_correspondance_textuelle') or []
                for bid in ids:
                    if isinstance(bid,int):bloc_vers_champs.setdefault(bid,[]).append(champ)

        blocs=[]
        for idx,(txt,box) in enumerate(zip(textes,boxes),1):
            if not isinstance(box,list) or len(box)!=4:continue
            x1,y1,x2,y2=[float(v) for v in box]
            if x2<=x1 or y2<=y1:continue
            champs=list(bloc_vers_champs.get(idx,[]))
            t_norm=stockage.normaliser_texte_recherche(txt)
            t_digits=re.sub(r'[^0-9.,]','',str(txt)).replace(',','.')
            for k,v_norm in champs_valeurs.items():
                if k in champs:continue
                if len(v_norm)>=3 and (v_norm in t_norm or (len(t_norm)>=4 and t_norm in v_norm)):
                    champs.append(k)
                elif k in ('total_ht','montant_tva','total_ttc','total_document') and t_digits:
                    val_str=str(doc.get(k))
                    if val_str in t_digits or val_str.rstrip('0').rstrip('.')==t_digits.rstrip('0').rstrip('.'):
                        champs.append(k)
            sc=float(scores[idx-1]) if idx-1<len(scores) else None
            blocs.append(dict(
                id=idx,
                texte=txt,
                score=round(sc,4) if sc is not None else None,
                bbox_rel=[
                    round(max(0.0,min(1.0,x1/w)),5),
                    round(max(0.0,min(1.0,y1/h)),5),
                    round(max(0.0,min(1.0,x2/w)),5),
                    round(max(0.0,min(1.0,y2/h)),5),
                ],
                champs=champs,
            ))

        pages_sortie.append(dict(
            page=num_page,
            langue=langue_active,
            langues_disponibles=langues,
            largeur=round(w,1),
            hauteur=round(h,1),
            blocs=blocs,
        ))

    return dict(document_id=doc.get('document_id'),nombre_pages=len(pages_sortie),pages=pages_sortie)


def _dossier_traitement_facture(facture):
    tid=facture.get('traitement_id') if isinstance(facture,dict) else None
    if not isinstance(tid,str) or not re.fullmatch(r'[a-f0-9]{32}',tid):
        return None,None,None
    p=DATA/tid
    if not (p/'statut.json').is_file():
        return None,None,None
    try:
        st=load(p/'statut.json')
        src=p/st['source'] if st.get('source') else None
        run=p/st['run_path'] if st.get('run_path') else None
        if src and not src.resolve().is_relative_to(p.resolve()):src=None
        if run and not run.resolve().is_relative_to(p.resolve()):run=None
        return p,src,run
    except (OSError,ValueError,KeyError):
        return None,None,None


def _normaliser_dates_texte(texte:str)->set[tuple[str,str,str]]:
    trouvees=set()
    for m in re.finditer(r'\b(20\d{2})[-/](\d{1,2})[-/](\d{1,2})\b',texte):
        trouvees.add((m.group(1),m.group(2).zfill(2),m.group(3).zfill(2)))
    for m in re.finditer(r'\b(\d{1,2})[-/](\d{1,2})[-/](20\d{2})\b',texte):
        trouvees.add((m.group(3),m.group(2).zfill(2),m.group(1).zfill(2)))
    return trouvees


def _normaliser_nombres_texte(texte:str)->set[str]:
    # Retire d'abord les dates et codes alphanumeriques (ex. DEMO-2025-00029, ENT-01)
    nettoye=re.sub(r'\b(?:20\d{2}[-/]\d{1,2}[-/]\d{1,2}|\d{1,2}[-/]\d{1,2}[-/]20\d{2})\b',' ',texte)
    nettoye=re.sub(r'\b[A-Za-z]+[-_/][A-Za-z0-9_-]+\b',' ',nettoye)
    nums=set()
    for m in re.finditer(r'(?<![\w-])(\d{1,3}(?:[ \u00a0]\d{3})*(?:[.,]\d{1,2})|\d{2,})(?![\w-])',nettoye):
        val=m.group(1).replace(' ','').replace('\u00a0','').replace(',','.')
        if len(val)>=2 and not re.fullmatch(r'20\d{2}',val):
            nums.add(val.rstrip('0').rstrip('.') if '.' in val else val)
    return nums


_MOTS_VIDES_PREUVE={
    'les','des','une','est','sont','quel','quels','quelle','quelles','pour','dans','avec','sur',
    'par','qui','que','quoi','comment','facture','factures','devis','document','page','mentionnees',
    'mentionnes','suivantes','suivants','selon','voici','cette','cet','leurs','tout','tous','toutes',
    'mais','donc','avec','sans','entre','chez','montant','total','mad','eur','sar','dhs',
    'في','من','على','ما','هي','هو','كم','هل','عن','مع','التي','الذي','هذه','هذا','فاتوره','الفاتوره',
}

_BRUIT_PIED_PAGE=('specimen','donnees fictives','dataset ia','cachet','signature simules','merci pour votre confiance','وثيقة تجريبية')


def _extraire_preuve_visuelle_facture(facture:dict,*,page_num:int=1,question:str='',reponse:str='',extrait:str=''):
    """Identifie les boites OCR exactes a encadrer en rouge sur l'image originale de la facture."""
    _,src,run=_dossier_traitement_facture(facture)
    if src is None or not src.is_file() or run is None:
        return None
    ocr_dir=run/'ocr'
    if not ocr_dir.is_dir():
        return None

    # Charge les lectures FR et/ou AR de la page cible
    variantes={}
    for lang in ('fr','ar'):
        f_ocr=ocr_dir/f'page_{page_num}_{lang}.json'
        if f_ocr.is_file():
            try:
                raw=json.loads(f_ocr.read_text(encoding='utf-8-sig'))
                variantes[lang]=raw.get('res',raw)
            except (OSError,ValueError):
                pass
    if not variantes:
        return None

    # Construit les cibles a retrouver sur la page (priorite a la reponse + question)
    cible_principale=f'{reponse}\n{question}'
    dates_cibles=_normaliser_dates_texte(cible_principale)
    nums_cibles=_normaliser_nombres_texte(reponse) or _normaliser_nombres_texte(question)
    num_doc_norm=stockage.normaliser_texte_recherche(facture.get('numero_document') or '')
    mots_rep={
        m for m in re.findall(r'[^\W_]+',stockage.normaliser_texte_recherche(reponse),flags=re.UNICODE)
        if len(m)>=3 and m not in _MOTS_VIDES_PREUVE and not m.isdigit() and (not num_doc_norm or m not in num_doc_norm)
    }
    mots_q={
        m for m in re.findall(r'[^\W_]+',stockage.normaliser_texte_recherche(question),flags=re.UNICODE)
        if len(m)>=3 and m not in _MOTS_VIDES_PREUVE and not m.isdigit() and (not num_doc_norm or m not in num_doc_norm)
    }
    # Si la reponse est courte/generique, complete avec quelques termes saillants de l'extrait
    mots_ext=set()
    if len(mots_rep)<2 and extrait:
        mots_ext={
            m for m in re.findall(r'[^\W_]+',stockage.normaliser_texte_recherche(extrait[:260]),flags=re.UNICODE)
            if len(m)>=4 and m not in _MOTS_VIDES_PREUVE and not m.isdigit()
        }

    # Choisit la lecture OCR qui donne le meilleur ancrage sur les cibles
    meilleur_selection=None
    for lang,brut in variantes.items():
        textes=brut.get('rec_texts') or []
        boxes=brut.get('rec_boxes') or []
        moteur=str(brut.get('moteur_ocr') or '')
        w,h=(None,None)
        try:w,h=_dimensions_page_source(src,page_num-1,moteur)
        except Exception:w,h=None,None
        max_x=max((float(b[2]) for b in boxes if isinstance(b,list) and len(b)==4),default=1000.0)
        max_y=max((float(b[3]) for b in boxes if isinstance(b,list) and len(b)==4),default=1000.0)
        if not w or w<max_x*0.95:w=max(max_x*1.03,1.0)
        if not h or h<max_y*0.95:h=max(max_y*1.03,1.0)

        candidats=[]
        for txt,box in zip(textes,boxes):
            if not isinstance(box,list) or len(box)!=4:continue
            x1,y1,x2,y2=[float(v) for v in box]
            if x2<=x1 or y2<=y1:continue
            t_norm=stockage.normaliser_texte_recherche(txt)
            if any(bruit in t_norm for bruit in _BRUIT_PIED_PAGE):
                continue
            score=0.0
            raisons=[]
            dates_b=_normaliser_dates_texte(txt)
            if dates_cibles and (dates_cibles & dates_b):
                score+=6.0;raisons.append('date')
            nums_b=_normaliser_nombres_texte(txt)
            if nums_cibles and (nums_cibles & nums_b):
                score+=5.0;raisons.append('montant')
            toks_b=set(re.findall(r'[^\W_]+',t_norm,flags=re.UNICODE))
            hits_rep=mots_rep & toks_b
            if hits_rep:
                score+=3.5*len(hits_rep);raisons.extend(sorted(hits_rep)[:2])
            hits_q=mots_q & toks_b
            if hits_q:
                score+=2.0*len(hits_q)
            if not hits_rep and not hits_q and mots_ext:
                hits_e=mots_ext & toks_b
                if hits_e:score+=1.2*len(hits_e)
            if score>=2.5:
                candidats.append(dict(
                    texte=txt,
                    score=round(score,2),
                    x1=x1,y1=y1,x2=x2,y2=y2,
                    w=w,h=h,
                ))

        total_score=sum(c['score'] for c in sorted(candidats,key=lambda x:x['score'],reverse=True)[:6])
        if meilleur_selection is None or total_score>meilleur_selection[0]:
            meilleur_selection=(total_score,lang,w,h,candidats)

    if meilleur_selection is None:
        return None
    _,lang_choisie,w,h,candidats=meilleur_selection
    selection=sorted(candidats,key=lambda c:c['score'],reverse=True)[:6]
    selection.sort(key=lambda c:(c['y1'],c['x1']))

    # Fusionne les boites tres proches sur la meme ligne horizontale pour des cadres rouges propres
    fusionnees=[]
    for c in selection:
        if fusionnees:
            prev=fusionnees[-1]
            meme_ligne=abs(c['y1']-prev['y1'])<=max(22.0,0.6*max(c['y2']-c['y1'],prev['y2']-prev['y1']))
            proche_x=(c['x1']-prev['x2'])<=w*0.08 and c['x1']>=prev['x1']-w*0.02
            if meme_ligne and proche_x:
                prev['x1']=min(prev['x1'],c['x1'])
                prev['y1']=min(prev['y1'],c['y1'])
                prev['x2']=max(prev['x2'],c['x2'])
                prev['y2']=max(prev['y2'],c['y2'])
                prev['texte']=prev['texte']+' · '+c['texte']
                prev['score']=max(prev['score'],c['score'])
                continue
        fusionnees.append(dict(c))

    pad_x,pad_y=0.005,0.004
    boites_rouges=[
        dict(
            texte=b['texte'],
            score=b['score'],
            bbox_rel=[
                round(max(0.0,b['x1']/w-pad_x),5),
                round(max(0.0,b['y1']/h-pad_y),5),
                round(min(1.0,b['x2']/w+pad_x),5),
                round(min(1.0,b['y2']/h+pad_y),5),
            ],
        )
        for b in fusionnees
    ]

    return dict(
        disponible=True,
        facture_id=facture['id'],
        numero_document=facture.get('numero_document'),
        fournisseur=facture.get('fournisseur'),
        page=page_num,
        langue_ocr=lang_choisie,
        image_url=f'/api/factures/{facture["id"]}/page/{page_num}/image',
        boites_rouges=boites_rouges,
    )


def _construire_preuves_visuelles_rag(res_rag:dict,question:str)->list[dict]:
    """Attache jusqu'a 2 preuves visuelles (facture + cadres rouges) aux sources citees du RAG."""
    sources=res_rag.get('sources') or []
    cibles=[s for s in sources if s.get('citee')] or sources[:1]
    base=DATA/'document_ai.db'
    if not base.is_file():
        return []
    preuves=[]
    vus=set()
    reponse_txt=str(res_rag.get('reponse') or '')
    for s in cibles:
        fid=s.get('facture_id')
        page=int(s.get('page') or 1)
        if not isinstance(fid,int) or (fid,page) in vus:
            continue
        vus.add((fid,page))
        facture=stockage.lire_facture(fid,base,lecture_seule=True)
        if not facture:
            continue
        preuve=_extraire_preuve_visuelle_facture(
            facture,
            page_num=page,
            question=question,
            reponse=reponse_txt,
            extrait=str(s.get('extrait') or ''),
        )
        if preuve:
            preuve['source_id']=s.get('id')
            preuve['score_reranker']=s.get('score_reranker')
            preuves.append(preuve)
        if len(preuves)>=2:
            break
    return preuves


@app.get('/api/factures/{facture_id}/page/{page_num}/image')
def image_page_facture(facture_id:int,page_num:int):
    import io
    if page_num<1 or page_num>50:raise HTTPException(404,'Page invalide.')
    facture=exiger_facture_enregistree(facture_id)
    _,src,_=_dossier_traitement_facture(facture)
    if src is None or not src.is_file():
        raise HTTPException(404,'Document original introuvable pour cette facture.')
    idx=page_num-1
    from PIL import Image, ImageOps
    if src.suffix.lower()=='.pdf':
        pymupdf=importlib.import_module('pymupdf')
        with pymupdf.open(src) as doc:
            if not 0<=idx<len(doc):raise HTTPException(404,'Page introuvable.')
            pg=doc[idx]
            scale=min(2.5,2600/max(pg.rect.width,pg.rect.height,1))
            pix=pg.get_pixmap(matrix=pymupdf.Matrix(scale,scale),alpha=False)
            im=Image.frombytes('RGB',(pix.width,pix.height),pix.samples)
    else:
        with Image.open(src) as original:
            n_frames=getattr(original,'n_frames',1)
            if not 0<=idx<n_frames:raise HTTPException(404,'Page introuvable.')
            original.seek(idx)
            im=ImageOps.exif_transpose(original).convert('RGB')
    buf=io.BytesIO()
    im.save(buf,format='PNG')
    return Response(content=buf.getvalue(),media_type='image/png')


@app.get('/api/factures/{facture_id}/preuve-visuelle')
def preuve_visuelle_facture(facture_id:int,page:int=1,question:str='',reponse:str='',extrait:str=''):
    facture=exiger_facture_enregistree(facture_id)
    preuve=_extraire_preuve_visuelle_facture(
        facture,page_num=max(1,page),question=question,reponse=reponse,extrait=extrait
    )
    if preuve is None:
        return dict(disponible=False,facture_id=facture_id,page=page,boites_rouges=[])
    return preuve


@app.get('/api/traitements/{job_id}/telecharger/{kind}')
def download(job_id:str,kind:str):
    if kind not in ARTIFACTS:raise HTTPException(404,'Export inconnu.')
    run=result_folder(folder(job_id));path=run/ARTIFACTS[kind]
    if not path.is_file():raise HTTPException(404,'Ce fichier est indisponible.')
    return FileResponse(path,filename=f'{load(run/"document.json")["document_id"]}_{path.name}')
