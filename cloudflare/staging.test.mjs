import {test} from 'node:test';
import assert from 'node:assert/strict';
import {handle,probeMail} from './staging-worker.mjs';
const env={BOT_TOKEN:'123456:TEST-token',WEBHOOK_SECRET:'not-a-production-secret-example123',TESTER_ID:'12345678',DB:{prepare(q){assert.equal(q,'SELECT 1 AS ok');return {first:async()=>({ok:1})};}}};
const telegramCalls=[];
const mockFetch=async (url,opt)=>{if(url==='https://api.mail.tm/domains')return Response.json({'hydra:member':[{domain:'example.test',isActive:true,isPrivate:false}]});assert.match(url,/\/sendMessage$/);telegramCalls.push(JSON.parse(opt.body));return Response.json({ok:true});};
function update(text,user=12345678,secret=env.WEBHOOK_SECRET){return new Request('https://example.test/telegram',{method:'POST',headers:{'x-telegram-bot-api-secret-token':secret},body:JSON.stringify({message:{chat:{id:user,type:'private'},from:{id:user},text}})});}
test('unauthenticated requests are denied',async()=>{let r=await handle(update('/start',12345678,'wrong'),env,mockFetch);assert.equal(r.status,403);assert.equal(telegramCalls.length,0);});
test('health endpoint reveals no application data',async()=>{let r=await handle(new Request('https://example.test/health'),env,mockFetch);assert.deepEqual(await r.json(),{status:'ok',mode:'staging-only'});});
test('unauthorized Telegram users are ignored',async()=>{let before=telegramCalls.length;let r=await handle(update('/db',7654321),env,mockFetch);assert.equal(r.status,200);assert.equal(telegramCalls.length,before);});
test('authorized start, DB, and mail commands',async()=>{for(const t of ['/start','/db','/mail'])assert.equal((await handle(update(t),env,mockFetch)).status,200);assert.match(telegramCalls.at(-2).text,/D1 ناجح/);assert.match(telegramCalls.at(-1).text,/البريد ناجح/);});
test('no data-access commands exist',async()=>{let r=await handle(update('/export'),env,mockFetch);assert.equal(r.status,200);assert.match(telegramCalls.at(-1).text,/النسخة التجريبية/);});

test('mail errors distinguish status and format',async()=>{assert.equal((await probeMail(async()=>new Response('',{status:403}))).code,'HTTP 403');assert.deepEqual(await probeMail(async()=>Response.json({unknown:[]})),{ok:false,code:'UNEXPECTED_FORMAT'});assert.deepEqual(await probeMail(async()=>Response.json([{domain:'example.test',isActive:true,isPrivate:false}])),{ok:true,count:1});});

test('safe WAF details include ray and error code without full page',async()=>{const r=await probeMail(async()=>new Response('<html><title>Attention Required | Cloudflare</title><p>Error 1020</p>private-page-sample</html>',{status:403,headers:{server:'cloudflare','content-type':'text/html','cf-ray':'aabbccdd11223344-FRA'}}));assert.equal(r.code,'HTTP 403');assert.match(r.detail,/Ray ID: aabbccdd11223344-FRA/);assert.match(r.detail,/Cloudflare code: 1020/);assert.doesNotMatch(r.detail,/private-page-sample/);});
test('HTML or Cloudflare server header by itself does not prove WAF',async()=>{const r=await probeMail(async()=>new Response('<html>Forbidden</html>',{status:403,headers:{server:'cloudflare','content-type':'text/html'}}));assert.match(r.detail,/غير محسوم/);});

test('probe uses the original direct GET request headers',async()=>{
  const result=await probeMail(async(url,opt)=>{
    assert.equal(url,'https://api.mail.tm/domains');
    assert.equal(opt.headers.Accept,'*/*');
    assert.equal(opt.headers['User-Agent'],'TelegramTempMailBot/3.1');
    assert.equal(opt.redirect,'error');
    return Response.json({'hydra:member':[{domain:'example.test',isActive:true}]});
  });
  assert.equal(result.ok,true);
});
test('explicit empty 403 details do not imply a Cloudflare challenge',async()=>{
  const result=await probeMail(async()=>new Response(null,{status:403,headers:{server:'cloudflare','content-length':'0','cf-ray':'aabbccdd11223344-AMS'}}));
  assert.match(result.detail,/Probe: mail-v2/);
  assert.match(result.detail,/CF-Mitigated: absent/);
  assert.match(result.detail,/Content-Length: 0/);
  assert.match(result.detail,/Body: empty \| 0 bytes sampled/);
  assert.match(result.detail,/سبب الرفض غير محسوم/);
});
test('challenge marker is explicit but private body and headers are not exposed',async()=>{
  const result=await probeMail(async()=>new Response('<html>Forbidden private-value-123</html>',{status:403,headers:{'cf-mitigated':'challenge','content-type':'text/html','set-cookie':'private-cookie-456'}}));
  assert.match(result.detail,/CF-Mitigated: challenge/);
  assert.match(result.detail,/Cloudflare challenge/);
  assert.match(result.detail,/Body: HTML/);
  assert.match(result.detail,/Signals: access-denied/);
  assert.doesNotMatch(result.detail,/private-value|private-cookie/);
});
test('response sample is bounded and does not expose arbitrary body text',async()=>{
  const result=await probeMail(async()=>new Response('private-value'.repeat(2000),{status:403}));
  assert.match(result.detail,/8192 bytes sampled \(cap reached\)/);
  assert.doesNotMatch(result.detail,/private-value/);
});
