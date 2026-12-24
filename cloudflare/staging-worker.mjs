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
  const response=await fetchImpl('https://api.mail.tm/domains?page=1',{headers:{Accept:'application/json'},redirect:'error'});
  if (!response.ok) throw new Error('Mail service unavailable');
  const data=await response.json();
  const domains=data['hydra:member'];
  if (!Array.isArray(domains)||!domains.some(d=>d.isActive)) throw new Error('No active mail domain');
  return true;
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
      let good=false;try {good=await probeMail(fetchImpl);}catch{}
      await telegram(env,chatId,good?'الاتصال بمزود البريد ناجح ✅':'مزود البريد غير متاح حالياً ❌',fetchImpl);
    } else await telegram(env,chatId,'النسخة التجريبية: /start /db /mail',fetchImpl);
    return reply({ok:true});
  } catch { return reply({status:'temporary_failure'},503); }
}
export default {fetch(request,env){return handle(request,env);}};
export {handle,authorizedSecret,correctTester,probeDatabase,probeMail};
