// Production HTML/JS in a Node VM: fake DOM/API only, no browser or media IO.
const fs=require('fs'),vm=require('vm'),assert=require('node:assert/strict');
const source=fs.readFileSync(require('path').join(__dirname,'../web.py'),'utf8');
const html=source.split("INDEX_HTML = r'''")[1].split("'''")[0];
const script=html.match(/<script>([\s\S]*?)<\/script>/)[1];
new vm.Script(script); // Syntax-check the complete production script, bootstrap included.
const executable=script.slice(0,script.lastIndexOf('refreshAll();setInterval('));
const tests=[];
function test(name,fn){tests.push([name,fn])}
function deferred(){let resolve,reject;const promise=new Promise((a,b)=>{resolve=a;reject=b});return {promise,resolve,reject}}
function harness(){
 const elements={},translations=[],calls=[],timers=new Map();let sequence=0;
 function element(id){return elements[id]??=( {id,value:'',innerHTML:'',textContent:'',disabled:false,checked:false,open:false,style:{},dataset:{},listeners:{},classList:{add(){},remove(){},toggle(){},contains(){return false}},addEventListener(n,f){this.listeners[n]=f},showModal(){this.open=true},close(){this.open=false;this.listeners.close?.()},querySelectorAll(){return []}})}
 for(const match of html.matchAll(/<[^!\/][^>]*>/g)){
  const tag=match[0],id=tag.match(/\bid="([^"]+)"/),key=tag.match(/data-i18n="([^"]+)"/);
  const el=id?element(id[1]):element('anonymous-'+sequence++);
  if(key){el.dataset.i18n=key[1];translations.push(el)}
  el.value=tag.match(/\bvalue="([^"]*)"/)?.[1]||'';
 }
 const ctx={console,document:{getElementById:element,querySelectorAll:s=>s==='[data-i18n]'?translations:[],documentElement:{}},setTimeout(fn,delay){const id=++sequence;timers.set(id,{fn,delay});return id},clearTimeout(id){timers.delete(id)},setInterval(){},clearInterval(){},location:{},alert(){},confirm(){return true},URLSearchParams};
 vm.createContext(ctx);vm.runInContext(executable,ctx);
 ctx.api=async(url,opts)=>{calls.push({url,body:opts?.body?JSON.parse(opts.body):undefined,method:opts?.method||'GET'});return {data:{}}};
 ctx.loadHealth=async()=>{};
 return {ctx,elements,calls,timers,element,run:s=>vm.runInContext(s,ctx)};
}
test('done normal task has its own action; JAV, unknown, running controls remain separate',()=>{
 const {ctx}=harness();
 const row=(type,eligible=false)=>({id:'task-42',short_name:'Name',media_type:type,jav_scrape_eligible:eligible,status:'done'});
 const normal=ctx.taskTable([row('tv_movie')],'done');
 assert.match(normal,/影视刮削/);assert.match(normal,/openMediaScrape\(/);assert.doesNotMatch(normal,/scrapeTask\(|JAV 刮削/);
 const jav=ctx.taskTable([row('jav',true)],'done');assert.match(jav,/scrapeTask\(/);assert.doesNotMatch(jav,/openMediaScrape/);
 const unknown=ctx.taskTable([row('unknown')],'done');assert.doesNotMatch(unknown,/scrapeTask\(|openMediaScrape\(/);assert.match(unknown,/deleteTask\(/);
 for(const type of ['unknown',undefined])assert.doesNotMatch(ctx.taskTable([row(type,true)],'done'),/scrapeTask\(|openMediaScrape\(/);
 const running=ctx.taskTable([row('tv_movie')],'running');assert.match(running,/controlTask\(/);assert.doesNotMatch(running,/openMediaScrape\(|scrapeTask\(/);
 const dangerous=ctx.taskTable([{...row('tv_movie'),id:"x'\"><svg/onload=alert(1)>"}],'done');assert.doesNotMatch(dangerous,/<svg/);
});
test('native dialog infers editable search, escapes candidates, previews and confirms safe apply',async()=>{
 assert.match(html,/<dialog\b[^>]*id="mediaScrapeDialog"/);
 assert.match(html,/开始刮削并移动/);
 const {ctx,elements,calls}=harness(),pending=deferred();
 ctx.api=async(url,opts)=>{const body=opts?.body&&JSON.parse(opts.body);calls.push({url,body});
  if(url.endsWith('/search'))return pending.promise;
  if(url.endsWith('/preview'))return {data:{preview_token:'preview-token',output_dir:'/shows/<unsafe>',kind:'tv',title:'<unsafe>',files:[{source:'/downloads/one.mkv',destination:'/shows/<unsafe>/S01E01.mkv'},{source:'/downloads/two.mkv',destination:'/shows/<unsafe>/S01E02.mkv'}],skipped:['<sample>.mkv'],source_preserved:false,operation:'move',source_removed_after_verification:true}};
  if(url.endsWith('/apply'))return {data:{job_id:'job-1',status:'running'}};
  return {data:{status:'running'}};
 };
 const opening=ctx.openMediaScrape('task & 1');
 assert.equal(elements.mediaScrapeDialog.open,true);assert.equal(elements.mediaSearchBtn.disabled,true);
 assert.equal(elements.mediaApplyBtn.disabled,true);
 assert.deepEqual(calls[0],{url:'/api/tasks/task%20%26%201/media/search',body:{query:null,kind:'auto',year:null}});
 pending.resolve({data:{search_token:'search-token',query:{title:'Inferred title',kind:'tv',year:2020},file_count:2,candidates:[{Name:'<img src=x onerror=alert(1)>',ProductionYear:2020,ProviderIds:{Tmdb:'123<svg>'},Overview:'<script>bad</script>'}]}});await opening;
 assert.equal(elements.mediaQuery.value,'Inferred title');assert.equal(elements.mediaKind.value,'tv');assert.equal(String(elements.mediaYear.value),'2020');
 assert.match(elements.mediaCandidates.innerHTML,/&lt;img/);assert.match(elements.mediaCandidates.innerHTML,/2020/);assert.match(elements.mediaCandidates.innerHTML,/Tmdb/);assert.match(elements.mediaCandidates.innerHTML,/123&lt;svg&gt;/);assert.doesNotMatch(elements.mediaCandidates.innerHTML,/<img|<script|<svg/);
 assert.equal(elements.mediaSearchBtn.disabled,false);
 await ctx.previewMediaScrape(0);assert.deepEqual(calls[1].body,{search_token:'search-token',index:0});
 assert.match(elements.mediaPreview.innerHTML,/\/shows\/&lt;unsafe&gt;/);assert.match(elements.mediaPreview.innerHTML,/S01E01/);assert.match(elements.mediaPreview.innerHTML,/S01E02/);assert.match(elements.mediaPreview.innerHTML,/2/);assert.match(elements.mediaPreview.innerHTML,/&lt;sample&gt;/);assert.equal(elements.mediaApplyBtn.disabled,false);
 await ctx.applyMediaScrape();assert.deepEqual(calls.find(x=>x.url.endsWith('/apply')).body,{preview_token:'preview-token',confirm_move:true});
 assert.equal(elements.mediaApplyBtn.disabled,true);assert.match(elements.mediaStatus.textContent,/后台|运行|running/i);
});
test('later-opened tasks reject stale success/error responses and use edited search fields',async()=>{
 const {ctx,elements,calls}=harness(),first=deferred(),second=deferred();
 ctx.api=async(url,opts)=>{calls.push({url,body:JSON.parse(opts.body)});return calls.length===1?first.promise:second.promise};
 const a=ctx.openMediaScrape('a'),b=ctx.openMediaScrape('b');
 second.resolve({data:{search_token:'b-token',query:{title:'Task B',kind:'movie',year:2001},file_count:1,candidates:[]}});await b;
 first.resolve({data:{search_token:'a-token',query:{title:'STALE A',kind:'tv',year:1990},candidates:[{Name:'STALE'}]}});await a;
 assert.equal(elements.mediaQuery.value,'Task B');assert.doesNotMatch(elements.mediaCandidates.innerHTML,/STALE/);
 elements.mediaQuery.value=' Edited title ';elements.mediaKind.value='tv';elements.mediaYear.value='2022';
 await ctx.searchMediaScrape();assert.deepEqual(calls.at(-1),{url:'/api/tasks/b/media/search',body:{query:'Edited title',kind:'tv',year:2022}});
 const error=deferred();ctx.api=async()=>error.promise;const staleError=ctx.openMediaScrape('error-task');ctx.closeMediaScrape();
 ctx.api=async()=>({data:{search_token:'c',query:{title:'Task C',kind:'movie'},candidates:[]}});await ctx.openMediaScrape('c');
 error.reject(Error('STALE ERROR'));await staleError;assert.doesNotMatch(elements.mediaStatus.textContent,/STALE/);assert.equal(elements.mediaQuery.value,'Task C');
});
function mediaService(h,overrides={}){
 const defaults={search:{search_token:'s',query:{title:'Show',kind:'tv',year:2020},file_count:2,candidates:[{Name:'Show',ProductionYear:2020,ProviderIds:{Tmdb:'123'}}]},preview:{preview_token:'p',output_dir:'/shows/Show',kind:'tv',title:'Show',files:[{source:'a.mkv',destination:'/shows/Show/S01E01.mkv'}],skipped:[],source_preserved:false,operation:'move',source_removed_after_verification:true},apply:{job_id:'j',status:'running'},j:{status:'running'}};
 h.ctx.api=async(url,opts)=>{const action=url.split('/').at(-1);h.calls.push({url,body:opts?.body&&JSON.parse(opts.body),method:opts?.method||'GET'});return {data:typeof overrides[action]==='function'?await overrides[action]():overrides[action]??defaults[action]}};
}
async function ready(h){await h.ctx.openMediaScrape('task');await h.ctx.previewMediaScrape(0)}
async function tick(h){assert.equal(h.timers.size,1);const [id,{fn,delay}]=[...h.timers][0];assert.equal(delay,1500);h.timers.delete(id);await fn()}
test('jobs poll at 1.5s, close does not cancel, reopening resumes and terminal states stop polling',async()=>{
 const h=harness();let status='running';mediaService(h,{j:()=>({status,result:status==='done'?{output_dir:'/shows/<safe>',file_count:2}:undefined})});await ready(h);await h.ctx.applyMediaScrape();
 assert.equal(h.timers.size,1);assert.equal(h.elements.mediaSearchBtn.disabled,true);await tick(h);
 const before=h.calls.length;h.ctx.closeMediaScrape();assert.equal(h.timers.size,0);assert.equal(h.calls.length,before);
 await h.ctx.openMediaScrape('task');assert.equal(h.calls.filter(x=>x.url.endsWith('/search')).length,1);assert.equal(h.timers.size,1);assert.equal(h.elements.mediaApplyBtn.disabled,true);
 status='done';await tick(h);assert.equal(h.timers.size,0);assert.match(h.elements.mediaStatus.textContent,/完成|complete/i);assert.match(h.elements.mediaJobResult.textContent,/\/shows\/<safe>/);assert.equal(h.elements.mediaSearchBtn.disabled,false);assert.equal(h.elements.mediaApplyBtn.disabled,true);
 const err=harness();mediaService(err,{j:()=>({status:'error',error:'<bad> write failed'})});await ready(err);await err.ctx.applyMediaScrape();if(err.timers.size)await tick(err);assert.equal(err.timers.size,0);assert.match(err.elements.mediaStatus.textContent,/write failed/);assert.equal(err.elements.mediaApplyBtn.disabled,true);
});
test('closing during apply retains pending job; duplicate actions and stale status cannot affect reopened tasks',async()=>{
 const h=harness(),apply=deferred();mediaService(h,{apply:()=>apply.promise});await ready(h);
 const pending=h.ctx.applyMediaScrape();await h.ctx.applyMediaScrape();assert.equal(h.calls.filter(x=>x.url.endsWith('/apply')).length,1);
 assert.equal(h.elements.mediaApplyBtn.disabled,true);h.ctx.closeMediaScrape();const reopened=h.ctx.openMediaScrape('task');assert.equal(h.elements.mediaSearchBtn.disabled,true);
 apply.resolve({job_id:'j',status:'running'});await pending;await reopened;assert.equal(h.calls.filter(x=>x.url.endsWith('/search')).length,1);assert.equal(h.timers.size,1);
 const poll=deferred();mediaService(h,{j:()=>poll.promise});const stale=tick(h);h.ctx.closeMediaScrape();await h.ctx.openMediaScrape('new-task');
 poll.resolve({status:'error',error:'OLD JOB ERROR'});await stale;assert.doesNotMatch(h.elements.mediaStatus.textContent,/OLD JOB ERROR/);assert.equal(h.timers.size,0);assert.equal(h.elements.mediaSearchBtn.disabled,false);
});
test('stale previews are ignored, edits invalidate confirmation, and unsafe/empty previews never apply',async()=>{
 const h=harness(),preview=deferred();mediaService(h,{preview:()=>preview.promise});await h.ctx.openMediaScrape('a');const pending=h.ctx.previewMediaScrape(0);await h.ctx.previewMediaScrape(0);assert.equal(h.calls.filter(x=>x.url.endsWith('/preview')).length,1);
 await h.ctx.openMediaScrape('b');preview.resolve({preview_token:'old',title:'OLD PREVIEW',source_preserved:false,operation:'move',source_removed_after_verification:true,files:[{source:'old',destination:'old'}]});await pending;assert.doesNotMatch(h.elements.mediaPreview.innerHTML,/OLD PREVIEW/);assert.equal(h.elements.mediaApplyBtn.disabled,true);
 mediaService(h);await ready(h);h.elements.mediaQuery.value='Changed';h.elements.mediaQuery.listeners.input();assert.equal(h.elements.mediaApplyBtn.disabled,true);await h.ctx.applyMediaScrape();assert.equal(h.calls.filter(x=>x.url.endsWith('/apply')).length,0);
 for(const value of [{preview_token:'bad',files:[{source:'a',destination:'b'}],source_preserved:true,operation:'copy'},{preview_token:'empty',files:[],source_preserved:false,operation:'move',source_removed_after_verification:true}]){mediaService(h,{preview:value});await ready(h);assert.equal(h.elements.mediaApplyBtn.disabled,true);await h.ctx.applyMediaScrape()}
 assert.equal(h.calls.filter(x=>x.url.endsWith('/apply')).length,0);
});
test('normal output settings have bilingual labels, defaults, and load/save round trips',async()=>{
 assert.ok(/id="showsOutputPath"/.test(html),'shows input missing');assert.ok(/id="moviesOutputPath"/.test(html),'movies input missing');
 const h=harness();let store={};h.ctx.api=async(url,opts)=>{assert.equal(url,'/api/settings');if(opts?.method==='POST')store=JSON.parse(opts.body);return {data:store}};
 await h.ctx.loadSettings();assert.equal(h.elements.showsOutputPath.value,'/shows');assert.equal(h.elements.moviesOutputPath.value,'/movies');
 for(const language of ['zh','en']){
  h.run(`lang='${language}'`);assert.notEqual(h.ctx.tr('showsOutputPath'),'showsOutputPath');assert.notEqual(h.ctx.tr('moviesOutputPath'),'moviesOutputPath');
  h.elements.language.value=language;h.elements.showsOutputPath.value=' /custom/shows ';h.elements.moviesOutputPath.value=' /custom/movies ';
  await h.ctx.saveSettings();assert.equal(store.shows_output_path,'/custom/shows');assert.equal(store.movies_output_path,'/custom/movies');assert.equal(h.elements.showsOutputPath.value,'/custom/shows');assert.equal(h.elements.moviesOutputPath.value,'/custom/movies');
 }
 h.elements.showsOutputPath.value='';h.elements.moviesOutputPath.value='';await h.ctx.saveSettings();assert.equal(store.shows_output_path,'/shows');assert.equal(store.movies_output_path,'/movies');
});
test('permanently missing jobs stop polling and allow a new search',async()=>{
 const h=harness();mediaService(h);await ready(h);await h.ctx.applyMediaScrape();
 h.ctx.api=async()=>{throw Object.assign(new Error('job expired; preview again'),{status:400})};
 await tick(h);assert.equal(h.timers.size,0);assert.equal(h.elements.mediaSearchBtn.disabled,false);assert.match(h.elements.mediaStatus.textContent,/expired/);
 h.ctx.closeMediaScrape();await h.ctx.openMediaScrape('task');assert.equal(h.timers.size,0);assert.equal(h.elements.mediaSearchBtn.disabled,false);
 mediaService(h);await h.ctx.searchMediaScrape();assert.equal(h.elements.mediaSearchBtn.disabled,false);assert.match(h.elements.mediaCandidates.innerHTML,/Show/);
});
test('move requires explicit confirmation, cancels safely, and rejects legacy retention previews',async()=>{
 const h=harness();mediaService(h);await ready(h);let warning='';h.ctx.confirm=msg=>{warning=msg;return false};
 await h.ctx.applyMediaScrape();assert.match(warning,/移动/);assert.match(warning,/源文件/);assert.equal(h.calls.filter(x=>x.url.endsWith('/apply')).length,0);
 h.ctx.confirm=()=>true;await h.ctx.applyMediaScrape();assert.equal(h.calls.find(x=>x.url.endsWith('/apply')).body.confirm_move,true);
 const old=harness();mediaService(old,{preview:{preview_token:'legacy',files:[{source:'a',destination:'b'}],source_preserved:true}});await ready(old);assert.equal(old.elements.mediaApplyBtn.disabled,true);
 for(const language of ['zh','en']){h.run(`lang='${language}'`);assert.notEqual(h.ctx.tr('mediaConfirmMove'),'mediaConfirmMove')}
});
test('lost accepted apply response recovers with the same token and loads terminal result',async()=>{
 const h=harness();mediaService(h);await ready(h);const prior=h.ctx.api;let attempts=0,polls=0,confirmed=0;
 h.ctx.confirm=()=>{confirmed++;return true};
 h.ctx.api=async(url,opts)=>{if(url.endsWith('/apply')){attempts++;assert.equal(JSON.parse(opts.body).preview_token,'p');if(attempts===1)throw new Error('lost response');return {data:{job_id:'accepted-job',status:'done'}}}if(url.endsWith('/accepted-job')){polls++;return {data:{status:'done',result:{moved:1,source_removed:1}}}}return prior(url,opts)};
 await h.ctx.applyMediaScrape();assert.equal(h.timers.size,1);assert.equal(h.elements.mediaSearchBtn.disabled,true);
 h.ctx.closeMediaScrape();assert.equal(h.timers.size,0);await h.ctx.openMediaScrape('task');
 if(h.timers.size)await tick(h);if(h.timers.size)await tick(h);
 assert.equal(attempts,2);assert.equal(confirmed,1);assert.equal(polls,1);assert.equal(h.timers.size,0);assert.match(h.elements.mediaJobResult.textContent,/source_removed/);
});
(async()=>{let failed=0;for(const [name,fn] of tests){try{await fn();console.log('PASS:',name)}catch(e){failed++;console.error('FAIL:',name,e)}}if(failed)process.exitCode=1})()
