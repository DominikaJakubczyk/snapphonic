'use strict';

const I18N=(()=>{
  const catalog=window.SNAPPHONIC_STRINGS;
  const storageKey='snapphonic.language';
  const available=['pl','en'];
  const saved=()=>{try{return localStorage.getItem(storageKey)||'system';}catch{return 'system';}};
  let selection=available.includes(saved())?saved():'system';
  let systemLocale=navigator.languages?.[0]||navigator.language||'en';
  let language='en';
  const textNodes=new Set();
  const normalized=value=>(String(value||'').toLowerCase().split(/[-_]/)[0]);
  const resolve=()=>selection==='system'?(available.includes(normalized(systemLocale))?normalized(systemLocale):'en'):selection;
  const t=(key,vars={})=>{
    const phrase=catalog[language]?.[key]??catalog.pl[key]??key;
    return phrase.replace(/\{(\w+)\}/g,(match,name)=>Object.hasOwn(vars,name)?String(vars[name]):match);
  };
  function apply(){
    language=resolve();
    document.documentElement.lang=language;
    const walker=document.createTreeWalker(document.body,NodeFilter.SHOW_TEXT);
    while(walker.nextNode()){
      const node=walker.currentNode;
      if(/@@[\w.]+@@/.test(node.nodeValue)){node.__translationTemplate=node.nodeValue;textNodes.add(node);}
    }
    for(const node of document.querySelectorAll('[data-i18n-title],[data-i18n-placeholder],[data-i18n-aria-label],[data-i18n-alt]')){
      for(const attribute of ['title','placeholder','aria-label','alt']){
        const key=node.getAttribute('data-i18n-'+attribute);
        if(key)node.setAttribute(attribute,t(key));
      }
    }
    for(const node of textNodes)if(node.isConnected)node.nodeValue=node.__translationTemplate.replace(/@@([\w.]+)@@/g,(_,key)=>t(key));
    for(const node of document.querySelectorAll('[data-i18n-key]'))node.textContent=t(node.dataset.i18nKey);
    const choice=document.getElementById('languageSelect');
    if(choice)choice.value=selection;
    document.title=t('ui.001');
  }
  function setLanguage(next){
    selection=next==='system'||available.includes(next)?next:'system';
    try{localStorage.setItem(storageKey,selection);}catch{}
    apply();
  }
  function setSystemLocale(next){
    if(typeof next==='string'&&next.trim())systemLocale=next;
    if(selection==='system')apply();
  }
  language=resolve();
  return {t,apply,setLanguage,setSystemLocale,get language(){return language;},get selection(){return selection;}};
})();

I18N.apply();
