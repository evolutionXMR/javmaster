// Execute production JS functions with isolated DOM/API mocks; no real requests.
const fs=require('fs'),vm=require('vm'),assert=require('node:assert/strict');
const source=fs.readFileSync(require('path').join(__dirname,'../web.py'),'utf8');
function extract(start,end){const a=source.indexOf(start);assert(a>=0);const b=source.indexOf(end,a+start.length);assert(b>a);return source.slice(a,b)}
const code=extract('function taskTable(', '\nfunction ')+extract('function bulkScrapeSummary(', 'async function scrapeTask(');
function context(rows,accept=true){
 const elements={}; const events=[],posts=[];
 const ctx={lang:'zh',esc:s=>String(s??'').replaceAll('<','&lt;').replaceAll('"','&quot;'),tr:k=>k,isPausedTaskStatus:()=>false,
 document:{getElementById:id=>elements[id]??=( {style:{},classList:{add(){},remove(){}},value:'',disabled:false})},
 confirm:s=>{events.push(['confirm',s]);return accept},alert:s=>events.push(['alert',s]),log:()=>{},loadDone:async()=>{},loadHealth:async()=>{},
 api:async(url,opts)=>{if(!opts)return {data:rows};posts.push(url);if(url.includes('/bad/'))throw Error('mock failure');return {data:{}}}};
 vm.createContext(ctx);vm.runInContext(code,ctx);return {ctx,events,posts,elements};
}
(async()=>{
 const rows=[{id:'ok',media_type:'jav',jav_scrape_eligible:true},{id:'bad',media_type:'jav',jav_scrape_eligible:true},{id:'film',media_type:'tv_movie',jav_scrape_eligible:false},{id:'unknown',media_type:'unknown',jav_scrape_eligible:false},{id:'legacy'}].map(x=>({...x,short_name:x.id,status:'done'}));
 const {ctx,posts,events,elements}=context(rows);
 for(const page of ['running','done']){
  const html=ctx.taskTable(rows,page);assert.match(html,/JAV/);assert.match(html,/普通影视/);assert.match(html,/未知/);
  if(page==='done') {const trs=html.match(/<tr>.*?<\/tr>/g).slice(1);assert.match(trs[0],/scrapeTask\(/);assert(!trs[0].includes('disabled'));for(const row of trs.slice(2)){assert.doesNotMatch(row,/scrapeTask\(|JAV 刮削/);assert.match(row,/deleteTask\(/)}}else{assert.doesNotMatch(html,/scrapeTask\(/);assert.match(html,/controlTask\(/)}
 }
 await ctx.scrapeAllDoneTasks();assert.deepEqual(posts,['/api/tasks/ok/scrape','/api/tasks/bad/scrape']);
 const confirm=events.find(e=>e[0]==='confirm')[1];assert.match(confirm,/JAV.*2/);assert.match(confirm,/跳过.*3/);
 assert.match(elements.scrapeStatus.textContent,/1\/2/);assert.match(elements.scrapeStatus.textContent,/跳过.*3/);assert.match(elements.scrapeStatus.textContent,/mock failure/);assert.equal(elements.scrapeAllDoneBtn.disabled,false);
 const canceled=context(rows,false);await canceled.ctx.scrapeAllDoneTasks();assert.equal(canceled.posts.length,0);
 const none=context(rows.slice(2));await none.ctx.scrapeAllDoneTasks();assert.equal(none.posts.length,0);assert(!none.events.some(e=>e[0]==='confirm'));assert.match(none.elements.scrapeStatus.textContent,/跳过.*3/);
 console.log('PASS: badges both pages, hidden non-JAV scrape controls, eligible-only sequential batch, counts, failure, cancel, all-skipped');
})().catch(e=>{console.error(e);process.exit(1)});

