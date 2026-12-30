(() => {
 const meta=document.querySelector('meta[name=uta-session]');
 let version=meta.dataset.version;
 document.addEventListener('uta:version',()=>{version=meta.dataset.version});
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

(() => {
 const css=document.createElement('style');
 css.textContent=`
 @view-transition{navigation:auto}
 ::view-transition-group(*){animation-duration:170ms}
 .workspace .sidebar{view-transition-name:uta-side}
 .workspace .main-content>.header{view-transition-name:uta-head}
 .uta-prompt{border:none;border-radius:20px;padding:26px;width:min(420px,90vw);margin:auto;box-sizing:border-box;box-shadow:0 20px 65px #13203a40;color:#161e32;background:white;text-align:left}
 .uta-prompt::backdrop{background:#10193370;backdrop-filter:blur(3px)}
 .uta-prompt h2{font:700 21px/1.3 Inter,Arial;margin:16px 0 8px}
 .uta-prompt p{color:#526078;font:15px/1.55 Inter,Arial;margin:0 0 22px;white-space:pre-line}
 .uta-prompt b{display:grid;place-items:center;width:42px;height:42px;background:#fff0f2;color:#bd1636;border-radius:13px;font-size:23px}
 .uta-prompt footer{display:flex;gap:10px;justify-content:flex-end;flex-wrap:wrap}
 .uta-prompt button,.uta-action{cursor:pointer;font:600 14px Inter,Arial;color:#b31534;border:1px solid #ecd0d8;background:white;border-radius:10px;padding:11px 15px}
 .uta-action:disabled{opacity:.5;cursor:default}
 .uta-prompt button:first-child{background:#eff2f7;color:#344057;border-color:transparent}
 .uta-prompt button:last-child{background:#bf1536;color:white;border-color:transparent}
 .uta-toast{position:fixed;bottom:26px;left:50%;transform:translateX(-50%);z-index:99999;color:white;background:#10694f;font:600 14px/1.5 Inter,Arial;border-radius:12px;padding:13px 20px;box-shadow:0 8px 24px #17243d26;max-width:92vw;width:max-content}
 html.uta-loading:after{content:'';position:fixed;top:0;left:0;height:3px;z-index:99999;background:#da183e;width:85%;animation:uta-progress 2s ease-out}
 @keyframes uta-progress{from{width:0}}
 @media(prefers-reduced-motion:reduce){::view-transition-group(*),::view-transition-old(*),::view-transition-new(*),html.uta-loading:after{animation:none!important}}
 `;
 document.head.append(css);
 function promptBox(text,label='Confirm',title='Confirm change',cancel=true){
  return new Promise(resolve=>{
   const d=document.createElement('dialog');
   d.className='uta-prompt';
   d.innerHTML='<b aria-hidden="true">!</b><h2 id="uta-title"></h2><p id="uta-message"></p><footer><button type="button">Cancel</button><button type="button"></button></footer>';
   d.setAttribute('aria-labelledby','uta-title');d.setAttribute('aria-describedby','uta-message');
   d.querySelector('h2').textContent=title;d.querySelector('p').textContent=text;
   const [no,yes]=d.querySelectorAll('button');
   if(!cancel)no.remove();
   no.onclick=()=>d.close();yes.textContent=label;yes.onclick=()=>d.close('yes');
   d.onclose=()=>{d.remove();resolve(d.returnValue==='yes')};
   document.body.append(d);d.showModal();
  });
 }
 function loading(value){document.documentElement.classList.toggle('uta-loading',value)}
 window.UTA={confirm:promptBox,loading,error:text=>promptBox(text,'Close','Unable to complete',false),
 toast(text){
  document.querySelector('.uta-toast')?.remove();
  const node=document.createElement('div');node.className='uta-toast';node.setAttribute('role','status');
  node.textContent='✓  '+text;document.body.append(node);setTimeout(()=>node.remove(),2900);
 }};
 document.addEventListener('click',e=>{
  const a=e.target.closest('a[href]');
  if(!a||e.defaultPrevented||e.ctrlKey||e.metaKey||e.shiftKey||a.target||a.download||a.origin!==location.origin||a.hash||!a.closest('.sidebar,.header,.mobile-nav'))return;
  loading(true);setTimeout(()=>loading(false),8000);
 });
})();
