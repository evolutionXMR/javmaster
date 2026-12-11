// Review-2 UI regressions: execute production JS from web.py in a Node VM with
// isolated DOM/API mocks (no real requests). Run: node tests/test_review2_ui.js
const fs=require('fs'),vm=require('vm'),path=require('path'),assert=require('node:assert/strict');
const source=fs.readFileSync(path.join(__dirname,'../web.py'),'utf8');
const idx=source.indexOf("INDEX_HTML = r'''");assert(idx>0);
const script=source.slice(source.indexOf('<script>',idx)+8,source.indexOf('</script>',idx));
// Slice one top-level function: from its definition to the first "}" at which
// the slice parses (the function's own closing brace).
function fn(name){
 let a=script.indexOf('async function '+name+'(');if(a<0)a=script.indexOf('function '+name+'(');assert(a>=0,name);
 for(let i=script.indexOf('{',a);i>=0;i=script.indexOf('}',i+1)){const piece=script.slice(a,i+1);try{new vm.Script(piece);return piece}catch(e){}}
 throw new Error('cannot extract '+name);
}
const helpers=['esc','jsArg','safeUrl','safeHref'].map(fn).join('\n');
function el(){return {style:{},classList:{add(){},remove(){},toggle(){},contains:()=>true},value:'',checked:false,disabled:false,innerHTML:'',textContent:''}}
function ctx(extra={}){
 const elements={};const calls=[];const events=[];
 const c={lang:'zh',tr:k=>k,console,JSON,Array,String,Number,Math,Promise,URLSearchParams,selectedCode:null,codeRows:[],codeListSeq:0,resourceSeq:0,selectedActress:null,resourceSort:{key:null,dir:'desc'},selectedDownloadPage:'running',
  document:{hidden:false,getElementById:id=>elements[id]??=el()},
  confirm:s=>{events.push(['confirm',s]);return c._accept!==false},alert:s=>events.push(['alert',s]),log:x=>events.push(['log',x]),
  api:async(url,opts)=>{calls.push([url,opts]);return c._api?c._api(url,opts):{data:[]}},
  recently:()=>false,loadResources:async()=>{},loadHealth:async()=>{},refreshAll:async()=>{},loadSettings:async()=>{},applyLang:()=>{},loadWorks:async()=>{},...extra};
 vm.createContext(c);vm.runInContext(helpers,c);return {c,elements,calls,events};
}
const EVIL=`x');alert(1);//<img src=x onerror=alert(2)>"`;
(async()=>{
 // 9. loadCodes: code goes through jsArg/esc, never raw into onclick/HTML.
 {const {c,elements}=ctx();vm.runInContext(['chooseNearbyCode','renderCodes','setSelectedCode','loadCodes'].map(fn).join('\n'),c);c.selectedCode='SONE-1';
  c._api=async()=>({data:[{code:EVIL,count:'<b>9</b>',latest_title:'<i>t</i>'}]});await c.loadCodes();
  const html=elements.codeList.innerHTML;assert(!html.includes('<img'),html);assert(!html.includes("selectCode('"),html);assert(!html.includes('<b>9</b>'));
  assert.match(html,/selectCode\(&quot;x&#39;\);alert\(1\);\/\/&lt;img/);}
 // Manual push: reconcile selection from the refreshed server list, not the POST status.
 {const {c,elements}=ctx({currentDownloadClient:'gopeed',loadDownloads:async()=>{}});
  vm.runInContext(['chooseNearbyCode','renderCodes','setSelectedCode','loadCodes','selectCode','loadResources','sortedResources','resourceSortLabel','pushResource','downloaderLabel'].map(fn).join('\n'),c);
  let codes=['A','B','C','D'], remove=true, late=null, hold=null;
  c._api=async(url,opt)=>{
   if(url==='/api/watchlist/codes')return {data:codes.map(code=>({code}))};
   if(url==='/api/resources/push'){if(remove)codes=codes.filter(x=>x!==JSON.parse(opt.body).code); return {data:{task_found:remove}};}
   const code=decodeURIComponent(url.split('/')[3].split('?')[0]); if(hold===code){hold=null;await new Promise(r=>late=r)}
   return {data:[{code,title:`row:${code}`,link:'#'}]};
  };
  const check=(code)=>{assert.equal(c.selectedCode,code);assert.equal(elements.selectedCode.textContent,code||'-');assert.equal((elements.codeList.innerHTML.match(/ active"/g)||[]).length,code?1:0);if(code)assert(elements.resources.innerHTML.includes(`row:${code}`));else assert.equal(elements.resources.innerHTML,'')};
  await c.loadCodes();check('A'); await c.selectCode('B');check('B');hold='B';const stale=c.loadResources();
  await c.pushResource('test','B',null);check('C');late();await stale;check('C');
  remove=false;await c.pushResource('test','C',null);check('C');remove=true;
  await c.selectCode('D');await c.pushResource('test','D',null);check('C');
  await c.pushResource('test','C',null);check('A');await c.pushResource('test','A',null);check(null);
 }
 // 9. resource rows: escaped text, http(s)/magnet hrefs only, noopener, encoded code in URL.
 {const {c,elements,calls}=ctx();vm.runInContext(['sortedResources','resourceSortLabel','loadResources'].map(fn).join('\n'),c);c.selectedCode='A/B?#1';
  c._api=async()=>({data:[{title:'t1',link:'javascript:alert(1)',size_text:'<img src=x onerror=1>',seeders:'<s>',leechers:'"><x>',code:'C'},{title:'t2',link:'magnet:?xt=urn:btih:abc',size_text:'1 GB',seeders:1,leechers:2},{title:'t3',link:'https://sukebei.nyaa.si/view/1',size_text:'1 GB',seeders:1,leechers:2}]});
  await c.loadResources();const html=elements.resources.innerHTML;
  assert(calls[0][0].startsWith('/api/resources/A%2FB%3F%231?'),calls[0][0]);
  assert(!/href="javascript/i.test(html),html);assert(!html.includes('<img'));assert(!html.includes('<s>'));assert(!html.includes('"><x>'));
  assert.match(html,/href="#"/);assert.match(html,/href="magnet:\?xt=urn:btih:abc"/);assert.match(html,/href="https:\/\/sukebei\.nyaa\.si\/view\/1"/);
  assert.equal((html.match(/rel="noopener noreferrer"/g)||[]).length,3);}
 // 9. taskTable: progress/speed/peers escaped.
 {const {c}=ctx({isPausedTaskStatus:()=>false});vm.runInContext(fn('taskTable'),c);
  const html=c.taskTable([{id:'a',short_name:'n',status:'downloading',media_type:'jav',progress_text:'<img src=x onerror=alert(1)>',download_speed_text:'<b>',upload_speed_text:'<u>',active_peers:'<p>',total_peers:1}],'running');
  assert(!/<img|<b>|<u>|<p>/.test(html),html);assert.match(html,/&lt;img/);}
 // 2. deleteTask: encoded id + strict confirm body; errors are surfaced.
 {const {c,calls,events}=ctx();vm.runInContext(fn('deleteTask'),c);await c.deleteTask('a/b c');
  assert.equal(calls[0][0],'/api/tasks/a%2Fb%20c/delete');assert.deepEqual(JSON.parse(calls[0][1].body),{confirm_delete:true});
  c._accept=false;await c.deleteTask('x');assert.equal(calls.length,1);
  c._accept=true;c._api=async()=>{throw new Error('无效的任务 ID')};await c.deleteTask('bad');assert(events.some(e=>e[0]==='alert'&&e[1]==='无效的任务 ID'));}
 // 1. cleanJunk: preview first; empty -> no POST; confirm shows count + <=30 basenames; posts {confirm:true,paths}.
 {const {c,calls,events}=ctx();vm.runInContext(fn('cleanConfirmText')+'\n'+fn('cleanJunk'),c);
  c._api=async(url)=>({data:{paths:[],count:0}});await c.cleanJunk();assert.deepEqual(calls.map(x=>x[0]),['/api/clean/preview']);assert(!events.some(e=>e[0]==='confirm'));
  const paths=Array.from({length:35},(_,i)=>`/downloads/JAV-${i}/junk${i}.txt`);calls.length=0;events.length=0;
  c._api=async(url)=>url==='/api/clean/preview'?{data:{paths,count:35}}:{data:{deleted_count:35}};
  c._accept=false;await c.cleanJunk();assert.equal(calls.length,1);
  const text=events.find(e=>e[0]==='confirm')[1];assert.match(text,/35/);assert.match(text,/junk29\.txt/);assert(!text.includes('junk30.txt'));assert(!text.includes('/downloads/'));assert.match(text,/5/);
  c._accept=true;calls.length=0;await c.cleanJunk();assert.equal(calls[1][0],'/api/clean');assert.deepEqual(JSON.parse(calls[1][1].body),{confirm:true,paths});}
 // 4. polling: 3000 ms, skipped when hidden or a load is still in flight.
 {assert.match(script,/setInterval\(pollDownloads,3000\)/);assert(!/loadDownloads\(\)[^;]*\},500\)/.test(script));
  let release;let loads=0;const {c}=ctx({loadRunning:()=>{loads++;return new Promise(r=>release=r)},loadDone:async()=>{}});
  vm.runInContext('var downloadsInFlight=0;'+fn('loadDownloads')+'\n'+fn('pollDownloads'),c);
  c.document.hidden=true;c.pollDownloads();assert.equal(loads,0);
  c.document.hidden=false;c.pollDownloads();assert.equal(loads,1);c.pollDownloads();c.pollDownloads();assert.equal(loads,1);
  release();await new Promise(r=>setTimeout(r,0));c.pollDownloads();assert.equal(loads,2);release();}
 // 10. settings save surfaces warnings in the log.
 {const {c,events}=ctx({displayTitles:{read:()=>1,settings(){}}});vm.runInContext("const providerKeys={deepl:'deepl_api_key',google_cloud:'google_translate_api_key',azure:'azure_translate_key'};\n"+fn('addTranslationSettings')+'\n'+fn('saveSettings'),c);c._api=async(url)=>url==='/api/settings'?{ok:true,data:{saved:true,warnings:['Gopeed 地址无效','qB 路径不存在']}}:{data:{}};
  await c.saveSettings();const logged=events.filter(e=>e[0]==='log').map(e=>e[1]);assert(logged.some(x=>typeof x==='string'&&x.includes('⚠️ Gopeed 地址无效')&&x.includes('qB 路径不存在')),JSON.stringify(logged));
  events.length=0;c._api=async()=>({ok:true,data:{saved:true}});await c.saveSettings();assert(events.some(e=>e[0]==='log'&&typeof e[1]==='object'));}
 console.log('PASS: review2 UI (XSS escaping, encoded task/resource URLs, delete confirm, clean preview/confirm, polling, settings warnings)');
})().catch(e=>{console.error(e);process.exit(1)});
