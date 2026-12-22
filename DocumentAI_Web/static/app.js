'use strict';
const $=id=>document.getElementById(id);
let token='',selectedFile=null,currentId=null,pollTimer=null,viewVersion=0,currentDocument=null;
const states={attente:'En attente',analyse:'Analyse en cours',export:'Création du PDF',termine:'À vérifier',echec:'Échec'};
const labels={fournisseur:'Fournisseur',ice_fournisseur:'ICE fournisseur',client:'Client',ice_client:'ICE client',numero_document:'Numéro du document',date:'Date',date_echeance:'Échéance',adresse_fournisseur:'Adresse fournisseur',adresse_client:'Adresse de facturation',adresse_livraison:'Adresse de livraison',taux_tva:'Taux TVA (%)',devise:'Devise',total_ht:'Total HT',montant_tva:'TVA',total_ttc:'Total TTC',total_document:'Total (base non précisée)'};
const amountKeys=['total_ht','montant_tva','total_ttc'];
const lineLabels={designation:'Désignation',taux_tva:'TVA (%)',quantite:'Quantité',unite:'Unité',prix_unitaire:'Prix unitaire (base non précisée)',montant:'Montant (base non précisée)',hauteur_cm:'Hauteur (cm)',largeur_cm:'Largeur (cm)',prix_unitaire_ht:'Prix unitaire HT',montant_ht:'Montant HT',prix_unitaire_ttc:'Prix unitaire TTC',montant_ttc:'Montant TTC',page:'Page'};
function node(tag,text,className){const e=document.createElement(tag);if(text!==undefined)e.textContent=text;if(className)e.className=className;return e;}
const ALL_SECTIONS=['hybrid-rag','upload-view','progress-view','result-view','saved-invoices','dashboard-view'];
function showSection(targetId,crumb){
 if(!ALL_SECTIONS.includes(targetId))return;
 for(const id of ALL_SECTIONS){const el=$(id);if(el)el.classList.toggle('hidden',id!==targetId);}
 const pillTarget=(targetId==='progress-view'||targetId==='result-view')?'upload-view':targetId;
 let activeLabel=null;
 for(const btn of document.querySelectorAll('.nav-pill')){
  const on=btn.dataset.section===pillTarget;
  btn.classList.toggle('active',on);
  if(on)activeLabel=btn.textContent.trim();
 }
 const bc=$('breadcrumb');
 if(bc)bc.textContent=crumb||activeLabel||bc.textContent;
}
function show(view){showSection(view+'-view');}
function format(value){if(value===null||value===undefined||value==='')return '—';if(typeof value==='number')return new Intl.NumberFormat('fr-FR',{maximumFractionDigits:2}).format(value);return String(value);}
async function api(url,options={}){const r=await fetch(url,options);if(!r.ok){let msg;try{msg=(await r.json()).detail;}catch{msg='Le serveur est indisponible.';}throw new Error(typeof msg==='string'?msg:'La demande a été refusée.');}return r.json();}
function setFile(file){selectedFile=file;$('drop-title').textContent=file?file.name:'Déposez votre document ici';$('file-info').textContent=file?`${(file.size/1024/1024).toFixed(2)} Mo · prêt à être importé`:'ou choisissez un fichier sur votre ordinateur';$('submit').disabled=!file;$('upload-error').classList.add('hidden');}
function reset(){viewVersion++;clearTimeout(pollTimer);currentId=null;currentDocument=null;localStorage.removeItem('documentai_active');$('file').value='';setFile(null);$('breadcrumb').textContent='Nouveau document';show('upload');refreshHistory();}
async function refreshHistory(){try{const items=await api('/api/traitements');const history=$('history');history.replaceChildren();if(!items.length){history.append(node('p','Aucun document pour le moment.','muted'));return;}for(const job of items){const b=node('button',undefined,'history-item'+(job.id===currentId?' active':''));b.type='button';b.append(node('strong',job.nom_fichier));const meta=node('small');meta.append(node('span',states[job.etat]||job.etat),node('span',new Date(job.created_at).toLocaleDateString('fr-FR',{day:'2-digit',month:'short'})));b.append(meta);b.onclick=()=>openJob(job.id);history.append(b);}}catch(e){$('history').replaceChildren(node('p','Historique indisponible.','muted'));}}
function progress(job){show('progress');$('progress-name').textContent=job.nom_fichier||'Document importé';$('progress-message').textContent=job.message||'Traitement en cours…';$('progress-error').classList.add('hidden');$('back-after-error').classList.add('hidden');document.querySelector('.spinner').classList.remove('hidden');for(const id of ['step-upload','step-analysis','step-export'])$(id).classList.remove('on');$('step-upload').classList.add('on');if(['analyse','export'].includes(job.etat))$('step-analysis').classList.add('on');if(job.etat==='export')$('step-export').classList.add('on');if(job.etat==='echec'){document.querySelector('.spinner').classList.add('hidden');$('progress-error').textContent=job.message;$('progress-error').classList.remove('hidden');$('back-after-error').classList.remove('hidden');}}
async function openJob(id){const version=++viewVersion;clearTimeout(pollTimer);currentId=id;localStorage.setItem('documentai_active',id);$('breadcrumb').textContent='Traitement du document';show('progress');$('progress-name').textContent='Chargement du résultat…';refreshHistory();poll(id,version);}
async function poll(id,version,errors=0){try{const job=await api(`/api/traitements/${id}`);if(version!==viewVersion)return;if(job.etat==='termine'){const result=await api(`/api/traitements/${id}/resultat`);if(version!==viewVersion)return;renderResult(id,job,result);refreshHistory();return;}progress(job);if(job.etat==='echec'){refreshHistory();return;}pollTimer=setTimeout(()=>poll(id,version),2000);}catch(e){if(version!==viewVersion)return;if(errors<4){$('progress-message').textContent='Connexion interrompue. Nouvelle tentative…';pollTimer=setTimeout(()=>poll(id,version,errors+1),3000);}else{progress({etat:'echec',message:e.message});}}}
function setTab(name){for(const b of document.querySelectorAll('[data-tab]'))b.setAttribute('aria-selected',String(b.dataset.tab===name));for(const tab of ['fields','articles','alerts','json'])$('tab-'+tab).classList.toggle('hidden',tab!==name);}
let ocrOverlayActive=false,ocrOverlayData=null,ocrCurrentPageIdx=0,ocrSelectedField=null,currentJobMeta=null;
function renderStandardSourcePreview(id,job){
 const preview=$('source-preview');preview.replaceChildren();
 const base=`/api/traitements/${id}`;
 $('open-source').href=base+'/source';
 if(job.nom_fichier.toLowerCase().endsWith('.pdf')){const iframe=document.createElement('iframe');iframe.src=base+'/source';iframe.title='Aperçu du document original';preview.append(iframe);}
 else{const img=document.createElement('img');img.src=base+'/source';img.alt='Document original importé';preview.append(img);}
}
function renderOcrOverlayPage(){
 const preview=$('source-preview');preview.replaceChildren();
 if(!ocrOverlayData||!ocrOverlayData.pages||!ocrOverlayData.pages.length){
  preview.append(node('p','Aucune boîte OCR enregistrée pour ce document.','muted'));
  return;
 }
 const page=ocrOverlayData.pages[ocrCurrentPageIdx]||ocrOverlayData.pages[0];
 if($('ocr-page-label'))$('ocr-page-label').textContent=`Page ${page.page} / ${ocrOverlayData.pages.length}`;
 if($('ocr-prev-page'))$('ocr-prev-page').disabled=ocrCurrentPageIdx<=0;
 if($('ocr-next-page'))$('ocr-next-page').disabled=ocrCurrentPageIdx>=ocrOverlayData.pages.length-1;
 const langSel=$('ocr-lang-select');
 if(langSel){
  langSel.replaceChildren();
  for(const l of page.langues_disponibles||[page.langue]){const opt=node('option',l==='ar'?'OCR Arabe (AR)':'OCR Français (FR)');opt.value=l;if(l===page.langue)opt.selected=true;langSel.append(opt);}
 }
 const stage=node('div',undefined,'ocr-stage');
 const img=document.createElement('img');
 img.src=`/api/traitements/${currentId}/page/${page.page}/image`;
 img.alt=`Page ${page.page} avec zones OCR`;
 stage.append(img);
 const layer=node('div',undefined,'ocr-boxes-layer');
 const info=$('ocr-hover-info');
 for(const b of page.blocs||[]){
  const [x1,y1,x2,y2]=b.bbox_rel;
  const linked=Array.isArray(b.champs)&&b.champs.length>0;
  const isSelected=ocrSelectedField&&linked&&b.champs.includes(ocrSelectedField);
  const cls=['ocr-box',linked?'ocr-box-linked':'',isSelected?'ocr-box-selected':''].filter(Boolean).join(' ');
  const box=node('button',undefined,cls);
  box.type='button';
  box.style.left=(x1*100).toFixed(3)+'%';
  box.style.top=(y1*100).toFixed(3)+'%';
  box.style.width=Math.max(0.6,(x2-x1)*100).toFixed(3)+'%';
  box.style.height=Math.max(0.6,(y2-y1)*100).toFixed(3)+'%';
  const champsTxt=linked?b.champs.map(k=>labels[k]||k).join(', '):'Texte OCR';
  const confTxt=b.score!=null?` · confiance ${Math.round(b.score*100)} %`:'';
  box.title=`${champsTxt}${confTxt} : ${b.texte}`;
  const showInfo=()=>{if(info)info.textContent=`[${champsTxt}${confTxt}] ${b.texte}`;};
  box.onmouseenter=showInfo;
  box.onclick=showInfo;
  layer.append(box);
 }
 stage.append(layer);
 preview.append(stage);
}
async function loadOcrOverlay(lang='auto'){
 if(!currentId)return;
 const preview=$('source-preview');preview.replaceChildren(node('p','Chargement des zones OCR…','muted'));
 try{
  ocrOverlayData=await api(`/api/traitements/${currentId}/ocr-blocs?lang=${encodeURIComponent(lang)}`);
  ocrCurrentPageIdx=Math.min(ocrCurrentPageIdx,Math.max(0,(ocrOverlayData.pages||[]).length-1));
  renderOcrOverlayPage();
 }catch(error){
  preview.replaceChildren(node('p',error.message||'Zones OCR indisponibles.','muted'));
 }
}
let dashWorkflowFilter='tous',lastDashboardData=null;
const wfLabels={a_confirmer:'À confirmer',confirmee:'Confirmée',reglee:'Réglée',litige:'En litige'};
async function updateInvoiceWorkflow(factureId,etat){
 const status=$('dashboard-status');
 if(status)status.textContent='Mise à jour du statut métier en cours…';
 try{
  const res=await api(`/api/factures/${encodeURIComponent(factureId)}/workflow`,{
   method:'POST',
   headers:{'Content-Type':'application/json','X-DocumentAI-Token':token},
   body:JSON.stringify({etat_paiement:etat}),
  });
  await refreshDashboard();
  if(status)status.textContent=res.message||'Statut mis à jour.';
 }catch(error){
  if(status)status.textContent=error.message||'Impossible de mettre à jour le statut.';
 }
}
function renderDashboardActionsTable(actions){
 const table=$('dash-actions-table');if(!table)return;
 table.replaceChildren();
 const filtrees=dashWorkflowFilter==='tous'?actions:actions.filter(a=>a.etat_paiement===dashWorkflowFilter);
 if(!filtrees.length){
  table.append(node('caption','Aucune facture dans cette catégorie.'));
  return;
 }
 const thead=node('thead'),hr=node('tr');
 for(const h of ['Facture','Fournisseur','Échéance','Montant TTC','État métier','Décision rapide'])hr.append(node('th',h));
 thead.append(hr);table.append(thead);
 const tbody=node('tbody');
 for(const a of filtrees){
  const tr=node('tr');
  const tdNum=node('td');
  const openLink=node('button',a.numero_document||`Facture #${a.facture_id}`,'text-button');openLink.type='button';openLink.dir='auto';
  openLink.onclick=()=>{clearTimeout(pollTimer);viewVersion++;showSection('saved-invoices');openInvoice(a.facture_id);};
  tdNum.append(openLink);
  if(a.est_doublon)tdNum.append(node('span','Doublon RF','wf-badge wf-litige'));
  tr.append(tdNum);

  const tdFourn=node('td',a.fournisseur||'—');tdFourn.dir='auto';tr.append(tdFourn);

  const tdEch=node('td');
  const echTxt=a.date_echeance||'—';
  tdEch.append(node('span',echTxt,'mono'));
  if(a.en_retard)tdEch.append(node('span','Échue','wf-badge wf-litige'));
  tr.append(tdEch);

  const tdMontant=node('td',a.total_ttc!=null?`${a.total_ttc} ${a.devise||''}`.trim():'—','numeric-cell');
  tr.append(tdMontant);

  const tdEtat=node('td');
  tdEtat.append(node('span',wfLabels[a.etat_paiement]||a.etat_paiement,'wf-badge wf-'+a.etat_paiement));
  if(a.date_reglement)tdEtat.append(node('small',` · ${a.date_reglement}`,'muted mono'));
  tr.append(tdEtat);

  const tdAct=node('td',undefined,'wf-actions-cell');
  if(a.etat_paiement!=='confirmee'&&a.etat_paiement!=='reglee'){
   const bConf=node('button','✓ Confirmer','secondary btn-sm');bConf.type='button';
   bConf.onclick=()=>updateInvoiceWorkflow(a.facture_id,'confirmee');
   tdAct.append(bConf);
  }
  if(a.etat_paiement!=='reglee'){
   const bReg=node('button','Réglée','primary btn-sm');bReg.type='button';
   bReg.onclick=()=>updateInvoiceWorkflow(a.facture_id,'reglee');
   tdAct.append(bReg);
  }else{
   const bReopen=node('button','Rouvrir','secondary btn-sm');bReopen.type='button';
   bReopen.onclick=()=>updateInvoiceWorkflow(a.facture_id,'confirmee');
   tdAct.append(bReopen);
  }
  if(a.etat_paiement!=='litige'){
   const bLit=node('button','Litige','danger btn-sm');bLit.type='button';
   bLit.onclick=()=>updateInvoiceWorkflow(a.facture_id,'litige');
   tdAct.append(bLit);
  }
  tr.append(tdAct);
  tbody.append(tr);
 }
 table.append(tbody);
}
async function refreshDashboard(){
 const status=$('dashboard-status');if(!status)return;
 status.textContent='Chargement du tableau de bord…';
 try{
  const d=await api('/api/dashboard');
  lastDashboardData=d;
  const r=d.resume||{};
  const sd=d.suivi_decision||{};
  const cpt=sd.compteurs||{a_confirmer:0,confirmee:0,reglee:0,litige:0};
  if($('dash-kpi-factures'))$('dash-kpi-factures').textContent=String(r.nombre_factures??0);
  if($('dash-kpi-lignes'))$('dash-kpi-lignes').textContent=`${r.nombre_lignes??0} ligne(s) d’articles`;
  if($('dash-kpi-confirmation'))$('dash-kpi-confirmation').textContent=`${sd.taux_confirmation_pct??0} %`;
  if($('dash-kpi-reglement'))$('dash-kpi-reglement').textContent=`${sd.taux_reglement_pct??0} %`;
  if($('dash-kpi-doublons'))$('dash-kpi-doublons').textContent=String(r.nombre_doublons_detectes??0);

  // Recommandations decisionnelles
  const recoBox=$('dash-recommendations');
  if(recoBox){
   recoBox.replaceChildren();
   for(const rec of sd.recommandations||[]){
    const card=node('div',undefined,'dash-reco-card dash-reco-'+(rec.niveau||'info'));
    card.append(node('strong',rec.titre),node('p',rec.detail));
    recoBox.append(card);
   }
  }

  // Barre segmentee et 4 cartes tresorerie par etat metier
  const wfBar=$('dash-workflow-bar');
  if(wfBar){
   wfBar.replaceChildren();
   const tot=Math.max(r.nombre_factures||0,1);
   for(const [cle,cls] of [['reglee','seg-reglee'],['confirmee','seg-confirmee'],['a_confirmer','seg-a_confirmer'],['litige','seg-litige']]){
    const n=cpt[cle]||0;if(!n)continue;
    const seg=node('div',undefined,'wf-seg '+cls);
    seg.style.width=((n/tot)*100).toFixed(1)+'%';
    seg.title=`${wfLabels[cle]} : ${n} facture(s) (${Math.round((n/tot)*100)} %)`;
    wfBar.append(seg);
   }
  }
  const wfCards=$('dash-workflow-cards');
  if(wfCards){
   wfCards.replaceChildren();
   const mpe=sd.montants_par_etat||{};
   const fmtMontants=cle=>{
    const parts=Object.entries(mpe).map(([dev,v])=>`${v[cle]||'0'} ${dev}`);
    return parts.length?parts.join(' · '):'0';
   };
   const cardsSpec=[
    ['a_confirmer','À confirmer',cpt.a_confirmer||0,fmtMontants('a_confirmer'),'En attente de revue comptable'],
    ['confirmee','Confirmées · À payer',cpt.confirmee||0,fmtMontants('confirmee'),'Engagements prêts au règlement'],
    ['reglee','Réglées (Payées)',cpt.reglee||0,fmtMontants('reglee'),`Taux de règlement : ${sd.taux_reglement_pct??0} %`],
    ['litige','En litige / Risque',cpt.litige||0,fmtMontants('litige'),`Doublons à risque : ${fmtMontants('risque_doublons')}`],
   ];
   for(const [cle,titre,nb,montant,note] of cardsSpec){
    const card=node('div',undefined,'wf-stat-card wf-card-'+cle);
    card.append(node('small',titre),node('strong',`${nb} facture(s)`,'mono'),node('span',montant,'wf-amount mono'),node('em',note,'muted'));
    wfCards.append(card);
   }
  }

  renderDashboardActionsTable(sd.actions_prioritaires||[]);

  const devBox=$('dash-devises');
  if(devBox){
   devBox.replaceChildren();
   for(const [dev,agg] of Object.entries(d.par_devise||{})){
    const card=node('div',undefined,'rag-calc-card');
    card.append(node('strong',`${dev} · ${agg.nombre_factures} facture(s)`));
    for(const [k,v] of [['Total HT',agg.total_ht],['TVA',agg.montant_tva],['Total TTC',agg.total_ttc],['Moyenne TTC',agg.moyenne_ttc]])if(v!=null)card.append(node('span',`${k} : ${v} ${dev}`));
    devBox.append(card);
   }
  }
  const mBox=$('dash-monthly-chart');
  if(mBox){
   mBox.replaceChildren();
   const rows=d.par_mois||[];
   if(!rows.length){mBox.append(node('p','Aucune donnée mensuelle disponible.','muted'));}
   else{
    const maxVal=Math.max(...rows.map(x=>parseFloat(x.total_ttc)||0),1);
    for(const item of rows){
     const col=node('div',undefined,'vbar-col');
     const val=parseFloat(item.total_ttc)||0;
     col.append(node('span',format(val),'vbar-val mono'));
     const track=node('div',undefined,'vbar-track');
     const fill=node('div',undefined,'vbar-fill');
     fill.style.height=Math.max(6,Math.round((val/maxVal)*100))+'%';
     fill.title=`${item.mois} (${item.devise}) : ${item.total_ttc} · ${item.nombre} facture(s)`;
     track.append(fill);col.append(track);
     col.append(node('span',item.mois,'vbar-label mono'));
     mBox.append(col);
    }
   }
  }
  const sBox=$('dash-suppliers-chart');
  if(sBox){
   sBox.replaceChildren();
   const rows=d.top_fournisseurs||[];
   if(!rows.length){sBox.append(node('p','Aucun fournisseur enregistré.','muted'));}
   else{
    const maxVal=Math.max(...rows.map(x=>parseFloat(x.total_ttc)||0),1);
    for(const item of rows){
     const row=node('div',undefined,'hbar-row');
     const head=node('div',undefined,'hbar-head');
     const name=node('strong',item.fournisseur);name.dir='auto';
     const pctTxt=item.part_pct!=null?` · ${item.part_pct} %`:'';
     head.append(name,node('span',`${item.total_ttc} ${item.devise} (${item.nombre})${pctTxt}`,'mono muted'));
     row.append(head);
     const track=node('div',undefined,'hbar-track');
     const fill=node('div',undefined,'hbar-fill');
     const val=parseFloat(item.total_ttc)||0;
     fill.style.width=Math.max(4,Math.round((val/maxVal)*100))+'%';
     track.append(fill);row.append(track);
     sBox.append(row);
    }
   }
  }
  const dupList=$('dash-duplicates-list');
  if(dupList){
   dupList.replaceChildren();
   const paires=d.doublons_paires||[];
   if(!paires.length){dupList.append(node('li','Aucun doublon suspect dans la base SQLite (RandomForest).','muted'));}
   else{
    for(const p of paires){
     const li=node('li',undefined,'duplicate-item');
     const head=node('div',undefined,'duplicate-item-head');
     head.append(node('strong',`${p.pourcentage} % · #${p.facture_a_id} ↔ #${p.facture_b_id} · ${p.numero_document||'Sans numéro'}`));
     const btn=node('button','Inspecter','secondary');btn.type='button';
     btn.onclick=()=>{clearTimeout(pollTimer);viewVersion++;showSection('saved-invoices');openInvoice(p.facture_b_id);};
     head.append(btn);li.append(head);
     const info=node('p',`${p.fournisseur||''} · ${(p.raisons||[]).slice(0,2).join(' · ')}`,'duplicate-reasons');info.dir='auto';
     li.append(info);dupList.append(li);
    }
   }
  }
  const hGrid=$('dash-health-grid');
  if(hGrid&&d.sante){
   hGrid.replaceChildren();
   const s=d.sante;
   const badges=[
    ['SQLite WAL',s.sqlite?.disponible?`${s.sqlite.nombre_factures} factures`:'Absent',Boolean(s.sqlite?.disponible)],
    ['FAISS bge-m3',s.faiss?.index_disponible?`${s.faiss.nombre_vecteurs} vecteurs`:'À indexer',Boolean(s.faiss?.index_disponible)],
    ['RF Doublons',s.ml_doublons?.disponible?`F1 ${(s.ml_doublons.f1*100).toFixed(0)} %`:'Indisponible',Boolean(s.ml_doublons?.disponible)],
    ['RF Re-ranker',s.ml_reranker_rag?.disponible?`MRR ${(s.ml_reranker_rag.mrr*100).toFixed(1)} %`:'Indisponible',Boolean(s.ml_reranker_rag?.disponible)],
    ['Gemini API',s.gemini?.configure?(s.gemini.modele||'Actif'):'Hors-ligne',Boolean(s.gemini?.configure)],
    ['Ollama local',s.ollama?.modele||'qwen2.5vl:3b',true],
   ];
   for(const [k,v,ok] of badges){
    const b=node('div',undefined,'health-pill '+(ok?'health-ok':'health-warn'));
    b.append(node('small',k),node('strong',v,'mono'));
    hGrid.append(b);
   }
  }
  const echList=$('dash-echeances-list');
  if(echList){
   echList.replaceChildren();
   const echs=d.echeances||[];
   if(!echs.length){echList.append(node('li','Aucune date d’échéance enregistrée.','muted'));}
   else{
    for(const e of echs){
     const li=node('li',undefined,e.en_retard?'ech-late':'');
     li.append(node('span',`${e.date_echeance} · ${e.numero_document||'#'+e.facture_id} · ${e.fournisseur||''}`,'mono'));
     const badgeTxt=e.etat_paiement==='reglee'?'Réglée':(e.en_retard?'Échue':'À venir');
     const badgeCls=e.etat_paiement==='reglee'?'wf-badge wf-reglee':(e.en_retard?'badge-danger':'badge-soft');
     li.append(node('span',badgeTxt,badgeCls));
     echList.append(li);
    }
   }
  }
  status.textContent='Cockpit décisionnel à jour depuis SQLite et les modèles RandomForest.';
 }catch{status.textContent='Tableau de bord indisponible.';}
}
for(const tab of document.querySelectorAll('[data-wf-filter]')){
 tab.onclick=()=>{
  dashWorkflowFilter=tab.dataset.wfFilter||'tous';
  for(const other of document.querySelectorAll('[data-wf-filter]'))other.classList.toggle('active',other===tab);
  if(lastDashboardData&&lastDashboardData.suivi_decision)renderDashboardActionsTable(lastDashboardData.suivi_decision.actions_prioritaires||[]);
 };
}
function renderResult(id,job,result){const d=result.document,c=result.controles;currentDocument=d;currentJobMeta=job;ocrOverlayActive=false;ocrOverlayData=null;ocrCurrentPageIdx=0;ocrSelectedField=null;if($('ocr-overlay-bar'))$('ocr-overlay-bar').classList.add('hidden');if($('toggle-ocr-overlay'))$('toggle-ocr-overlay').textContent='Afficher les zones OCR';show('result');$('breadcrumb').textContent='Résultat';$('result-title').textContent=job.nom_fichier;$('document-id').textContent=d.document_id;$('review-status').textContent=d.statut==='partiel'?'Résultat partiel':'À vérifier';$('metric-type').textContent=d.type_document==='inconnu'?'Non identifié':d.type_document==='devis'?'Devis':'Facture';$('metric-pages').textContent=(d.pages_traitees||[]).length;$('metric-lines').textContent=(d.lignes||[]).length;$('metric-total').textContent=(d.total_ttc??d.total_document)==null?'Non extrait':format(d.total_ttc??d.total_document)+' '+(d.devise||'');if($('metric-total-label'))$('metric-total-label').textContent=d.total_ttc==null?'Total (base non précisée)':'Total TTC';
const base=`/api/traitements/${id}`;for(const [el,kind] of [['download-json','json'],['download-pdf','pdf'],['download-controls','controles'],['download-proofs','preuves'],['download-text','texte']])$(el).href=base+'/telecharger/'+kind;
$('download-pdf').classList.toggle('hidden',!job.pdf_disponible);
const numericLineKeys=new Set(['quantite','prix_unitaire','montant','hauteur_cm','largeur_cm','prix_unitaire_ht','montant_ht','prix_unitaire_ttc','montant_ttc','taux_tva','page']);
const fields=$('fields-list');fields.replaceChildren();for(const [key,label] of Object.entries(labels)){const row=node('div',undefined,(amountKeys.includes(key)?'field-amount ':'')+'field-clickable');row.onclick=()=>{if(ocrOverlayActive){ocrSelectedField=key;renderOcrOverlayPage();}};row.append(node('dt',label));const value=node('dd');if(amountKeys.includes(key)){const input=node('input');input.type='text';input.inputMode='decimal';input.id='amount-'+key;input.name=key;input.setAttribute('aria-label',label);input.value=d[key]==null?'':String(d[key]).replace('.',',');input.addEventListener('input',()=>{$('amounts-status').textContent='Modifications non validées';});value.append(input);}else{value.textContent=format(d[key]);value.className=d[key]==null?'missing':'';}value.dir='auto';row.append(value);fields.append(row);}
$('amounts-status').textContent=result.montants_validation?'Montants validés · '+new Date(result.montants_validation.validated_at).toLocaleString('fr-FR'): 'Montants à vérifier';
renderStandardSourcePreview(id,job);
const lines=d.lignes||[],keys=Object.keys(lineLabels).filter(k=>['designation','quantite','page'].includes(k)||lines.some(l=>l[k]!=null));const table=$('articles-table');table.replaceChildren();if(lines.length){const thead=node('thead'),tr=node('tr');keys.forEach(k=>tr.append(node('th',lineLabels[k],numericLineKeys.has(k)?'numeric-cell':'')));thead.append(tr);table.append(thead);const body=node('tbody');for(const line of lines){const row=node('tr');for(const key of keys){const cls=[line[key]==null?'missing':'',numericLineKeys.has(key)?'numeric-cell':''].filter(Boolean).join(' ');const cell=node('td',format(line[key]),cls);cell.dir='auto';row.append(cell);}body.append(row);}table.append(body);}else{const caption=node('caption','Aucune ligne structurée extraite. Consultez les alertes et le texte OCR.');table.append(caption);}
$('article-count').textContent=lines.length;const alerts=[...(c.alertes||[])];if(result.controles_avances&&Array.isArray(result.controles_avances.alertes)){for(const al of result.controles_avances.alertes)if(!alerts.includes(al))alerts.unshift(al);}if(job.avertissement_pdf)alerts.push(job.avertissement_pdf);if(job.sauvegarde && job.sauvegarde.etat==='echec')alerts.push(job.sauvegarde.message);const dupBox=$('duplicate-banner'),dupList=$('duplicate-matches'),dupSum=$('duplicate-summary');if(dupBox&&dupList&&dupSum){dupList.replaceChildren();const dupData=result.doublons;const matches=dupData&&Array.isArray(dupData.doublons)?dupData.doublons:[];if(dupData&&dupData.doublon_detecte&&matches.length){dupBox.classList.remove('hidden');dupSum.textContent=`${matches.length} facture(s) similaire(s) détectée(s) dans SQLite (modèle RandomForest).`;for(const m of matches){alerts.unshift(`Doublon probable (${m.pourcentage} % — RandomForest) avec la facture #${m.facture_id} (${m.numero_document||'sans numéro'}).`);const li=node('li',undefined,'duplicate-item');const head=node('div',undefined,'duplicate-item-head');head.append(node('strong',`${m.pourcentage} % · Facture #${m.facture_id} · ${m.numero_document||'Sans numéro'}`));const meta=[m.fournisseur,m.date_facture,m.total_ttc!=null?`${m.total_ttc} ${m.devise||''}`.trim():null].filter(Boolean).join(' · ');const metaEl=node('span',meta,'muted');metaEl.dir='auto';head.append(metaEl);const openBtn=node('button','Consulter la facture','secondary');openBtn.type='button';openBtn.onclick=()=>{clearTimeout(pollTimer);viewVersion++;showSection('saved-invoices');openInvoice(m.facture_id);};head.append(openBtn);li.append(head);const why=node('p',(m.raisons||[]).join(' · '),'duplicate-reasons');why.dir='auto';li.append(why);dupList.append(li);}}else{dupBox.classList.add('hidden');dupSum.textContent='';}}$('alert-count').textContent=alerts.length;const list=$('alerts-list');list.replaceChildren();for(const a of alerts.length?alerts:['Aucune alerte enregistrée. Vérifiez les valeurs avec le document original.'])list.append(node('li',a));$('json-output').textContent=JSON.stringify(d,null,2);setTab('fields');}
$('amounts-form').addEventListener('submit',async e=>{
 e.preventDefault();const id=currentId,version=viewVersion;const button=$('validate-amounts');button.disabled=true;
 const inputs=amountKeys.map(key=>$('amount-'+key));
 const amounts=Object.fromEntries(amountKeys.map((key,index)=>[key,inputs[index].value]));
 inputs.forEach(input=>input.disabled=true);
 try{
  const saved=await api(`/api/traitements/${id}/valider-montants`,{method:'POST',headers:{'Content-Type':'application/json','X-DocumentAI-Token':token},body:JSON.stringify(amounts)});
  if(version!==viewVersion)return;
  Object.assign(currentDocument,saved.montants);
  $('json-output').textContent=JSON.stringify(currentDocument,null,2);
  $('metric-total').textContent=format(currentDocument.total_ttc)+' '+(currentDocument.devise||'');
  $('metric-total-label').textContent='Total TTC';
  $('amounts-status').textContent='Montants validés · '+new Date(saved.validated_at).toLocaleString('fr-FR');
 }catch(error){if(version===viewVersion)$('amounts-status').textContent=error.message;}
 finally{button.disabled=false;inputs.forEach(input=>input.disabled=false);}
});
$('file').addEventListener('change',e=>setFile(e.target.files[0]||null));
for(const event of ['dragenter','dragover'])$('dropzone').addEventListener(event,e=>{e.preventDefault();$('dropzone').classList.add('dragging');});
for(const event of ['dragleave','drop'])$('dropzone').addEventListener(event,e=>{e.preventDefault();$('dropzone').classList.remove('dragging');if(event==='drop')setFile(e.dataTransfer.files[0]||null);});
$('upload-form').addEventListener('submit',async e=>{e.preventDefault();if(!selectedFile)return;const error=$('upload-error');error.classList.add('hidden');if(selectedFile.size>25*1024*1024){error.textContent='Le fichier dépasse 25 Mo.';error.classList.remove('hidden');return;}$('submit').disabled=true;$('submit').textContent='Importation…';try{const data=new FormData();data.append('file',selectedFile);data.append('lang',$('lang').value);data.append('sans_llm',String($('sans-llm').checked));const job=await api('/api/traitements',{method:'POST',headers:{'X-DocumentAI-Token':token},body:data});await openJob(job.id);}catch(e){error.textContent=e.message;error.classList.remove('hidden');}finally{$('submit').disabled=!selectedFile;$('submit').textContent='Analyser le document →';}});
$('new-document').onclick=reset;$('back-after-error').onclick=reset;$('refresh-history').onclick=refreshHistory;for(const b of document.querySelectorAll('[data-tab]'))b.onclick=()=>setTab(b.dataset.tab);
$('copy-json').onclick=async()=>{try{await navigator.clipboard.writeText(JSON.stringify(currentDocument,null,2));$('copy-json').textContent='Copié';setTimeout(()=>$('copy-json').textContent='Copier le JSON',1800);}catch{$('copy-json').textContent='Sélectionnez le texte pour le copier';}};
async function refreshRagStatus(){
 try{
  const s=await api('/api/rag/statut');
  const el=$('rag-index-status');
  if(el)el.textContent=`Base SQLite : ${s.nombre_factures_base} facture(s) · Index FAISS (${s.modele}) : ${s.nombre_vecteurs} vecteur(s) (${s.nombre_factures_indexees} facture(s) indexée(s)).`;
  if($('kpi-factures'))$('kpi-factures').textContent=String(s.nombre_factures_base??'—');
  if($('kpi-vecteurs'))$('kpi-vecteurs').textContent=String(s.nombre_vecteurs??'—');
  if($('kpi-modele')&&s.modele)$('kpi-modele').textContent=s.modele;
 }catch{}
}
let ragMetricsOpen=false;
if($('rag-rf-metrics-btn'))$('rag-rf-metrics-btn').onclick=async()=>{
 const panel=$('rag-rf-metrics-panel'),el=$('rag-index-status');if(!panel)return;
 if(ragMetricsOpen){ragMetricsOpen=false;panel.classList.add('hidden');return;}
 ragMetricsOpen=true;panel.classList.remove('hidden');panel.replaceChildren(node('p','Chargement des métriques du Re-ranker RandomForest…','muted'));
 try{
  const m=await api('/api/ml/rag/metriques');
  panel.replaceChildren();
  const ds=m.dataset||{};
  panel.append(node('p',`${m.modele} · Validation croisée GroupKFold (5 folds, ${ds.nb_requetes||0} requêtes / ${ds.nb_couples_total||0} couples).`,'muted'));
  const table=node('table'),thead=node('thead'),tr=node('tr');
  for(const h of ['Modèle de classement','MRR','NDCG@3','Précision@1','Rappel@3','ROC-AUC'])tr.append(node('th',h));
  thead.append(tr);table.append(thead);
  const tbody=node('tbody');
  const noms={faiss_seul:'FAISS seul (cosinus)',fusion_statique:'Fusion statique (0.70 / 0.25 / 0.15)',logistic_regression:'Régression Logistique',random_forest:'RandomForest Re-ranker (actif)'};
  const pct=v=>v==null?'—':`${(v*100).toFixed(1)} %`;
  for(const [cle,lib] of Object.entries(noms)){
   const s=(m.comparaison_modeles||{})[cle];if(!s)continue;
   const row=node('tr');
   for(const val of [lib,pct(s.mrr),pct(s.ndcg_at_3),pct(s.precision_at_1),pct(s.recall_at_3),pct(s.roc_auc)])row.append(node('td',val));
   tbody.append(row);
  }
  table.append(tbody);panel.append(table);
  const imps=Object.entries(m.importances_variables||{}).slice(0,5).map(([k,v])=>`${k} (${(v*100).toFixed(1)} %)`).join(' · ');
  if(imps)panel.append(node('p','Variables les plus influentes : '+imps,'muted'));
 }catch{
  ragMetricsOpen=false;panel.replaceChildren();panel.classList.add('hidden');
  if(el)el.textContent='Métriques Re-ranker RandomForest indisponibles.';
 }
};
if($('rag-reindex'))$('rag-reindex').onclick=async()=>{
 const btn=$('rag-reindex'),el=$('rag-index-status');btn.disabled=true;
 if(el)el.textContent='Indexation vectorielle en cours (BAAI/bge-m3 + FAISS)…';
 try{
  const res=await api('/api/rag/indexer',{method:'POST',headers:{'Content-Type':'application/json','X-DocumentAI-Token':token},body:JSON.stringify({forcer:false})});
  if(el)el.textContent=`Index ${res.etat} : ${res.nombre_vecteurs} vecteur(s) pour ${res.nombre_factures} facture(s).`;
  if($('kpi-factures'))$('kpi-factures').textContent=String(res.nombre_factures??'—');
  if($('kpi-vecteurs'))$('kpi-vecteurs').textContent=String(res.nombre_vecteurs??'—');
 }catch(error){if(el)el.textContent=error.message;}
 finally{btn.disabled=false;}
};
for(const btn of document.querySelectorAll('.rag-example'))btn.onclick=()=>{$('global-rag-query').value=btn.dataset.q;$('global-rag-form').requestSubmit();};
function renderFormattedRagAnswer(container,texte){
 container.replaceChildren();
 const brut=(texte||'').trim();if(!brut)return;
 const lignes=brut.split(/\r?\n/).map(l=>l.trim()).filter(Boolean);
 let ul=null;
 for(const ligne of lignes){
  const m=ligne.match(/^[-•*]\s+(.*)$/);
  if(m){
   if(!ul){ul=node('ul',undefined,'rag-answer-list');container.append(ul);}
   const li=node('li',undefined);li.dir='auto';
   const idx=m[1].indexOf(':');
   if(idx>0&&idx<42){
    li.append(node('strong',m[1].slice(0,idx+1)+' '),node('span',m[1].slice(idx+1).trim()));
   }else{li.textContent=m[1];}
   ul.append(li);
  }else{
   ul=null;
   const p=node('p',ligne,'rag-answer-lead');p.dir='auto';container.append(p);
  }
 }
}
function buildRagSourceItem(s){
 const li=node('li',undefined,s.citee?'rag-source-cited':'rag-source-extra');
 const head=node('div',undefined,'rag-source-head');
 const left=node('div',undefined,'rag-source-title');
 const tag=node('span',s.citee?`${s.id} · CITÉ`:`${s.id} · EXTRAIT`,s.citee?'rag-pill-cited':'rag-pill-muted');
 left.append(tag);
 left.append(node('strong',s.numero_document||'Facture #'+s.facture_id));
 if(s.score_reranker!=null)left.append(node('span',`RF ${Math.round(s.score_reranker*100)} %`,'rag-pill-rf mono'));
 head.append(left);
 const openBtn=node('button','Ouvrir la facture','secondary btn-sm');openBtn.type='button';
 openBtn.onclick=()=>{clearTimeout(pollTimer);viewVersion++;showSection('saved-invoices');openInvoice(s.facture_id);if($('invoice-detail').scrollIntoView)$('invoice-detail').scrollIntoView({behavior:'smooth'});};
 head.append(openBtn);
 li.append(head);
 const typeLabels={facture:'En-tête structuré',ligne:'Ligne article',page_ocr:'Texte OCR'};
 const meta=[s.fournisseur,s.date_facture,typeLabels[s.type_source]||s.type_source,s.page?`Page ${s.page}`:null].filter(Boolean).join(' · ');
 const metaEl=node('p',meta,'rag-source-meta muted');metaEl.dir='auto';li.append(metaEl);
 const raw=(s.extrait||'').trim();
 const compact=raw.replace(/\s+/g,' ');
 if(compact.length>210){
  const preview=node('p',compact.slice(0,210)+'…','ocr-passage ocr-preview');preview.dir='auto';li.append(preview);
  const det=node('details',undefined,'rag-raw-details');
  det.append(node('summary','Voir l’extrait complet'));
  const full=node('p',raw,'ocr-passage');full.dir='auto';det.append(full);
  li.append(det);
 }else{
  const ext=node('p',raw,'ocr-passage');ext.dir='auto';li.append(ext);
 }
 return li;
}
let ragChatHistory=[];
function buildVisualProofCard(pv){
 const card=node('div',undefined,'visual-proof-card');
 const head=node('div',undefined,'visual-proof-head');
 const title=node('div',undefined,'rag-source-title');
 title.append(node('span',`${pv.source_id||'PREUVE'} · CADRE ROUGE`,'rag-pill-red'));
 title.append(node('strong',`${pv.numero_document||'Facture #'+pv.facture_id} · Page ${pv.page||1}`));
 if(pv.score_reranker!=null)title.append(node('span',`RF ${Math.round(pv.score_reranker*100)} %`,'rag-pill-rf mono'));
 head.append(title);
 const actions=node('div',undefined,'form-inline-actions');actions.style.marginTop='0';
 let expanded=false;
 const zoomBtn=node('button','Agrandir','secondary btn-sm');zoomBtn.type='button';
 const openBtn=node('button','Ouvrir la facture','secondary btn-sm');openBtn.type='button';
 openBtn.onclick=()=>{clearTimeout(pollTimer);viewVersion++;showSection('saved-invoices');openInvoice(pv.facture_id);if($('invoice-detail').scrollIntoView)$('invoice-detail').scrollIntoView({behavior:'smooth'});};
 actions.append(zoomBtn,openBtn);
 head.append(actions);
 card.append(head);

 const hoverLine=node('p',(pv.boites_rouges||[]).length?`${pv.boites_rouges.length} zone(s) encadrée(s) en rouge sur la facture originale — survolez un cadre pour lire le texte OCR.`:'Aperçu de la facture source citée.','muted visual-proof-caption');
 hoverLine.dir='auto';
 card.append(hoverLine);

 const stageWrap=node('div',undefined,'visual-proof-wrap');
 const stage=node('div',undefined,'ocr-stage visual-proof-stage');
 const img=document.createElement('img');
 img.src=pv.image_url;
 img.alt=`Preuve visuelle sur ${pv.numero_document||'la facture'} page ${pv.page||1}`;
 stage.append(img);
 const layer=node('div',undefined,'ocr-boxes-layer');
 for(const b of pv.boites_rouges||[]){
  const [x1,y1,x2,y2]=b.bbox_rel;
  const box=node('button',undefined,'red-proof-box');
  box.type='button';
  box.style.left=(x1*100).toFixed(3)+'%';
  box.style.top=(y1*100).toFixed(3)+'%';
  box.style.width=Math.max(0.8,(x2-x1)*100).toFixed(3)+'%';
  box.style.height=Math.max(0.8,(y2-y1)*100).toFixed(3)+'%';
  box.title=b.texte||'Extrait cité';
  const show=()=>{hoverLine.textContent='Extrait encadré : '+(b.texte||'');};
  box.onmouseenter=show;box.onclick=show;
  layer.append(box);
 }
 stage.append(layer);
 stageWrap.append(stage);
 card.append(stageWrap);

 zoomBtn.onclick=()=>{
  expanded=!expanded;
  stageWrap.classList.toggle('visual-proof-expanded',expanded);
  zoomBtn.textContent=expanded?'Réduire':'Agrandir';
 };
 return card;
}
if($('rag-new-chat'))$('rag-new-chat').onclick=()=>{
 ragChatHistory=[];
 if($('global-rag-sources'))$('global-rag-sources').replaceChildren();
 if($('rag-chat-welcome'))$('rag-chat-welcome').classList.remove('hidden');
 if($('global-rag-status'))$('global-rag-status').textContent='';
 if($('global-rag-query')){$('global-rag-query').value='';if($('global-rag-query').focus)$('global-rag-query').focus();}
};
if($('global-rag-form'))$('global-rag-form').onsubmit=async e=>{
 e.preventDefault();
 const input=$('global-rag-query');
 const q=input.value.trim();if(!q)return;
 const submit=$('global-rag-submit'),status=$('global-rag-status'),thread=$('global-rag-sources');
 if($('rag-chat-welcome'))$('rag-chat-welcome').classList.add('hidden');
 if($('global-rag-results'))$('global-rag-results').classList.remove('hidden');

 // 1. Bulle utilisateur dans le fil de conversation
 const userTurn=node('div',undefined,'chat-msg chat-msg-user');
 const userBubble=node('div',undefined,'chat-bubble-user');
 const userText=node('p',q);userText.dir='auto';
 userBubble.append(userText);
 userTurn.append(userBubble);
 thread.append(userTurn);

 // 2. Carte assistant en chargement
 const botTurn=node('div',undefined,'chat-msg chat-msg-assistant');
 const botCard=node('div',undefined,'chat-card-assistant');
 const botHead=node('div',undefined,'chat-bot-head');
 botHead.append(node('strong','Assistant DocumentAI'),node('span','Analyse SQLite + FAISS + Re-ranker RF…','muted mono'));
 botCard.append(botHead);
 const botBody=node('div',undefined,'chat-bot-body');
 botBody.append(node('p','Recherche des preuves sur vos factures…','muted'));
 botCard.append(botBody);
 botTurn.append(botCard);
 thread.append(botTurn);
 if(botTurn.scrollIntoView)botTurn.scrollIntoView({behavior:'smooth',block:'nearest'});

 input.value='';
 submit.disabled=true;
 status.textContent='Recherche hybride en cours…';
 const histToSend=ragChatHistory.slice(-6);
 try{
  const res=await api('/api/rag/question',{
   method:'POST',
   headers:{'Content-Type':'application/json','X-DocumentAI-Token':token},
   body:JSON.stringify({question:q,historique:histToSend}),
  });
  status.textContent=res.message||'';
  botHead.replaceChildren(
   node('strong','Assistant DocumentAI'),
   node('span',res.etat==='conversation'?'Conversation directe':(res.filtres_appliques&&res.filtres_appliques.numero_document?`Contexte : ${res.filtres_appliques.numero_document}`:'SQLite + FAISS + RF Re-ranker'),'muted mono')
  );
  botBody.replaceChildren();

  // Reponse principale formatee
  const ansBox=node('div',undefined,'rag-answer');ansBox.dir='auto';
  renderFormattedRagAnswer(ansBox,res.reponse||'');
  botBody.append(ansBox);

  // Calculs exacts SQLite (compact)
  const parDevise=res.calculs&&res.calculs.par_devise?Object.entries(res.calculs.par_devise):[];
  if(parDevise.length){
   const calcWrap=node('div',undefined,'rag-calculs');
   calcWrap.append(node('h4',`Montants vérifiés SQLite · ${res.calculs.nombre_factures} facture(s)`,'rag-sub-heading mono'));
   const grid=node('div',undefined,'rag-calc-grid');
   for(const [devise,agg] of parDevise){
    const card=node('div',undefined,'rag-calc-card');
    card.append(node('strong',`${devise} (${agg.nombre_factures} facture(s))`));
    const metrics=node('div',undefined,'rag-calc-kpis');
    const items=[['Total HT',agg.total_ht,false],['TVA',agg.montant_tva,false],['Total TTC',agg.total_ttc,true],['Moyenne TTC',agg.moyenne_ttc,false]].filter(([,v])=>v!=null);
    for(const [k,v,hi] of items){
     const cell=node('div',undefined,hi?'rag-kpi-cell rag-kpi-main':'rag-kpi-cell');
     cell.append(node('small',k),node('span',`${v} ${devise}`,'mono'));
     metrics.append(cell);
    }
    card.append(metrics);grid.append(card);
   }
   calcWrap.append(grid);botBody.append(calcWrap);
  }

  // Preuves visuelles sur l'image de la facture avec cadre rouge
  const preuvesVis=Array.isArray(res.preuves_visuelles)?res.preuves_visuelles:[];
  if(preuvesVis.length){
   const pvWrap=node('div',undefined,'visual-proofs-stack');
   pvWrap.append(node('h4','Preuve visuelle sur la facture originale (cadre rouge)','rag-sub-heading mono'));
   for(const pv of preuvesVis)pvWrap.append(buildVisualProofCard(pv));
   botBody.append(pvWrap);
  }

  // Sources detaillees (citees visibles si pas de preuve visuelle, sinon repliables proprement)
  const allSources=res.sources||[];
  const cited=allSources.filter(s=>s.citee);
  const others=allSources.filter(s=>!s.citee);
  if(allSources.length){
   if(!preuvesVis.length){
    const listPrimary=node('ul',undefined,'rag-sources-list');
    for(const s of (cited.length?cited:allSources.slice(0,2)))listPrimary.append(buildRagSourceItem(s));
    botBody.append(listPrimary);
   }
   const detailsSources=preuvesVis.length?allSources:(cited.length?others:allSources.slice(2));
   if(detailsSources.length){
    const det=node('details',undefined,'rag-more-details');
    det.append(node('summary',preuvesVis.length?`Voir les ${detailsSources.length} extrait(s) texte OCR analysé(s) par le Re-ranker`:`Voir les ${detailsSources.length} autre(s) extrait(s) analysé(s)`));
    const sub=node('ul',undefined,'rag-sources-list');
    for(const s of detailsSources)sub.append(buildRagSourceItem(s));
    det.append(sub);
    botBody.append(det);
   }
  }

  // Memorise le tour pour les questions de suivi multi-tours
  const refNum=(res.filtres_appliques&&res.filtres_appliques.numero_document)||(cited[0]&&cited[0].numero_document)||null;
  const refFourn=(res.filtres_appliques&&res.filtres_appliques.fournisseur)||(cited[0]&&cited[0].fournisseur)||null;
  ragChatHistory.push({role:'user',texte:q});
  ragChatHistory.push({role:'assistant',texte:res.reponse||'',numero_document:refNum,fournisseur:refFourn});
  if(ragChatHistory.length>12)ragChatHistory=ragChatHistory.slice(-12);

  refreshRagStatus();
  if(botTurn.scrollIntoView)botTurn.scrollIntoView({behavior:'smooth',block:'nearest'});
 }catch(error){
  status.textContent=error.message;
  botBody.replaceChildren(node('p',error.message||'Erreur lors de la requête RAG.','error'));
 }finally{submit.disabled=false;}
};
if($('toggle-ocr-overlay'))$('toggle-ocr-overlay').onclick=async()=>{
 if(!currentId||!currentJobMeta)return;
 ocrOverlayActive=!ocrOverlayActive;
 $('toggle-ocr-overlay').textContent=ocrOverlayActive?'Masquer les zones OCR':'Afficher les zones OCR';
 if($('ocr-overlay-bar'))$('ocr-overlay-bar').classList.toggle('hidden',!ocrOverlayActive);
 if(ocrOverlayActive){await loadOcrOverlay('auto');}
 else{ocrSelectedField=null;renderStandardSourcePreview(currentId,currentJobMeta);}
};
if($('ocr-prev-page'))$('ocr-prev-page').onclick=()=>{if(ocrCurrentPageIdx>0){ocrCurrentPageIdx--;renderOcrOverlayPage();}};
if($('ocr-next-page'))$('ocr-next-page').onclick=()=>{if(ocrOverlayData&&ocrCurrentPageIdx<ocrOverlayData.pages.length-1){ocrCurrentPageIdx++;renderOcrOverlayPage();}};
if($('ocr-lang-select'))$('ocr-lang-select').onchange=e=>loadOcrOverlay(e.target.value);
if($('refresh-dashboard'))$('refresh-dashboard').onclick=refreshDashboard;
for(const btn of document.querySelectorAll('.nav-pill'))btn.onclick=()=>{clearTimeout(pollTimer);viewVersion++;showSection(btn.dataset.section);if(btn.dataset.section==='saved-invoices')refreshInvoices();if(btn.dataset.section==='hybrid-rag')refreshRagStatus();if(btn.dataset.section==='dashboard-view')refreshDashboard();};
for(const btn of document.querySelectorAll('[data-go-section]'))btn.onclick=()=>{clearTimeout(pollTimer);viewVersion++;showSection(btn.dataset.goSection);if(btn.dataset.goSection==='saved-invoices')refreshInvoices();if(btn.dataset.goSection==='hybrid-rag')refreshRagStatus();if(btn.dataset.goSection==='dashboard-view')refreshDashboard();};
(async()=>{try{const cfg=await api('/api/config');token=cfg.token;await refreshHistory();await refreshRagStatus();const id=localStorage.getItem('documentai_active');if(id&&/^[a-f0-9]{32}$/.test(id))await openJob(id);}catch(e){$('upload-error').textContent=e.message;$('upload-error').classList.remove('hidden');}})();

