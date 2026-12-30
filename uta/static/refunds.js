(() => {
  const date=document.querySelector('#currentDate');
  if(date)date.textContent=new Date().toLocaleDateString('en-US',{dateStyle:'full'});
  let busy=false;
  async function refresh(url, push=false, message=''){
    const old=document.querySelector('.rf');
    const top=window.scrollY, left=old.querySelector('.scroll')?.scrollLeft||0;
    try{
      const res=await fetch(url,{cache:'no-store'});
      const doc=new DOMParser().parseFromString(await res.text(),'text/html');
      const panel=doc.querySelector('.rf');
      if(!res.ok||!panel){location.assign(res.redirected?res.url:url);return}
      const meta=document.querySelector('meta[name=uta-session]'),next=doc.querySelector('meta[name=uta-session]');
      if(meta.content!==next.content){location.assign(url);return}
      meta.dataset.version=next.dataset.version;
      document.dispatchEvent(new Event('uta:version'));
      if(push&&res.url!==location.href)history.pushState({},'',res.url);
      old.replaceWith(panel);
      bind();
      if(panel.querySelector('.scroll'))panel.querySelector('.scroll').scrollLeft=left;
      window.scrollTo({top,behavior:'instant'});
      if(message)UTA.toast(message);
    }catch(e){location.assign(url)}
  }
  async function run(fn){
    if(busy)return;
    busy=true;
    const box=document.querySelector('.rf');
    box.setAttribute('aria-busy','true');UTA.loading(true);
    try{await fn()}catch(e){UTA.error(e.message)}
    finally{box.removeAttribute('aria-busy');busy=false;UTA.loading(false)}
  }
  window.addEventListener('popstate',()=>busy?location.reload():run(()=>refresh(location.href)));
  function bind(){
  const rf=document.querySelector('.rf');
  rf.addEventListener('click',e=>{
    const a=e.target.closest('a[href]');
    if(!a||e.defaultPrevented||e.ctrlKey||e.metaKey||e.shiftKey||e.altKey||a.target||a.origin!==location.origin||!a.pathname.startsWith('/refunds/')||a.pathname.includes('/document/')||a.classList.contains('excel'))return;
    e.preventDefault();run(()=>refresh(a.href,true));
  });
  const filters=rf.querySelector('form.filters');
  if(filters)filters.onsubmit=e=>{
    e.preventDefault();run(()=>refresh(filters.action+'?'+new URLSearchParams(new FormData(filters)),true));
  };
  rf.querySelectorAll('form[method=post]').forEach(form=>{
    form.onsubmit=async ev=>{
      ev.preventDefault();
      if(busy)return;
      const btn=ev.submitter||ev.detail?.button;
      const question=btn?.dataset.confirm||form.dataset.confirm;
      const purge=form.action.includes('/purge/');
      const restore=form.action.endsWith('/restore');
      if(question&&!await UTA.confirm(question,purge?'Delete permanently':restore?'Restore':'Move to bin',purge?'Delete permanently?':restore?'Restore refund?':'Move to recycle bin?'))return;
      const body=new FormData(form);
      if(btn?.name)body.set(btn.name,btn.value);
      run(async()=>{
        const response=await fetch(btn?.getAttribute('formaction')||form.action,{method:'POST',body});
        const result=await response.json();
        if(!response.ok||!result.success)throw Error(result.message||'Save failed.');
        const stay=purge||form.id==='rowform'||form.closest('#edit');
        await refresh(stay?location.href:result.redirect,!stay,result.message);
      });
    };
  });
  function show(text){const box=rf.querySelector('#rfstatus');box.hidden=false;box.textContent=text}
  const by=id=>document.getElementById(id);
  document.querySelectorAll('[data-open]').forEach(el=>el.onclick=()=>by(el.dataset.open).showModal());
  document.querySelectorAll('.pencil').forEach(btn=>btn.onclick=()=>{
    const f=by('rowform'),path='/refunds/row/'+btn.dataset.id;
    f.action=path+'/edit';
    const remove=by('remove');
    remove.setAttribute('formaction',path+'/delete');
    remove.onclick=()=>f.dispatchEvent(new CustomEvent('submit',{cancelable:true,detail:{button:remove}}));
    for(const key of ['name','passport','slip','remarks'])f.elements.namedItem(key).value=btn.dataset[key];
    f.querySelector('.notice')?.remove();
    by('rowedit').showModal();
  });
  rf.querySelectorAll('.tick').forEach(el=>el.onchange=async()=>{
    const value=el.checked;
    el.checked=!value;
    if(busy)return;
    if(!value&&!await UTA.confirm('Return this claim to Pending?','Return to pending','Change refund status'))return;
    run(async()=>{
      const body=new FormData();
      body.set('claim',el.value);body.set('received',value?'1':'0');
      const res=await fetch('/refunds/mark',{method:'POST',body});
      const data=await res.json();
      if(!res.ok||!data.success)throw Error(data.message||'Could not update.');
      await refresh(location.href,false,data.message);
    });
  });
  document.querySelectorAll('.scan').forEach(button=>button.onclick=async()=>{
    let worker;
    const kind=button.dataset.kind;
    const dest=document.querySelector('#'+kind+' textarea');
    if(dest.value.trim()&&!await UTA.confirm('Replace the unsaved manual rows with OCR suggestions?'))return;
    button.disabled=true;
    try{
      const base=location.origin+'/static/ocr';
      show('Loading the local document reader…');
      worker=await Tesseract.createWorker('eng',1,{workerPath:base+'/worker.min.js',workerBlobURL:false,corePath:base+'/tesseract-core-lstm.wasm.js',langPath:base});
      let pages=1,parts=[];
      for(let page=0;page<pages;page++){
        show('Reading page '+(page+1)+'…');
        const res=await fetch(button.dataset.url+(button.dataset.pdf==='1'?'?page='+page:''));
        if(!res.ok)throw Error('Check the document or split the scan into 20 pages or fewer.');
        pages=Number(res.headers.get('X-Pages')||1);
        parts.push((await worker.recognize(await res.blob())).data.text);
      }
      const res=await fetch('/refunds/parse/'+kind,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({text:parts.join('\n')})});
      const data=await res.json();
      if(!data.rows)throw Error(data.message||'No readable rows. Enter them manually.');
      if(!rf.isConnected)return;
      by('more').showModal();dest.value=data.rows;dest.focus();
      show('Verify these suggestions and remove any already saved rows before saving.');
    }catch(err){UTA.error(err.message||'Read failed. Enter rows manually.')}
    finally{button.disabled=false;if(worker)await worker.terminate()}
  });
  rf.inert=false;
  }
  bind();
})();
