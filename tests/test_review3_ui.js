// Review-3 UI checks: sponsor page markup/links, QR lightbox behaviour and the
// actress-works refresh caller, run against the production JS from web.py in a
// Node VM with fake DOM/API objects. Run: node tests/test_review3_ui.js
const fs=require('fs'),vm=require('vm'),path=require('path'),assert=require('node:assert/strict');
const source=fs.readFileSync(path.join(__dirname,'../web.py'),'utf8');
const html=source.split("INDEX_HTML = r'''")[1].split("'''")[0];
const script=html.match(/<script>([\s\S]*?)<\/script>/)[1];
new vm.Script(script); // whole production script must parse
function fn(name){
 let a=script.indexOf('async function '+name+'(');if(a<0)a=script.indexOf('function '+name+'(');assert(a>=0,name);
 for(let i=script.indexOf('{',a);i>=0;i=script.indexOf('}',i+1)){const piece=script.slice(a,i+1);try{new vm.Script(piece);return piece}catch(e){}}
 throw new Error('cannot extract '+name);
}
const attr=(tag,name)=>(tag.match(new RegExp('\\b'+name+'="([^"]*)"'))||[])[1];
// i18n dictionary (zh + en)
const T=vm.runInNewContext(script.slice(script.indexOf('const T='),script.indexOf('\n// Sponsor QR lightbox'))+';T');
(async()=>{
 const support=html.slice(html.indexOf('<section id="support"'),html.indexOf('</section>',html.indexOf('<section id="support"')));
 // 1. One intro block followed by exactly four equal cards in one grid.
 assert.equal((support.match(/class="card supportIntroCard"/g)||[]).length,1);
 assert.equal((support.match(/class="supportGrid section"/g)||[]).length,1);
 const cards=support.split('<article class="supportBox">').slice(1);assert.equal(cards.length,4);
 const want=[
  ['telegramContact','/assets/tele.png','https://t.me/FOW_T','openTelegram'],
  ['wechatSponsor','/assets/sponsor/sponsor-wechat.png',null,null],
  ['alipaySponsor','/assets/sponsor/sponsor-alipay.png','https://qr.alipay.com/tsx12924ku3uecvqg7nxp35','openAlipay'],
  ['paypalSponsor','/assets/sponsor/sponsor-paypal.png','https://www.paypal.com/qrcodes/managed/f1384a5e-3552-4acd-9922-9b5a6a9d07f7','openPaypal'],
 ];
 cards.forEach((card,i)=>{const [title,src,href,label]=want[i];
  assert.match(card,new RegExp('data-i18n="'+title+'"'));
  // QR thumbnail is a real button (keyboard + screen reader) that opens the lightbox.
  const btn=card.match(/<button[^>]*class="supportQrBtn"[^>]*>/)[0];
  assert.equal(attr(btn,'type'),'button');assert.equal(attr(btn,'onclick'),'openSupportQr(this)');assert.equal(attr(btn,'aria-haspopup'),'dialog');
  for(const id of attr(btn,'aria-labelledby').split(' '))assert(html.includes(`id="${id}"`),id);
  assert.equal(attr(card.match(/<img[^>]*>/)[0],'src'),src);
  const links=[...card.matchAll(/<a [^>]*>/g)].map(m=>m[0]);
  if(href){assert.equal(links.length,1);const a=links[0];
   assert.equal(attr(a,'href'),href);assert.equal(attr(a,'target'),'_blank');assert.equal(attr(a,'rel'),'noopener noreferrer');assert.equal(attr(a,'data-i18n'),label);}
  else{assert.equal(links.length,0);assert.match(card,/data-i18n="wechatHint"/)}
 });
 // Every external link on the page opens safely.
 for(const a of [...html.matchAll(/<a [^>]*target="_blank"[^>]*>/g)].map(m=>m[0]))assert.equal(attr(a,'rel'),'noopener noreferrer',a);
 // 2. i18n: every key used on the sponsor page / lightbox exists in zh and en; HTML fallback == zh.
 const lightbox=html.match(/<dialog id="supportLightbox"[\s\S]*?<\/dialog>/)[0];
 for(const m of (support+lightbox).matchAll(/data-i18n="([^"]+)">([^<]*)</g)){
  assert(T.zh[m[1]]&&T.en[m[1]],m[1]);assert.equal(m[2],T.zh[m[1]],m[1]);}
 assert.equal(T.zh.wechatHint,'请用另一台设备扫码，或在微信中长按识别');
 assert.equal(T.zh.openTelegram,'打开 Telegram');assert.equal(T.zh.openAlipay,'手机打开支付宝');assert.equal(T.zh.openPaypal,'打开 PayPal');
 assert.match(T.zh.sponsorText1,/AI/);assert.match(T.zh.sponsorText1,/token/);
 // Masking sentence is accurate: payment QR codes masked, Telegram shows the contact handle.
 assert.match(T.zh.sponsorText2,/收款码/);assert.match(T.zh.sponsorText2,/@FOW_T/);assert.doesNotMatch(T.zh.sponsorText2,/二维码中的个人头像/);
 assert.match(T.en.sponsorText2,/payment QR codes are masked/);assert.match(T.en.sponsorText2,/@FOW_T/);
 // 3. Lightbox markup: modal dialog, any click closes, focus restored on close.
 assert.equal(attr(lightbox,'onclick'),'closeSupportQr()');assert.equal(attr(lightbox,'onclose'),'supportQrClosed()');
 assert.equal(attr(lightbox,'aria-labelledby'),'supportLightboxTitle');assert.match(lightbox,/<button type="button"/);
 // 4. Lightbox behaviour (native dialog path).
 function harness(native){
  const els={};const focused=[];
  const dlg={open:false,attrs:{},setAttribute(k,v){this.attrs[k]=v},removeAttribute(k){delete this.attrs[k]},hasAttribute(k){return k in this.attrs}};
  if(native){dlg.showModal=function(){if(this.open)throw new Error('already open');this.open=true};dlg.close=function(){this.open=false;c.supportQrClosed()}}
  els.supportLightbox=dlg;els.supportLightboxImg={src:'',alt:''};els.supportLightboxTitle={textContent:''};
  const img={getAttribute:k=>({src:'/assets/sponsor/sponsor-alipay.png',alt:'Alipay QR'})[k]};
  const btn={querySelector:s=>s==='img'?img:null,closest:s=>s==='.supportBox'?{querySelector:q=>q==='h3'?{textContent:'支付宝赞助'}:null}:null,focus(){focused.push('btn')}};
  const c={document:{getElementById:id=>els[id]}};vm.createContext(c);
  vm.runInContext('let supportQrTrigger=null;\n'+['openSupportQr','closeSupportQr','supportQrClosed'].map(fn).join('\n'),c);
  return {c,dlg,els,btn,focused};
 }
 {const {c,dlg,els,btn,focused}=harness(true);
  c.openSupportQr(btn);assert.equal(dlg.open,true);assert.equal(els.supportLightboxImg.src,'/assets/sponsor/sponsor-alipay.png');
  assert.equal(els.supportLightboxImg.alt,'Alipay QR');assert.equal(els.supportLightboxTitle.textContent,'支付宝赞助');
  c.openSupportQr(btn);// second open while open must not throw (showModal on an open dialog throws)
  c.closeSupportQr();assert.equal(dlg.open,false);assert.deepEqual(focused,['btn']);
  c.closeSupportQr();assert.deepEqual(focused,['btn']);} // closing twice is a no-op
 {const {c,dlg,btn,focused}=harness(false); // no <dialog> support: attribute fallback
  c.openSupportQr(btn);assert(dlg.hasAttribute('open'));c.closeSupportQr();assert(!dlg.hasAttribute('open'));assert.deepEqual(focused,['btn']);}
 // 5. Actress works: GET never asks for refresh; the re-fetch button POSTs.
 assert(!/refresh=/.test(script),'no refresh= query in UI JS');
 assert.match(fn('loadWorks'),/\/api\/actresses\/\$\{encodeURIComponent\(selectedActress\)\}\/works\?\$\{qs\}/);
 {const calls=[];const els={workCount:{value:'15'},since:{value:'2025-01-01'},works:{innerHTML:''},refreshWorksBtn:{disabled:false}};
  const c={document:{getElementById:id=>els[id]},selectedActress:'星宮 一花/x',worksReq:0,workCard:w=>`<i>${w.code}</i>`,esc:x=>String(x),loadActresses:async()=>{},
   api:async(url,opts)=>{calls.push([url,opts]);assert.equal(els.refreshWorksBtn.disabled,true);return {data:{works:[{code:'SONE-1'}]}}}};
  vm.createContext(c);vm.runInContext(fn('refreshSelectedWorks'),c);await c.refreshSelectedWorks();
  assert.equal(calls.length,1);assert.equal(calls[0][0],'/api/actresses/%E6%98%9F%E5%AE%AE%20%E4%B8%80%E8%8A%B1%2Fx/works/refresh');
  assert.equal(calls[0][1].method,'POST');assert.deepEqual(JSON.parse(calls[0][1].body),{count:15,since:'2025-01-01'});
  assert.equal(els.works.innerHTML,'<i>SONE-1</i>');assert.equal(els.refreshWorksBtn.disabled,false);
  c.api=async()=>{throw new Error('boom')};await c.refreshSelectedWorks();assert.match(els.works.innerHTML,/boom/);assert.equal(els.refreshWorksBtn.disabled,false);}
 console.log('PASS: review3 UI (sponsor cards/links/i18n, QR lightbox open/close/focus, works refresh via POST)');
})().catch(e=>{console.error(e);process.exit(1)});