// Consultation SQLite : independante du traitement et sans lancement d'extraction.
let invoiceListVersion=0,invoiceDetailVersion=0,editedInvoice=null,invoiceSaving=false,invoiceQuestionVersion=0,invoiceSearchVersion=0,invoiceRagVersion=0,invoiceDupVersion=0;
const invoiceListLabels={id:'Identifiant',numero_document:'Numéro',fournisseur:'Fournisseur',client:'Client',date_facture:'Date',devise:'Devise',statut:'Statut'};
const invoiceDetailLabels={...invoiceListLabels,type_document:'Type de document',document_id:'Document',ice_fournisseur:'ICE fournisseur',ice_client:'ICE client',date_echeance:'Échéance',adresse_fournisseur:'Adresse fournisseur',adresse_client:'Adresse de facturation',adresse_livraison:'Adresse de livraison',total_ht:'Total HT',montant_tva:'TVA',total_ttc:'Total TTC',total_document:'Total (base non précisée)',taux_tva:'Taux TVA (%)'};
function invoiceValue(value){return value===null||value===undefined||value===''?'—':String(value);}
function invoiceCell(tag,value){const cell=node(tag,invoiceValue(value));cell.dir='auto';if(tag==='th')cell.scope='col';return cell;}
function invoiceTableHead(table,columns){const head=node('thead'),row=node('tr');for(const label of columns)row.append(invoiceCell('th',label));head.append(row);table.append(head);}
function renderInvoicesTable(invoices){
 const table=$('invoices-table');table.replaceChildren();
 if(!invoices.length)return;
 invoiceTableHead(table,Object.values(invoiceListLabels));const body=node('tbody');
 for(const invoice of invoices){const row=node('tr');for(const key of Object.keys(invoiceListLabels)){
  const cell=invoiceCell('td',key==='numero_document'?null:invoice[key]);
  if(key==='numero_document'){const open=node('button',invoiceValue(invoice[key]),'text-button');open.type='button';open.dir='auto';open.setAttribute('aria-label',`Consulter la facture ${invoiceValue(invoice.numero_document)} (identifiant ${invoice.id})`);open.onclick=()=>openInvoice(invoice.id);cell.replaceChildren(open);}
  row.append(cell);
 }body.append(row);}table.append(body);
}
function buildInvoiceFilterQuery(){
 const pairs=[];
 const add=(k,id)=>{const el=$(id);const v=el&&el.value?String(el.value).trim():'';if(v)pairs.push([k,v]);};
 add('fournisseur','filter-fournisseur');
 add('client','filter-client');
 add('article','filter-article');
 add('date_debut','filter-date-debut');
 add('date_fin','filter-date-fin');
 add('devise','filter-devise');
 add('statut','filter-statut');
 const numEl=$('filter-numero');
 const numVal=numEl&&numEl.value?String(numEl.value).trim():'';
 if(numVal){
  if(/^\d{15}$/.test(numVal.replace(/\s+/g,'')))pairs.push(['ice',numVal.replace(/\s+/g,'')]);
  else pairs.push(['numero_document',numVal]);
 }
 return pairs.map(([k,v])=>encodeURIComponent(k)+'='+encodeURIComponent(v)).join('&');
}
function updateInvoiceExportLinks(qs){
 const suffix=qs?'?'+qs:'';
 if($('export-invoices-xlsx'))$('export-invoices-xlsx').href='/api/factures/export/xlsx'+suffix;
 if($('export-invoices-csv'))$('export-invoices-csv').href='/api/factures/export/csv'+suffix;
}
function renderInvoicesKpis(calculs){
 const bar=$('invoices-kpi-bar');if(!bar)return;
 bar.replaceChildren();
 const parDevise=calculs&&calculs.par_devise?Object.entries(calculs.par_devise):[];
 if(!parDevise.length){bar.classList.add('hidden');return;}
 bar.classList.remove('hidden');
 for(const [devise,agg] of parDevise){
  const card=node('div',undefined,'rag-calc-card');
  card.append(node('strong',`${devise} · ${agg.nombre_factures} facture(s)`));
  const lignes=[['Total HT',agg.total_ht],['TVA',agg.montant_tva],['Total TTC',agg.total_ttc]].filter(([,v])=>v!=null);
  for(const [k,v] of lignes)card.append(node('span',`${k} : ${v} ${devise}`));
  bar.append(card);
 }
}
async function refreshInvoices(){
 const version=++invoiceListVersion;++invoiceDetailVersion;clearInvoiceEditor();
 const button=$('refresh-invoices');button.disabled=true;
 $('invoices-table').replaceChildren();$('invoice-detail').classList.add('hidden');
 $('invoice-detail').setAttribute('aria-busy','false');
 $('invoice-fields').replaceChildren();$('invoice-articles').replaceChildren();
 $('invoices-kpi-bar').classList.add('hidden');$('invoices-kpi-bar').replaceChildren();
 updateInvoiceExportLinks('');
 $('invoices-status').textContent='Chargement des factures…';
 try{
  const invoices=await api('/api/factures');if(version!==invoiceListVersion)return;
  $('invoices-status').textContent=invoices.length?`${invoices.length} facture(s) enregistrée(s). Cliquez sur un numéro pour consulter le détail.`:'Aucune facture enregistrée.';
  renderInvoicesTable(invoices);
 }catch{if(version===invoiceListVersion)$('invoices-status').textContent='Impossible de lire les factures enregistrées. Réessayez avec « Actualiser ».';}
 finally{if(version===invoiceListVersion)button.disabled=false;}
}
async function openInvoice(id){
 if(typeof showSection==='function')showSection('saved-invoices');
 clearInvoiceEditor();
 const version=++invoiceDetailVersion,detail=$('invoice-detail');detail.classList.remove('hidden');detail.setAttribute('aria-busy','true');
 $('invoice-fields').replaceChildren();$('invoice-articles').replaceChildren();$('invoice-detail-status').textContent='Chargement de la facture…';
 try{
  const invoice=await api(`/api/factures/${encodeURIComponent(id)}`);if(version!==invoiceDetailVersion)return;
  editedInvoice=invoice;$('invoice-rag').classList.remove('hidden');$('edit-invoice').classList.remove('hidden');$('delete-invoice').classList.remove('hidden');$('invoice-questions').classList.remove('hidden');$('invoice-search').classList.remove('hidden');$('invoice-duplicates').classList.remove('hidden');
  await loadInvoiceHistory(id,version);if(version!==invoiceDetailVersion)return;
  for(const [key,label] of Object.entries(invoiceDetailLabels)){const row=node('div'),value=node('dd',invoiceValue(invoice[key]));value.dir='auto';row.append(node('dt',label),value);$('invoice-fields').append(row);}
  const table=$('invoice-articles'),lines=invoice.lignes||[];
  if(lines.length){const columns={numero_ligne:'Ligne',...lineLabels};invoiceTableHead(table,Object.values(columns));const body=node('tbody');for(const line of lines){const row=node('tr');for(const key of Object.keys(columns))row.append(invoiceCell('td',line[key]));body.append(row);}table.append(body);}
  else table.append(node('caption','Aucun article enregistré.'));
  $('invoice-detail-status').textContent='Données enregistrées dans SQLite. Les valeurs restent à vérifier.';
 }catch(error){if(version===invoiceDetailVersion)$('invoice-detail-status').textContent=error.message==='Facture introuvable.'?'Facture introuvable. Actualisez la liste.':'Impossible de lire cette facture. Réessayez plus tard.';}
 finally{if(version===invoiceDetailVersion)detail.setAttribute('aria-busy','false');}
}
function clearInvoiceEditor(){
 ++invoiceDupVersion;$('invoice-duplicates').classList.add('hidden');$('invoice-duplicates-status').textContent='';$('invoice-duplicates-status').setAttribute('aria-busy','false');$('invoice-duplicates-list').replaceChildren();$('rf-metrics-panel').classList.add('hidden');$('rf-metrics-panel').replaceChildren();
 ++invoiceRagVersion;$('invoice-rag').classList.add('hidden');$('invoice-rag-query').value='';$('invoice-rag-status').textContent='';$('invoice-rag-answer').textContent='';$('invoice-rag-sources').replaceChildren();++invoiceSearchVersion;$('invoice-search').classList.add('hidden');$('invoice-search-query').value='';$('invoice-search-results').replaceChildren();$('invoice-search-status').textContent='';$('invoice-search-status').setAttribute('aria-busy','false');
 ++invoiceQuestionVersion;$('invoice-questions').classList.add('hidden');$('invoice-answer').textContent='';$('invoice-answer').setAttribute('aria-busy','false');
 editedInvoice=null;$('edit-invoice').classList.add('hidden');$('delete-invoice').classList.add('hidden');$('delete-invoice-confirm').classList.add('hidden');$('invoice-edit-form').classList.add('hidden');
 $('invoice-edit-status').textContent='';$('invoice-history').replaceChildren();$('invoice-history-status').textContent='';
}
async function loadInvoiceHistory(id,version){
 $('invoice-history-status').textContent='Chargement de l’historique…';
 try{
  const entries=await api(`/api/factures/${encodeURIComponent(id)}/historique`);if(version!==invoiceDetailVersion)return;
  const table=$('invoice-history');table.replaceChildren();
  $('invoice-history-status').textContent=entries.length?'Les corrections ne valent pas validation de la facture.':'Aucune correction enregistrée.';
  if(!entries.length)return;
  invoiceTableHead(table,['Champ','Ancienne valeur','Nouvelle valeur','Date']);const body=node('tbody');
  for(const entry of entries){const row=node('tr');const date=new Date(entry.date_action);const when=Number.isNaN(date.getTime())?invoiceValue(entry.date_action):date.toLocaleString('fr-FR');
   for(const value of [invoiceDetailLabels[entry.champ]||entry.champ,entry.ancienne_valeur,entry.nouvelle_valeur,when])row.append(invoiceCell('td',value));body.append(row);
  }table.append(body);
 }catch{if(version===invoiceDetailVersion)$('invoice-history-status').textContent='Impossible de lire l’historique. Réouvrez la facture pour réessayer.';}
}
function setInvoiceEditValue(){
 if(!editedInvoice)return;
 const champ=$('invoice-edit-field').value;$('invoice-edit-value').value=editedInvoice[champ]??'';
 $('invoice-edit-value').maxLength=champ.startsWith('adresse_')?4000:500;
}
$('edit-invoice').onclick=()=>{
 if(!editedInvoice||invoiceSaving)return;
 const select=$('invoice-edit-field');select.replaceChildren();
 for(const champ of editedInvoice.champs_modifiables||[]){if(!Object.hasOwn(invoiceDetailLabels,champ))continue;const option=node('option',invoiceDetailLabels[champ]);option.value=champ;select.append(option);}
 select.value=select.children[0]?.value||'';setInvoiceEditValue();
 $('invoice-edit-status').textContent='';$('invoice-edit-form').classList.remove('hidden');
};
$('invoice-edit-field').onchange=setInvoiceEditValue;
$('cancel-invoice-edit').onclick=()=>{if(!invoiceSaving){$('invoice-edit-form').classList.add('hidden');$('invoice-edit-status').textContent='';}};
$('invoice-edit-form').onsubmit=async event=>{
 event.preventDefault();if(!editedInvoice||invoiceSaving)return;
 const id=editedInvoice.id,version=invoiceDetailVersion;
 const champ=$('invoice-edit-field').value,nouvelle_valeur=$('invoice-edit-value').value.trim()||null;
 invoiceSaving=true;for(const name of ['save-invoice-header','cancel-invoice-edit','invoice-edit-field','invoice-edit-value'])$(name).disabled=true;
 $('invoice-edit-status').textContent='Enregistrement en cours…';
 try{
  const saved=await api(`/api/factures/${encodeURIComponent(id)}/corrections`,{method:'POST',headers:{'Content-Type':'application/json','X-DocumentAI-Token':token},body:JSON.stringify({champ,nouvelle_valeur})});
  if(version!==invoiceDetailVersion)return;
  const reloadVersion=invoiceDetailVersion+1;await refreshInvoices();if(invoiceDetailVersion!==reloadVersion)return;
  await openInvoice(id);if(invoiceDetailVersion!==reloadVersion+1)return;
  $('invoice-edit-status').textContent=saved.message;
 }catch(error){if(version===invoiceDetailVersion)$('invoice-edit-status').textContent=error.message==='Failed to fetch'?'Connexion interrompue. Vérifiez la facture et son historique avant de réessayer.':error.message;}
 finally{invoiceSaving=false;for(const name of ['save-invoice-header','cancel-invoice-edit','invoice-edit-field','invoice-edit-value'])$(name).disabled=false;}
};
async function askInvoiceQuestion(code){
 if(!editedInvoice)return;
 const id=editedInvoice.id,detailVersion=invoiceDetailVersion,questionVersion=++invoiceQuestionVersion;
 const answer=$('invoice-answer');answer.textContent='Consultation de la facture…';answer.setAttribute('aria-busy','true');
 try{
  const result=await api(`/api/factures/${encodeURIComponent(id)}/questions/${encodeURIComponent(code)}`);
  if(detailVersion!==invoiceDetailVersion||questionVersion!==invoiceQuestionVersion)return;
  answer.textContent=result.reponse;
 }catch(error){
  if(detailVersion!==invoiceDetailVersion||questionVersion!==invoiceQuestionVersion)return;
  answer.textContent=error.message==='Facture introuvable.'?'Facture introuvable. Actualisez la liste.':'Impossible de consulter cette information. Réessayez plus tard.';
 }finally{if(detailVersion===invoiceDetailVersion&&questionVersion===invoiceQuestionVersion)answer.setAttribute('aria-busy','false');}
}
$('invoice-search-form').onsubmit=async event=>{
 event.preventDefault();if(!editedInvoice)return;
 const id=editedInvoice.id,detailVersion=invoiceDetailVersion,searchVersion=++invoiceSearchVersion;
 const status=$('invoice-search-status'),results=$('invoice-search-results');results.replaceChildren();
 const q=$('invoice-search-query').value.trim();
 if(!q){status.textContent='Saisissez des mots à rechercher.';status.setAttribute('aria-busy','false');return;}
 status.textContent='Recherche dans les textes enregistrés…';status.setAttribute('aria-busy','true');
 try{
  const found=await api(`/api/factures/${encodeURIComponent(id)}/recherche?q=${encodeURIComponent(q)}`);
  if(detailVersion!==invoiceDetailVersion||searchVersion!==invoiceSearchVersion)return;
  status.textContent=found.message;
  for(const passage of found.passages){const item=node('li');
   const langue=passage.langue==='fr'?'française (fr)':'arabe (ar)';
   item.append(node('p',`Page ${passage.numero_page} · Lecture ${langue} · Source : ${passage.source}`,'muted'));
   const text=node('p',passage.passage,'ocr-passage');text.dir='auto';item.append(text);results.append(item);
  }
 }catch(error){
  if(detailVersion!==invoiceDetailVersion||searchVersion!==invoiceSearchVersion)return;
  status.textContent=error.message==='Facture introuvable.'?'Facture introuvable. Actualisez la liste.':error.message==='Failed to fetch'?'Recherche indisponible. Réessayez plus tard.':error.message;
 }finally{if(detailVersion===invoiceDetailVersion&&searchVersion===invoiceSearchVersion)status.setAttribute('aria-busy','false');}
};
for(const code of ['fournisseur','client','date_facture','total_ttc'])$('ask-invoice-'+code).onclick=()=>askInvoiceQuestion(code);
$('refresh-invoices').onclick=refreshInvoices;
refreshInvoices();
$('invoice-rag-form').onsubmit=async event=>{
 event.preventDefault();if(!editedInvoice)return;
 const id=editedInvoice.id,detail=invoiceDetailVersion,version=++invoiceRagVersion;
 const status=$('invoice-rag-status'),answer=$('invoice-rag-answer'),sources=$('invoice-rag-sources');
 answer.textContent='';sources.replaceChildren();status.textContent='Recherche et génération en cours…';status.setAttribute('aria-busy','true');
 try{
  const result=await api(`/api/factures/${encodeURIComponent(id)}/question-document`,{method:'POST',headers:{'Content-Type':'application/json','x-documentai-token':token},body:JSON.stringify({question:$('invoice-rag-query').value.trim()})});
  if(detail!==invoiceDetailVersion||version!==invoiceRagVersion)return;
  status.textContent=result.message;answer.textContent=result.reponse||'';
  for(const p of result.passages){const item=node('li');
   item.append(node('p',`${p.id} · Page ${p.numero_page} · ${p.langue.toUpperCase()} · ${result.references.includes(p.id)?'Cité dans la réponse':'Extrait transmis'}`,'muted'));
   const text=node('p',p.passage,'ocr-passage');text.dir='auto';item.append(text);sources.append(item);
  }
 }catch(error){if(detail===invoiceDetailVersion&&version===invoiceRagVersion)status.textContent=error.message;}
 finally{if(detail===invoiceDetailVersion&&version===invoiceRagVersion)status.setAttribute('aria-busy','false');}
};
$('check-invoice-duplicates').onclick=async()=>{
 if(!editedInvoice)return;
 const id=editedInvoice.id,detail=invoiceDetailVersion,version=++invoiceDupVersion;
 const status=$('invoice-duplicates-status'),list=$('invoice-duplicates-list');
 list.replaceChildren();status.textContent='Analyse RandomForest en cours…';status.setAttribute('aria-busy','true');
 try{
  const res=await api(`/api/factures/${encodeURIComponent(id)}/doublons`);
  if(detail!==invoiceDetailVersion||version!==invoiceDupVersion)return;
  const matches=Array.isArray(res.doublons)?res.doublons:[];
  if(!matches.length){status.textContent='Aucun doublon probable détecté dans la base SQLite (RandomForest).';return;}
  status.textContent=`${matches.length} doublon(s) probable(s) détecté(s) par RandomForest.`;
  for(const m of matches){
   const item=node('li',undefined,'duplicate-item');
   const head=node('div',undefined,'duplicate-item-head');
   head.append(node('strong',`${m.pourcentage} % (${m.niveau==='eleve'?'risque élevé':'risque modéré'}) · Facture #${m.facture_id} · ${invoiceValue(m.numero_document)}`));
   const meta=[m.fournisseur,m.date_facture,m.total_ttc!=null?`${m.total_ttc} ${m.devise||''}`.trim():null].filter(Boolean).join(' · ');
   const metaEl=node('span',meta,'muted');metaEl.dir='auto';head.append(metaEl);
   const btn=node('button','Ouvrir cette facture','secondary');btn.type='button';btn.onclick=()=>openInvoice(m.facture_id);
   head.append(btn);item.append(head);
   const why=node('p',(m.raisons||[]).join(' · '),'duplicate-reasons');why.dir='auto';item.append(why);
   list.append(item);
  }
 }catch(error){
  if(detail===invoiceDetailVersion&&version===invoiceDupVersion)status.textContent=error.message==='Facture introuvable.'?'Facture introuvable. Actualisez la liste.':'Détection de doublons indisponible. Réessayez plus tard.';
 }finally{if(detail===invoiceDetailVersion&&version===invoiceDupVersion)status.setAttribute('aria-busy','false');}
};
$('show-rf-metrics').onclick=async()=>{
 const panel=$('rf-metrics-panel'),status=$('invoice-duplicates-status');
 panel.classList.remove('hidden');panel.replaceChildren(node('p','Chargement des métriques RandomForest…','muted'));
 try{
  const m=await api('/api/ml/doublons/metriques');
  panel.replaceChildren();
  const ds=m.dataset||{};
  panel.append(node('p',`${m.modele} · ${ds.nb_paires_total||0} paires (${ds.nb_positifs_doublons||0} doublons / ${ds.nb_negatifs_distincts||0} distincts, ${ds.nb_factures_reelles_incluses||0} factures réelles SQLite).`,'muted'));
  const table=node('table');
  invoiceTableHead(table,['Modèle','Précision','Rappel','F1-score','ROC-AUC']);
  const body=node('tbody');
  const noms={regle_sql_exacte:'Règle SQL exacte (baseline)',logistic_regression:'Régression Logistique',random_forest:'RandomForest (actif)'};
  for(const [cle,lib] of Object.entries(noms)){
   const s=(m.comparaison_modeles||{})[cle];if(!s)continue;
   const row=node('tr');
   const pct=v=>v==null?'—':`${(v*100).toFixed(1)} %`;
   for(const val of [lib,pct(s.precision),pct(s.recall),pct(s.f1),pct(s.roc_auc)])row.append(invoiceCell('td',val));
   body.append(row);
  }
  table.append(body);panel.append(table);
  const imps=Object.entries(m.importances_variables||{}).slice(0,5).map(([k,v])=>`${k} (${(v*100).toFixed(1)} %)`).join(' · ');
  if(imps)panel.append(node('p','Variables les plus influentes : '+imps,'muted'));
 }catch{
  panel.replaceChildren();panel.classList.add('hidden');
  status.textContent='Métriques RandomForest indisponibles.';
 }
};
$('invoices-filter-form').onsubmit=async event=>{
 event.preventDefault();
 const qs=buildInvoiceFilterQuery();
 updateInvoiceExportLinks(qs);
 if(!qs){await refreshInvoices();return;}
 const version=++invoiceListVersion;++invoiceDetailVersion;clearInvoiceEditor();
 $('invoices-table').replaceChildren();$('invoice-detail').classList.add('hidden');
 $('invoices-status').textContent='Filtrage des factures en cours…';
 try{
  const res=await api('/api/rag/factures?'+qs);if(version!==invoiceListVersion)return;
  const factures=Array.isArray(res.factures)?res.factures:[];
  $('invoices-status').textContent=factures.length?`${factures.length} facture(s) correspondant aux filtres. Export Excel/CSV prêt.`:'Aucune facture ne correspond à ces filtres.';
  renderInvoicesKpis(res.calculs);
  renderInvoicesTable(factures);
 }catch{if(version===invoiceListVersion)$('invoices-status').textContent='Filtrage indisponible. Réessayez plus tard.';}
};
$('reset-invoices-filter').onclick=()=>{
 for(const id of ['filter-fournisseur','filter-client','filter-article','filter-numero','filter-date-debut','filter-date-fin','filter-devise','filter-statut']){
  const el=$(id);if(el)el.value='';
 }
 refreshInvoices();
};
$('delete-invoice').onclick=()=>{if(editedInvoice&&!invoiceSaving)$('delete-invoice-confirm').classList.remove('hidden');};
$('cancel-delete-invoice').onclick=()=>{$('delete-invoice-confirm').classList.add('hidden');};
$('confirm-delete-invoice').onclick=async()=>{
 if(!editedInvoice||invoiceSaving)return;
 const id=editedInvoice.id,version=invoiceDetailVersion;
 invoiceSaving=true;$('confirm-delete-invoice').disabled=true;$('cancel-delete-invoice').disabled=true;
 $('invoice-detail-status').textContent='Suppression en cours…';
 try{
  await api(`/api/factures/${encodeURIComponent(id)}`,{method:'DELETE',headers:{'X-DocumentAI-Token':token}});
  if(version!==invoiceDetailVersion)return;
  await refreshInvoices();
  if(typeof refreshRagStatus==='function')refreshRagStatus();
  $('invoices-status').textContent=`Facture #${id} supprimée de SQLite.`;
 }catch(error){
  if(version===invoiceDetailVersion)$('invoice-detail-status').textContent=error.message||'Suppression impossible.';
 }finally{
  invoiceSaving=false;$('confirm-delete-invoice').disabled=false;$('cancel-delete-invoice').disabled=false;
 }
};