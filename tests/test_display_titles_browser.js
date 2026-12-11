// Run with RUN_DISPLAY_BROWSER=1 and playwright-core + Chromium (optional CHROME_BIN).
// Intercept every request before opening the page. No actual server, library or translator.
const assert=require('node:assert/strict'),fs=require('node:fs'),path=require('node:path');
if(process.env.RUN_DISPLAY_BROWSER!=='1'){
  console.log('SKIP: set RUN_DISPLAY_BROWSER=1 to exercise webpage translation in Chromium');
}else main().catch(e=>{console.error(e);process.exitCode=1});
async function main(){
 const {chromium}=require('playwright-core');
 const web=fs.readFileSync(path.join(__dirname,'../web.py'),'utf8');
 const html=web.split("INDEX_HTML = r'''")[1].split("'''")[0].replace('<!--wanted-tab-->',web.match(/WANTED_TAB = """(.*?)"""/)[1]);
 const browser=await chromium.launch({executablePath:process.env.CHROME_BIN||undefined,headless:true,args:['--no-sandbox','--disable-background-networking']});
 try{
  const context=await browser.newContext({viewport:{width:850,height:640},serviceWorkers:'block'}),page=await context.newPage();
  const settings={language:'en',web_title_translation_target:'',title_translation_target:'ja',title_translation_provider:'google_v1'};
  const movie=(title,i)=>({title,code:`DEMO-${100+i}`,date:'2000-01-01',url:'#'});
  const wanted=Array.from({length:20},(_,i)=>movie(`テストの作品 ${i}`,i));
  wanted[0].title='合成テスト & "A"';wanted[1].title=wanted[0].title;
 wanted[2].title='A:混合のテスト';wanted[3].title='日本の作品.7z';wanted[4].title='日本の作品.001';
  const rated=[movie('テストの評価',0)],works=[movie('テストの出演作',0),movie('テストの未翻訳',1),movie('/fixture/private.mkv',2),movie('magnet:?xt=fixture',3),movie('fixture-file.mp4',4),movie('fixture <b>markup',5),movie('fixture＠host',6),movie('fixture 1080p',7)];
  const actor={name:'Fixture Actor',latest_seen:'DEMO-100',new_work_title:'テストの新作',has_new_work:true};
  const allowed=new Set([...wanted.filter((_,i)=>i<2||i>4),...rated,...works.slice(0,2)].map(x=>x.title).concat(actor.new_work_title,'テストの映画','テストの失敗','テストの遅延','テストの目標変更','テストの背景'));
  const posts=[],errors=[],unexpected=[],holds=new Map();let active=0,peak=0,searchKind='movie',previewName='テストの映画';
  page.on('pageerror',e=>errors.push(e.message));
  await context.route('**/*',async route=>{
   const req=route.request(),url=new URL(req.url()),u=url.pathname;
   const send=(data,status=200)=>route.fulfill({status,json:{data}});
   if(url.origin!=='http://fixture.test'){unexpected.push(url.href);return route.abort();}
   if(u==='/')return route.fulfill({contentType:'text/html;charset=utf-8',body:html});
   if(u==='/api/health')return send({settings,updates:[],actress_updates:[]});
   if(u==='/api/settings'){if(req.method()==='POST')Object.assign(settings,req.postDataJSON());return send(settings);}
   if(u==='/api/most-wanted'||u==='/api/best-rated')return send({items:u.endsWith('best-rated')?rated:wanted,updated:1});
   if(u==='/api/watchlist/actresses')return send([actor]);
   if(u.endsWith('/works')||u.endsWith('/works/refresh'))return send({works});
   if(u==='/api/watchlist/codes')return send([{code:'DEMO-000',latest_title:'fixture resource name'}]);
   if(u.startsWith('/api/resources/'))return send([{code:'DEMO-000',title:'fixture resource.mkv',link:'magnet:?xt=fixture'}]);
   if(u==='/api/tasks/running'||u==='/api/tasks/done')return send([{id:'fixture-id',short_name:'fixture task.mkv',media_type:'tv_movie'}]);
   if(u.endsWith('/media/search'))return send({query:{title:'fixture inferred filename',kind:searchKind},candidates:[{Name:searchKind==='movie'?'テストの映画':'fixture series name',Overview:'private overview',ProviderIds:{Tmdb:'111'}}],search_token:'fixture'});
   if(u.endsWith('/media/preview'))return send({title:previewName,kind:searchKind,output_dir:'/fixture/private',files:[{source:'/fixture/file.mp4',destination:'/fixture/private/file.mp4'}]});
   if(u==='/api/display-titles/translate'){
    const body=req.postDataJSON(),titles=body.titles,target=settings.web_title_translation_target;
    if(req.method()!=='POST'||Object.keys(body).join()!=='titles'||!titles?.length||titles.length>8||!target||titles.some(t=>!allowed.has(t)))unexpected.push(JSON.stringify(body));
    posts.push({target,titles});peak=Math.max(peak,++active);
    try{for(const title of titles)if(holds.has(title))await holds.get(title).promise;
     if(titles.includes('テストの失敗'))return await send({},503);
     return await send({target,provider:'google_v1',items:titles.map(original=>({original,translated:original==='テストの未翻訳'?null:`${target} <i> ${original}`}))});
    }finally{active--;}
   }
   if(u.endsWith('/seen'))return send({cleared:0});
   if(u.startsWith('/api/'))unexpected.push(u);
   return route.fulfill({status:404,body:''});
  });
  const pause=(ms=250)=>new Promise(r=>setTimeout(r,ms));
  const tab=async id=>{await page.locator(`.tab[data-i18n="${id}"]`).click();await page.evaluate(()=>window.scrollTo(0,0));};
  const waitPaint=(root,s,target)=>page.waitForFunction(([root,s,t])=>Array.from(document.querySelectorAll(root+' [data-movie-original]')).some(n=>n.dataset.movieOriginal===s&&n.firstElementChild.textContent===`${t} <i> ${s}`&&n.lastElementChild.textContent===s&&!n.lastElementChild.hidden),[root,s,target],{timeout:5500}).catch(async e=>{console.error({root,title:s,posts,errors,unexpected,nodes:await page.locator(root+' [data-movie-original]').evaluateAll(ns=>ns.map(n=>[n.textContent,n.getBoundingClientRect().top]))});throw e});
  const sent=(s,t)=>posts.filter(p=>(!t||p.target===t)&&p.titles.includes(s)).length;
  const hold=s=>{let release;const promise=new Promise(r=>release=r);holds.set(s,{promise,release});return release;};
  async function until(fn){for(let i=0;i<125;i++){if(fn())return;await pause(40)}throw Error('timed out waiting for fixture event');}
  await page.goto('http://fixture.test/');await tab('wanted');await page.locator('#wantedList article').first().waitFor();await pause();assert.equal(posts.length,0);
  await page.locator('#wanted [data-display-hint] button').click();await page.waitForFunction(()=>document.getElementById('titleTranslationTarget').value==='ja');
  assert.equal(await page.locator('#webTitleTranslationTarget').inputValue(),'');await page.selectOption('#webTitleTranslationTarget','zh');await pause();assert.equal(posts.length,0);
  await page.click('#settingsSave');await until(()=>settings.web_title_translation_target==='zh');assert.equal(settings.title_translation_target,'ja');
  await page.waitForFunction(()=>!document.querySelector('#settingsSave').disabled);
  await tab('wanted');await waitPaint('#wanted',wanted[0].title,'zh');assert.equal(sent(wanted[0].title),1);assert.equal(sent('テストの評価'),0);assert.equal(sent('テストの出演作'),0);
  assert.equal(await page.locator('#wantedList [data-movie-original] i,#wantedList [data-movie-original] b').count(),0);assert.equal(await page.locator('#wanted [data-display-hint]').isVisible(),false);
  assert.equal(sent('テストの作品 19'),0);await page.locator('#wantedList article').last().scrollIntoViewIfNeeded();await waitPaint('#wanted','テストの作品 19','zh');
  await tab('rated');await waitPaint('#rated','テストの評価','zh');
  await tab('actresses');await waitPaint('#actressList','テストの新作','zh');await page.locator('#works [data-movie-original]').nth(1).scrollIntoViewIfNeeded();await waitPaint('#works','テストの出演作','zh');await until(()=>sent('テストの未翻訳')===1);assert.equal(await page.locator('#works [data-movie-original]').nth(1).innerText(),'テストの未翻訳');assert.equal(await page.locator('#works [data-movie-original]').count(),2);assert.equal(await page.locator('#works b').filter({hasText:'markup'}).count(),0);
  await page.click('#refreshWorksBtn');await page.locator('#works [data-movie-original]').first().scrollIntoViewIfNeeded();await waitPaint('#works','テストの出演作','zh');assert.equal(sent('テストの出演作'),1);assert.equal(sent('テストの未翻訳'),1);
  // Background watchlist, tasks and resources are data, not translatable movie metadata.
  await tab('codes');await page.waitForFunction(()=>document.querySelector('#resources').textContent.includes('fixture resource.mkv'));
  await tab('downloads');await page.click('#downloadsDoneTab');await page.locator('#done button[onclick*="openMediaScrape"]').click();await waitPaint('#mediaCandidates','テストの映画','zh');
  await page.locator('.mediaCandidate').click();await waitPaint('#mediaPreview','テストの映画','zh');assert.equal(sent('テストの映画'),1);
  previewName='fixture existing library label';await page.locator('.mediaCandidate').click();await page.waitForFunction(()=>document.querySelector('#mediaPreview h3').textContent.includes('existing library label'));assert.equal(await page.locator('#mediaPreview [data-movie-original]').count(),0);
  searchKind='tv';await page.evaluate(()=>searchMediaScrape());assert.equal(await page.locator('#mediaCandidates [data-movie-original]').count(),0);await page.evaluate(()=>closeMediaScrape());
  // HTTP error, null response and same-tab re-renders leave originals (no retry loop).
  rated[0]=movie('テストの失敗',0);await tab('rated');await until(()=>sent('テストの失敗')===1);await page.evaluate(()=>loadWanted(false,'rated'));await pause();assert.equal(sent('テストの失敗'),1);
  assert.equal(await page.locator('#rated [data-movie-original] > span').innerText(),'テストの失敗');
  // Release an old chart response after navigating away. It must not paint the hidden card.
  rated[0]=movie('テストの遅延',0);const release=hold('テストの遅延');await page.evaluate(()=>loadWanted(false,'rated'));await until(()=>sent('テストの遅延')===1);
  await tab('wanted');release();await pause();assert.equal(await page.locator('#rated [data-movie-original] > span').textContent(),'テストの遅延');
  // A persisted target change during a slow request cannot paint the old language.
  rated[0]=movie('テストの目標変更',0);const releaseTarget=hold('テストの目標変更');await tab('rated');await until(()=>sent('テストの目標変更','zh')===1);
  settings.web_title_translation_target='en';await page.evaluate(()=>loadHealth());releaseTarget();await waitPaint('#rated','テストの目標変更','en');assert.equal(sent('テストの目標変更','zh'),1);assert.equal(sent('テストの目標変更','en'),1);
  // Emulate document visibilitychange while retaining real layout/IntersectionObserver.
  await page.evaluate(()=>{Object.defineProperty(document,'hidden',{configurable:true,value:true});document.dispatchEvent(new Event('visibilitychange'));});
  rated[0]=movie('テストの背景',0);await page.evaluate(()=>loadWanted(false,'rated'));await pause();assert.equal(sent('テストの背景'),0);
  await page.evaluate(()=>{delete document.hidden;document.dispatchEvent(new Event('visibilitychange'));});await waitPaint('#rated','テストの背景','en');
  settings.web_title_translation_target='ja';await page.evaluate(()=>loadHealth());await pause();assert.equal(await page.locator('#rated [data-movie-original] > span').innerText(),'テストの背景');assert.equal(posts.filter(row=>row.target==='ja').length,0);
  settings.web_title_translation_target='';await page.evaluate(()=>loadHealth());assert.equal(await page.locator('#rated [data-movie-original] > span').innerText(),'テストの背景');
  assert.equal(await page.locator('#rated [data-display-hint]').isVisible(),true);assert.equal(settings.title_translation_target,'ja');
  assert.equal(peak,1);assert.deepEqual(errors,[]);assert.deepEqual(unexpected,[]);
  console.log(`PASS Chromium ${browser.version()}: opt-in/save/off; both charts, actress works/notice, candidate/preview; viewport, hidden tab/document, stale navigation/target, failure, escaping, original, privacy. ${posts.length} synthetic batches; largest ${Math.max(...posts.map(p=>p.titles.length))}; peak concurrent ${peak}; unexpected requests 0.`);
 }finally{await browser.close();}
}
