// Small DOM substitute: reject HTML interpretation and exercise rendered data.
'use strict';
const assert=require('node:assert/strict');
const fs=require('node:fs');
const vm=require('node:vm');
const path=require('node:path');
class Element{
 constructor(tag){this.tag=tag;this.children=[];this.textContent='';this.attributes={};this.classes=new Set();this.classList={add:c=>this.classes.add(c),remove:c=>this.classes.delete(c)};}
 append(...items){this.children.push(...items);}
 replaceChildren(...items){this.children=items;this.textContent='';}
 setAttribute(key,value){this.attributes[key]=value;}
 set innerHTML(value){throw Error('HTML interpretation forbidden');}
}
const source=fs.readFileSync(path.join(__dirname,'../static/app.js'),'utf8');
const elements=new Map();
const $=id=>{if(!elements.has(id))elements.set(id,new Element('div'));return elements.get(id);};
const calls=[];
let respond=async()=>[];
const context=vm.createContext({document:{createElement:tag=>new Element(tag)},$,encodeURIComponent,token:'test',
 api:async (url,options)=>{calls.push(url);return respond(url,options);}});
const helper=source.match(/^function node\(.*$/m)[0];
const labels=source.match(/^const lineLabels=.*$/m)[0];
const section=source.slice(source.indexOf('// Consultation SQLite :'));
vm.runInContext(helper+'\n'+labels+'\n'+section,context);
const run=expression=>vm.runInContext(expression,context);
const text=e=>[e.textContent,...e.children.map(text)].join(' ');
const all=e=>[e,...e.children.flatMap(all)];
const flush=()=>new Promise(resolve=>setImmediate(resolve));
(async()=>{
 await flush();
 assert.match($('invoices-status').textContent,/Aucune facture/);
 assert.equal(run('invoiceValue(null)'), '\u2014');
 assert.equal(run('invoiceValue(0)'), '0');
 const malicious='<img src=x onerror=alert(1)>';
 const invoice={id:1,numero_document:'F-001',fournisseur:'\u00c9t\u00e9',client:'\u0634\u0631\u0643\u0629',statut:'partiel',lignes:[{designation:malicious,quantite:null}]};
 respond=async url=>url.endsWith('/historique')?[]:url==='/api/factures'?[invoice]:invoice;
 await run('refreshInvoices()');
 assert.match(text($('invoices-table')),/F-001/);
 assert.ok(text($('invoices-table')).includes(invoice.client));
 const button=all($('invoices-table')).find(e=>e.tag==='button');
 await button.onclick();
 assert.ok(text($('invoice-articles')).includes(malicious));
 assert.equal(all($('invoice-articles')).some(e=>e.tag==='img'),false);
 assert.ok(text($('invoice-fields')).includes('\u2014'));
 assert.ok(all($('invoice-fields')).filter(e=>e.tag==='dd').every(e=>e.dir==='auto'));
 assert.equal($('invoice-detail').attributes['aria-busy'],'false');
 respond=async()=>{throw Error('Facture introuvable.');};
 await run('openInvoice(99)');
 assert.match($('invoice-detail-status').textContent,/Facture introuvable/);
 assert.equal($('invoice-fields').children.length,0);
 await run('refreshInvoices()');
 assert.match($('invoices-status').textContent,/Impossible de lire/);
 assert.equal($('refresh-invoices').disabled,false);
 let resolveOld;
 respond=url=>url.endsWith('/1')?new Promise(resolve=>resolveOld=resolve):Promise.resolve(url.endsWith('/historique')?[]:{...invoice,numero_document:'F-002',lignes:[]});
 const old=run('openInvoice(1)');
 await run('openInvoice(2)');
 resolveOld(invoice);await old;
 assert.ok(text($('invoice-fields')).includes('F-002'));
 assert.equal(text($('invoice-fields')).includes('F-001'),false);
 assert.match(text($('invoice-articles')),/Aucun article/);
 assert.ok(calls.every(url=>/^\/api\/factures(?:\/\d+(?:\/historique)?)?$/.test(url)));
 let current={...invoice,champs_modifiables:['fournisseur','client','date_facture']};
 const history=[];let submitted;
 respond=async (url,options)=>{
  if(options?.method==='POST'){
   submitted=JSON.parse(options.body);
   assert.equal(options.headers['X-DocumentAI-Token'],'test');
   history.push({champ:submitted.champ,ancienne_valeur:current[submitted.champ],nouvelle_valeur:submitted.nouvelle_valeur,date_action:'2026-11-09T10:11:12+00:00'});
   current={...current,[submitted.champ]:submitted.nouvelle_valeur};
   return {message:'Correction enregistree. La facture reste a verifier.'};
  }
  return url.endsWith('/historique')?history:url==='/api/factures'?[current]:current;
 };
 await run('openInvoice(1)');
 $('edit-invoice').onclick();
 assert.equal($('invoice-edit-field').children.length,3);
 assert.equal($('invoice-edit-value').value,invoice.fournisseur);
 $('invoice-edit-value').value=malicious;
 await $('invoice-edit-form').onsubmit({preventDefault(){}});
 assert.equal(submitted.champ,'fournisseur');
 assert.equal(submitted.nouvelle_valeur,malicious);
 assert.ok(text($('invoice-fields')).includes(malicious));
 assert.ok(text($('invoice-history')).includes(malicious));
 assert.ok(text($('invoice-history')).includes(invoice.fournisseur));
 assert.equal(all($('invoice-history')).some(e=>e.tag==='img'),false);
 assert.match($('invoice-edit-status').textContent,/Correction enregistree/);
 assert.equal($('save-invoice-header').disabled,false);
 $('edit-invoice').onclick();
 $('invoice-edit-field').value='client';$('invoice-edit-field').onchange();
 assert.equal($('invoice-edit-value').value,invoice.client);
 $('invoice-edit-value').value='   ';
 await $('invoice-edit-form').onsubmit({preventDefault(){}});
 assert.equal(submitted.nouvelle_valeur,null);
 assert.ok(text($('invoice-history')).includes('\u2014'));
 $('edit-invoice').onclick();
 respond=async()=>{throw Error('Date invalide : utilisez AAAA-MM-JJ.');};
 $('invoice-edit-field').value='date_facture';$('invoice-edit-field').onchange();
 $('invoice-edit-value').value='2026-02-30';
 await $('invoice-edit-form').onsubmit({preventDefault(){}});
 assert.match($('invoice-edit-status').textContent,/Date invalide/);
 assert.equal($('invoice-edit-value').value,'2026-02-30');
 assert.equal($('save-invoice-header').disabled,false);
 $('cancel-invoice-edit').onclick();
 assert.ok($('invoice-edit-form').classes.has('hidden'));
 respond=async url=>url.endsWith('/historique')?Promise.reject(Error('unavailable')):current;
 await run('openInvoice(1)');
 assert.match($('invoice-history-status').textContent,/Impossible de lire/);
 assert.ok(text($('invoice-fields')).includes('F-001'));
 const questionCalls=[];
 respond=async (url,options)=>{
  if(url.includes('/questions/')){assert.equal(options,undefined);questionCalls.push(url);return {reponse:'Facture F-001. '+invoice.client+' '+malicious};}
  return url.endsWith('/historique')?[]:current;
 };
 await run('openInvoice(1)');
 for(const code of ['fournisseur','client','date_facture','total_ttc'])await $('ask-invoice-'+code).onclick();
 assert.equal(questionCalls.length,4);
 assert.ok(questionCalls.every(url=>url.startsWith('/api/factures/1/questions/')));
 assert.ok($('invoice-answer').textContent.includes(invoice.client));
 assert.ok($('invoice-answer').textContent.includes(malicious));
 assert.equal($('invoice-answer').children.length,0);
 assert.equal($('invoice-answer').attributes['aria-busy'],'false');
 let resolveAnswer;
 respond=url=>url.includes('/questions/')?new Promise(resolve=>resolveAnswer=resolve):Promise.resolve(url.endsWith('/historique')?[]:{...current,id:2});
 const pending=run("askInvoiceQuestion('client')");
 await run('openInvoice(2)');resolveAnswer({reponse:'Old invoice answer'});await pending;
 assert.equal($('invoice-answer').textContent,'');
 assert.equal($('invoice-answer').attributes['aria-busy'],'false');
 let resolveFirst;
 respond=url=>url.endsWith('/fournisseur')?new Promise(resolve=>resolveFirst=resolve):Promise.resolve({reponse:'Latest question answer'});
 const first=run("askInvoiceQuestion('fournisseur')");await run("askInvoiceQuestion('client')");
 resolveFirst({reponse:'Old question answer'});await first;
 assert.equal($('invoice-answer').textContent,'Latest question answer');
 respond=async()=>{throw Error('Facture introuvable.');};await run("askInvoiceQuestion('client')");
 assert.match($('invoice-answer').textContent,/Facture introuvable/);
 respond=async()=>{throw Error('private internal details');};await run("askInvoiceQuestion('client')");
 assert.match($('invoice-answer').textContent,/Impossible de consulter/);
 assert.equal($('invoice-answer').textContent.includes('private'),false);
 assert.equal($('invoice-answer').attributes['aria-busy'],'false');
 let searchResponse={etat:'resultats',message:'1 passage trouve.',passages:[{numero_page:2,langue:'ar',source:'ocr/page_2_ar.json',passage:invoice.client+' '+malicious}]};
 let requestedSearch;
 respond=async (url,options)=>{
  if(url.includes('/recherche?')){assert.equal(options,undefined);requestedSearch=url;return searchResponse;}
  return url.endsWith('/historique')?[]:current;
 };
 await run('openInvoice(1)');
 $('invoice-search-query').value=invoice.client+' "cafe" + 100%';
 const submitSearch=()=>$('invoice-search-form').onsubmit({preventDefault(){}});
 await submitSearch();
 assert.ok(requestedSearch.startsWith('/api/factures/1/recherche?q='));
 assert.ok(requestedSearch.includes(encodeURIComponent(invoice.client+' "cafe" + 100%')));
 assert.ok(text($('invoice-search-results')).includes('Page 2'));
 assert.ok(text($('invoice-search-results')).includes('arabe (ar)'));
 assert.ok(text($('invoice-search-results')).includes('ocr/page_2_ar.json'));
 assert.ok(text($('invoice-search-results')).includes(malicious));
 assert.equal(all($('invoice-search-results')).some(e=>e.tag==='img'),false);
 assert.equal(all($('invoice-search-results')).find(e=>e.className==='ocr-passage').dir,'auto');
 assert.equal($('invoice-search-status').attributes['aria-busy'],'false');
 for(const message of ['Aucun texte OCR enregistre','Aucun passage trouve','Recherche indisponible : FTS5 absent']){
  searchResponse={message,passages:[]};await submitSearch();
  assert.equal($('invoice-search-status').textContent,message);
  assert.equal($('invoice-search-results').children.length,0);
 }
 let resolveSearch;
 respond=url=>url.includes('/recherche?')?new Promise(resolve=>resolveSearch=resolve):Promise.resolve(url.endsWith('/historique')?[]:{...current,id:2});
 const oldSearch=submitSearch();await run('openInvoice(2)');
 resolveSearch({message:'Old search',passages:[]});await oldSearch;
 assert.equal($('invoice-search-status').textContent,'');
 assert.equal($('invoice-search-results').children.length,0);
 $('invoice-search-query').value='   ';requestedSearch=null;
 await submitSearch();assert.match($('invoice-search-status').textContent,/Saisissez/);
 assert.equal(requestedSearch,null);
 respond=async()=>{throw Error('Facture introuvable.');};$('invoice-search-query').value='cafe';await submitSearch();
 assert.match($('invoice-search-status').textContent,/Facture introuvable/);
 assert.equal($('invoice-search-status').attributes['aria-busy'],'false');
 const html=fs.readFileSync(path.join(__dirname,'../static/index.html'),'utf8');
 assert.ok(/id="invoice-answer" dir="auto"/.test(html));
 assert.ok(/id="invoice-search-query" type="search" dir="auto"/.test(html));
 // Navigation globale des 5 sections et ouverture d'une facture depuis le RAG.
 class NavElement extends Element{
  constructor(tag){
   super(tag);this.dataset={};this.listeners={};this.scrolled=false;
   this.classList={
    add:c=>this.classes.add(c),
    remove:c=>this.classes.delete(c),
    toggle:(c,force)=>{const on=force===undefined?!this.classes.has(c):Boolean(force);if(on)this.classes.add(c);else this.classes.delete(c);return on;},
   };
  }
  addEventListener(type,fn){(this.listeners[type]??=[]).push(fn);}
  scrollIntoView(){this.scrolled=true;}
 }
 const navElements=new Map();
 const navGet=id=>{if(!navElements.has(id))navElements.set(id,new NavElement('div'));return navElements.get(id);};
 const ALL_SECTIONS=['hybrid-rag','upload-view','progress-view','result-view','saved-invoices'];
 for(const id of ALL_SECTIONS)navGet(id);
 for(const id of ['upload-view','progress-view','result-view','saved-invoices','invoice-detail'])navGet(id).classList.add('hidden');
 const navPills=[
  {section:'hybrid-rag',label:'Assistant RAG (FR / AR)',active:true},
  {section:'upload-view',label:'Extraction',active:false},
  {section:'saved-invoices',label:'Factures enregistrées',active:false},
 ].map(p=>{const b=new NavElement('button');b.dataset.section=p.section;b.textContent=p.label;if(p.active)b.classList.add('active');return b;});
 const spinner=new NavElement('div');
 const storage=new Map();
 const ragInvoice={id:7,numero_document:'F-RAG-07',fournisseur:'Fournisseur RAG',client:'Client RAG',date_facture:'2026-11-01',devise:'MAD',statut:'a_verifier',total_ttc:'120.00',lignes:[],champs_modifiables:['fournisseur']};
 const jobId='a'.repeat(32);
 const navContext=vm.createContext({
  document:{
   getElementById:navGet,
   createElement:tag=>new NavElement(tag),
   querySelector:sel=>sel==='.spinner'?spinner:null,
   querySelectorAll:sel=>sel==='.nav-pill'?navPills:[],
  },
  localStorage:{getItem:k=>storage.get(k)??null,setItem:(k,v)=>storage.set(k,String(v)),removeItem:k=>storage.delete(k)},
  navigator:{clipboard:{writeText:async()=>{}}},
  FormData:class{append(){}},
  fetch:async (url,options)=>{
   const ok=data=>({ok:true,json:async()=>data});
   if(url==='/api/config')return ok({token:'nav-token'});
   if(url==='/api/traitements')return ok([]);
   if(url==='/api/rag/statut')return ok({nombre_factures_base:1,modele:'bge-m3',nombre_vecteurs:2,nombre_factures_indexees:1});
   if(url==='/api/factures')return ok([ragInvoice]);
   if(url===`/api/factures/${ragInvoice.id}`)return ok(ragInvoice);
   if(url===`/api/factures/${ragInvoice.id}/historique`)return ok([]);
   if(url==='/api/rag/question'&&options?.method==='POST'){
    return ok({message:'OK',reponse:'Facture F-RAG-07',calculs:{nombre_factures:1,par_devise:{}},
     sources:[{id:'S1',citee:true,facture_id:ragInvoice.id,numero_document:'F-RAG-07',fournisseur:'Fournisseur RAG',date_facture:'2026-11-01',type_source:'facture',score:0.9,extrait:'Total 120 MAD'}]});
   }
   if(url===`/api/traitements/${jobId}`)return ok({id:jobId,nom_fichier:'demo.pdf',etat:'termine',pdf_disponible:false});
   if(url===`/api/traitements/${jobId}/resultat`)return ok({document:{document_id:'DOC-1',statut:'a_verifier',type_document:'facture',pages_traitees:[1],lignes:[],total_ttc:120,devise:'MAD'},controles:{alertes:[]},montants_validation:null});
   throw Error('URL inattendue: '+url);
  },
  encodeURIComponent,setTimeout,clearTimeout,Intl,Date,URL,
 });
 vm.runInContext(source,navContext);
 await flush();await flush();
 const visible=()=>ALL_SECTIONS.filter(id=>!navGet(id).classes.has('hidden'));
 const activePill=()=>navPills.filter(b=>b.classes.has('active')).map(b=>b.dataset.section);
 assert.deepEqual(visible(),['hybrid-rag']);
 assert.deepEqual(activePill(),['hybrid-rag']);
 // Navigation via les onglets principaux : une seule section visible a la fois.
 navPills[1].onclick();
 assert.deepEqual(visible(),['upload-view']);
 assert.deepEqual(activePill(),['upload-view']);
 navPills[2].onclick();await flush();
 assert.deepEqual(visible(),['saved-invoices']);
 assert.deepEqual(activePill(),['saved-invoices']);
 navPills[0].onclick();await flush();
 assert.deepEqual(visible(),['hybrid-rag']);
 assert.deepEqual(activePill(),['hybrid-rag']);
 // Ouverture d'un traitement depuis l'historique sans superposition avec #hybrid-rag.
 await vm.runInContext(`openJob('${jobId}')`,navContext);await flush();await flush();
 assert.deepEqual(visible(),['result-view']);
 assert.deepEqual(activePill(),['upload-view']);
 // Retour a l'upload via Nouveau document.
 navGet('new-document').onclick();await flush();
 assert.deepEqual(visible(),['upload-view']);
 assert.deepEqual(activePill(),['upload-view']);
 // Recherche RAG puis clic sur "Ouvrir la facture" -> bascule vers #saved-invoices + #invoice-detail visible.
 navPills[0].onclick();await flush();
 navGet('global-rag-query').value='total F-RAG-07';
 await navGet('global-rag-form').onsubmit({preventDefault(){}});
 const openFromRag=all(navGet('global-rag-sources')).find(e=>e.tag==='button'&&e.textContent==='Ouvrir la facture');
 assert.ok(openFromRag,'Bouton Ouvrir la facture introuvable');
 openFromRag.onclick();await flush();await flush();
 assert.deepEqual(visible(),['saved-invoices']);
 assert.deepEqual(activePill(),['saved-invoices']);
 assert.equal(navGet('invoice-detail').classes.has('hidden'),false);
 assert.equal(navGet('invoice-detail').scrolled,true);
 assert.ok(text(navGet('invoice-fields')).includes('F-RAG-07'));
 console.log('OK: consultation, corrections, structured questions, OCR search, navigation, RAG open, safe text, errors, stale responses.');
})().catch(error=>{console.error(error);process.exitCode=1;});
