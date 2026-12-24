// Cloudflare Workers staging-only connectivity probe. No user-data migration or Railway access.
const JSON_HEADERS = { 'content-type': 'application/json; charset=utf-8', 'cache-control': 'no-store' };
const reply = (data, status = 200) => new Response(JSON.stringify(data), {status, headers: JSON_HEADERS});
function authorizedSecret(request, env) {
  const expected = env.WEBHOOK_SECRET;
  const provided = request.headers.get('x-telegram-bot-api-secret-token');
  if (typeof expected !== 'string' || expected.length < 24 || typeof provided !== 'string' || provided.length !== expected.length) return false;
  let diff = 0;
  for (let i=0;i<expected.length;i++) diff |= expected.charCodeAt(i)^provided.charCodeAt(i);
  return diff===0;
}
function correctTester(update, env) {
  const m = update?.message;
  return typeof env.TESTER_ID === 'string' && /^\d+$/.test(env.TESTER_ID) && m?.chat?.type === 'private' && String(m?.from?.id) === env.TESTER_ID && String(m?.chat?.id) === env.TESTER_ID;
}
async function probeDatabase(env) {
  if (!env.DB) throw new Error('D1 binding unavailable');
  let row=await env.DB.prepare('SELECT 1 AS ok').first();
  if (row?.ok!==1) throw new Error('Unexpected D1 response');
  // Deliberately never query migration tables or access real bot user data.
  return true;
}
async function probeMail(fetchImpl=fetch) {
  let response;
  try {
    // Match the provider's documented JSON-LD format and original bot endpoint.
    response=await fetchImpl('https://api.mail.tm/domains',{headers:{Accept:'application/ld+json','User-Agent':'TelegramTempMailBot/3.1'},redirect:'error',signal:AbortSignal.timeout(12000)});
  } catch(e) { return {ok:false, code:e?.name==='TimeoutError'||e?.name==='AbortError'?'TIMEOUT':'NETWORK'}; }
  if (!response.ok) return {ok:false, code:'HTTP '+response.status};
  let data;
  try {data=await response.json();} catch {return {ok:false,code:'INVALID_JSON'};}
  const domains=Array.isArray(data)?data:(data?.['hydra:member']??data?.member??data?.data);
  if (!Array.isArray(domains)) return {ok:false,code:'UNEXPECTED_FORMAT'};
  const active=domains.filter(d=>typeof d?.domain==='string'&&d.domain.length>0&&d.isActive!==false&&d.isPrivate!==true);
  if (!active.length) return {ok:false,code:'NO_PUBLIC_DOMAINS'};
  return {ok:true,count:active.length};
}
async function telegram(env, chatId, text, fetchImpl=fetch) {
  if (!env.BOT_TOKEN || !/^\d+:[A-Za-z0-9_-]+$/.test(env.BOT_TOKEN)) throw new Error('Bot token missing');
  let r=await fetchImpl(`https://api.telegram.org/bot${env.BOT_TOKEN}/sendMessage`,{
    method:'POST',headers:{'content-type':'application/json'},body:JSON.stringify({chat_id:chatId,text}),redirect:'error'
  });
  if (!r.ok) throw new Error('Telegram request failed');
  const j=await r.json();if(j.ok!==true)throw new Error('Telegram rejected message');
}
async function handle(request,env, fetchImpl=fetch) {
  const url=new URL(request.url);
  if (request.method==='GET' && url.pathname==='/health') return reply({status:'ok',mode:'staging-only'});
  if (request.method!=='POST' || url.pathname!=='/telegram') return reply({status:'not_found'},404);
  if (!authorizedSecret(request,env)) return reply({status:'unauthorized'},403);
  let update;
  try { update=await request.json(); } catch { return reply({status:'bad_request'},400); }
  if (!correctTester(update,env)) return reply({ok:true});
  const text=update.message.text?.trim()?.split(/\s/)[0]?.split('@')[0];
  const chatId=update.message.chat.id;
  try {
    if (text==='/start') await telegram(env,chatId,'نسخة اختبار مستقلة ✅\nللتأكد من D1: /db\nلاختبار مزود البريد: /mail\nهذه النسخة لا تستخدم بيانات البوت الأساسي.',fetchImpl);
    else if (text==='/db') {
      let good=false;try {good=await probeDatabase(env);}catch{}
      await telegram(env,chatId,good?'اتصال D1 ناجح ✅':'اتصال D1 غير جاهز ❌',fetchImpl);
    } else if (text==='/mail') {
      const result=await probeMail(fetchImpl);
      await telegram(env,chatId,result.ok?'الاتصال بمزود البريد ناجح ✅\nعدد النطاقات المتاحة: '+result.count:'مزود البريد غير متاح حالياً ❌\nالتشخيص: '+result.code,fetchImpl);
    } else await telegram(env,chatId,'النسخة التجريبية: /start /db /mail',fetchImpl);
    return reply({ok:true});
  } catch { return reply({status:'temporary_failure'},503); }
}
export default {fetch(request,env){return handle(request,env);}};
export {handle,authorizedSecret,correctTester,probeDatabase,probeMail};
