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

test('mail errors distinguish status and format',async()=>{assert.deepEqual(await probeMail(async()=>new Response('',{status:403})),{ok:false,code:'HTTP 403'});assert.deepEqual(await probeMail(async()=>Response.json({unknown:[]})),{ok:false,code:'UNEXPECTED_FORMAT'});assert.deepEqual(await probeMail(async()=>Response.json([{domain:'example.test',isActive:true,isPrivate:false}])),{ok:true,count:1});});
