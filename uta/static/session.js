(() => {
 const meta=document.querySelector('meta[name=uta-session]');
 let version=meta.dataset.version;
 const send=window.fetch.bind(window);
 const retries=new Map();
 window.fetch=async (url,options={})=>{
  if(new URL(url,location.href).origin!==location.origin || !['POST','PUT','DELETE','PATCH'].includes((options.method||'GET').toUpperCase()))return send(url,options);
  const headers=new Headers(options.headers);
  headers.set('X-CSRF-Token',meta.content);
  headers.set('X-UTA-Version',version);
  const body=options.body;
  const key=options.method+url+(body instanceof FormData?JSON.stringify([...body].map(([k,v])=>[k,v instanceof File?[v.name,v.size,v.lastModified]:v])):body);
  if(!retries.has(key))retries.set(key,Array.from(crypto.getRandomValues(new Uint32Array(4))).join('-'));
  headers.set('Idempotency-Key',retries.get(key));
  const response=await send(url,{...options,headers});
  const next=response.headers.get('X-UTA-Version');
  if(next)version=next;
  if(response.status<500)retries.delete(key);
  return response;
 };
 document.addEventListener('click',e=>{
  const a=e.target.closest('a[href*="/logout"]');
  if(!a)return;
  e.preventDefault();
  const scope=location.pathname.startsWith('/candidate/')?'candidate':'accounts';
  if(scope==='candidate')Object.keys(sessionStorage).filter(k=>k.startsWith('uta-tab-draft')).forEach(k=>sessionStorage.removeItem(k));
  fetch('/logout?system='+scope,{method:'POST'}).then(r=>{if(r.ok)location.replace('/login');else location.reload()});
 });
 window.addEventListener('pageshow',e=>{if(e.persisted)location.reload()});
})();
