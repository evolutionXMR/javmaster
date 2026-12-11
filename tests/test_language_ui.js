// Offline acceptance of the embedded production script. No media, credentials or network.
const assert=require('node:assert/strict'), vm=require('node:vm'), fs=require('node:fs'), path=require('node:path');
const html=fs.readFileSync(path.join(__dirname,'../web.py'),'utf8').split("INDEX_HTML = r'''")[1].split("'''")[0];
const script=html.match(/<script>([\s\S]*?)<\/script>/)[1];
function page(store){
  const byId={},texts=[],flags=[],requests=[],doc={documentElement:{}};
  for(const [tag] of html.matchAll(/<[\w-]+(?:\s[^>]*?)?>/g)){
    const attrs=Object.fromEntries(Array.from(tag.matchAll(/([\w-]+)="([^"]*)"/g),m=>m.slice(1)));
    const el={attrs,value:attrs.value||'',checked:false,style:{},dataset:{},listeners:{},textContent:'',setAttribute(k,v){attrs[k]=v},addEventListener(k,f){this.listeners[k]=f}};
    if(attrs.id)byId[attrs.id]=el;
    if(attrs['data-i18n']){el.dataset.i18n=attrs['data-i18n'];texts.push(el)}
    if(attrs['data-ui-lang']){el.dataset.uiLang=attrs['data-ui-lang'];flags.push(el)}
  }
  Object.assign(doc,{getElementById:id=>byId[id],querySelectorAll:s=>s==='[data-i18n]'?texts:s==='[data-ui-lang]'?flags:[]});
  const ctx=vm.createContext({document:doc,console});vm.runInContext(script.slice(0,script.lastIndexOf('refreshAll();setInterval(')),ctx);
  const api=ctx.api=async(url,opts)=>{
    const body=opts?JSON.parse(opts.body):undefined;requests.push({url,method:opts?.method||'GET',body});
    if(url==='/api/health')return {data:{settings:{...store}}};
    assert.equal(url,'/api/settings');
    for(const [key,value] of Object.entries(body||{})){
      if(['deepl_api_key','google_translate_api_key','azure_translate_key'].includes(key))store[key+'_set']=true;
      else store[key]=value;
    }
    return {data:{...store}};
  };
  return {ctx,doc,byId,flags,texts,requests,api,click:lang=>vm.runInContext(flags.find(b=>b.dataset.uiLang===lang).attrs.onclick,ctx)};
}
(async()=>{
  assert.match(html,/<body><header>[\s\S]*?role="group"[^>]*aria-label="[^"]*Interface language"[\s\S]*?data-ui-lang="en"[\s\S]*?<h1>JavMaster/);
  assert.match(html,/<label for="titleTranslationTarget" data-i18n="titleTranslationTarget"/);
  const opts=html.match(/<select id="titleTranslationTarget" aria-describedby="titleTranslationDetails">([\s\S]*?)<\/select>/)[1];
  assert.deepEqual(Array.from(opts.matchAll(/<option value="([^"]*)"/g),m=>m[1]),['','zh','en','ja']);
  const store={language:'zh',title_translation_target:'ja'};
  const h=page(store),{ctx,doc,byId,requests}=h;
  assert.deepEqual(h.flags.map(b=>[b.attrs.type,b.attrs.lang]),[['button','zh-CN'],['button','en']]);
  await ctx.loadSettings();assert.equal(byId.titleTranslationTarget.value,'ja');assert.equal(byId.webTitleTranslationTarget.value,'');
  byId.titleTranslationTarget.value='en';byId.showsOutputPath.value='/draft';byId.discordEnabled.checked=true;byId.gopeedToken.value='synthetic-draft';
  requests.length=0;
  let resolveOld;ctx.api=(url,init)=>url==='/api/health'?new Promise(resolve=>{resolveOld=resolve}):h.api(url,init);
  const oldRead=ctx.loadHealth();await h.click('en');resolveOld({data:{settings:{language:'zh'}}});await oldRead;ctx.api=h.api;
  assert.deepEqual(requests,[{url:'/api/settings',method:'POST',body:{language:'en'}}]);
  assert.deepEqual(h.flags.map(b=>b.attrs['aria-pressed']),['false','true']);assert.equal(doc.documentElement.lang,'en');
  assert.equal(byId.language.value,'en');assert.equal(store.title_translation_target,'ja');assert.equal(byId.titleTranslationTarget.value,'en');
  assert.equal(byId.showsOutputPath.value,'/draft');assert.equal(byId.discordEnabled.checked,true);assert.equal(byId.gopeedToken.value,'synthetic-draft');
  assert.match(byId.titleTranslationHint.textContent,/Off by default.*only to the selected translator.*no fallback.*interface language is independent/i);
  assert.deepEqual(h.texts.filter(x=>/^translation(Off|Zh|En|Ja)$/.test(x.dataset.i18n)).map(x=>x.textContent),['Off (keep original)','Simplified Chinese','English','Japanese'].concat(['Off (keep original)','Simplified Chinese','English','Japanese']));
  const reopened=page(store);await reopened.ctx.loadHealth();assert.equal(reopened.doc.documentElement.lang,'en');
  console.log('PASS: flag persists only language, rejects a stale poll, restores on reload and preserves drafts');
  await h.click('zh');assert.equal(doc.documentElement.lang,'zh-CN');assert.match(byId.titleTranslationHint.textContent,/默认关闭.*所选翻译服务.*第三方分享标题.*保留原题.*不会改用其他服务或付费接口/);
  assert.deepEqual(h.texts.filter(x=>/^translation(Off|Zh|En|Ja)$/.test(x.dataset.i18n)).map(x=>x.textContent),['关闭（保留原题）','简体中文','英语','日语'].concat(['关闭（保留原题）','简体中文','英语','日语']));
  byId.language.value='en';byId.language.listeners.change({target:byId.language});await ctx.loadHealth();assert.equal(doc.documentElement.lang,'en');assert.equal(store.language,'zh');
  ctx.api=async()=>{throw Error('offline')};await h.click('zh');assert.equal(byId.language.value,'en');assert.match(byId.languageStatus.textContent,/not saved/);assert.equal(byId.settingsSave.disabled,false);ctx.api=h.api;
  await ctx.loadHealth();assert.equal(doc.documentElement.lang,'en');
  for(const target of ['ja','zh','en','']){
    byId.webTitleTranslationTarget.value=target==='zh'?'ja':'zh';byId.titleTranslationTarget.value=target;await ctx.saveSettingsForm();assert.equal(store.language,'en');assert.equal(store.title_translation_target,target);
    const fresh=page(store);await fresh.ctx.loadSettings();assert.equal(fresh.byId.titleTranslationTarget.value,target);assert.equal(fresh.byId.webTitleTranslationTarget.value,target==='zh'?'ja':'zh');assert.equal(fresh.doc.documentElement.lang,'en');
  }
  for(const configured of [false,true]){
    for(const target of ['','zh']){
      const config={language:'zh',title_translation_provider:'local',title_translation_configured:configured,title_translation_target:target};
      const view=page(config);await view.ctx.loadSettings();const warning=view.byId.titleTranslationWarning;
      assert.equal(warning.hidden,configured);assert.match(warning.textContent,/未配置本地服务地址.*使用原题/);
      assert.equal(view.byId.titleTranslationTarget.value,target);view.requests.length=0;
      await view.click('en');assert.equal(warning.hidden,configured);assert.match(warning.textContent,/No local service address is configured.*original title will be used/);
      assert.equal(view.byId.titleTranslationTarget.value,target);assert.deepEqual(view.requests,[{url:'/api/settings',method:'POST',body:{language:'en'}}]);
      config.title_translation_configured=!configured;await view.ctx.loadSettings();assert.equal(warning.hidden,!configured);
      await view.ctx.saveSettingsForm();assert.ok(view.requests.filter(r=>r.method==='POST').every(r=>!Object.hasOwn(r.body,'title_translation_configured')));
    }
  }
  console.log('PASS: bilingual missing-engine warning tracks configuration independently of target and UI language');
  const legacy=page({language:'en'});await legacy.ctx.loadSettings();assert.equal(legacy.byId.titleTranslationTarget.value,'');
  assert.equal(legacy.byId.titleTranslationProvider.value,'google_v1');
  const providers=['google_v1','mymemory','deepl','google_cloud','azure','local'];
  const providerOptions=html.match(/<select id="titleTranslationProvider"[^>]*>([\s\S]*?)<\/select>/)[1];
  assert.deepEqual(Array.from(providerOptions.matchAll(/<option value="([^"]*)"/g),m=>m[1]),providers);
  const keys={deepl:'deepl_api_key',google_cloud:'google_translate_api_key',azure:'azure_translate_key'};
  const select=id=>{byId.titleTranslationProvider.value=id;byId.titleTranslationProvider.listeners.change()};
  const type=(id,text)=>{const el=byId[id];el.value=text;el.listeners.input({target:el})};
  for(const provider of providers){
    select(provider);assert.deepEqual(providers.filter(id=>!byId['providerPanel_'+id].hidden),[provider]);
    byId.titleTranslationTarget.value='zh';const key=keys[provider];
    if(key){assert.equal(byId[key].attrs.type,'password');type(key,'fixture-only');}
    if(provider==='azure')type('azure_translate_region','eastus');
    requests.length=0;await ctx.saveSettingsForm();
    const [posted]=requests.filter(x=>x.method==='POST').map(x=>x.body);assert.equal(posted.title_translation_provider,provider);
    assert.equal(posted.title_translation_target,'zh');assert.equal(posted.language,'en');
    for(const k of Object.values(keys))assert.equal(posted[k],k===key?'fixture-only':undefined);
    assert.equal(posted.azure_translate_region,provider==='azure'?'eastus':undefined);
    assert.ok(!JSON.stringify(byId.log.textContent).includes('fixture-only'));
    if(key){assert.equal(byId[key].value,'');assert.match(byId[key+'_hint'].textContent,/Key saved/);byId[key].value='untyped';requests.length=0;await ctx.saveSettingsForm();assert.ok(!Object.hasOwn(requests[0].body,key));}
  }
  select('deepl');type('deepl_api_key','discard-on-switch');select('azure');assert.equal(byId.deepl_api_key.value,'');
  type('azure_translate_key','not-for-log');ctx.api=async()=>{throw Error('not-for-log')};await ctx.saveSettingsForm();
  assert.equal(byId.azure_translate_key.value,'');assert.match(byId.log.textContent,/not saved/);assert.doesNotMatch(byId.log.textContent,/not-for-log/);
  console.log('PASS: six providers, write-only credentials, inactive/untouched fields omitted, safe errors');
  console.log('PASS: legacy language preview survives polling/failure; all four scrape targets save/load independently in the bilingual form');
})().catch(e=>{console.error(e);process.exitCode=1});
