(() => {
  const date=document.querySelector('#currentDate');
  if(date)date.textContent=new Date().toLocaleDateString('en-US',{dateStyle:'full'});
  const banner=document.querySelector('#rfstatus');
  function show(message,form){
    let target=banner;
    if(form?.closest('dialog')){
      target=form.querySelector('.notice')||document.createElement('div');
      target.className='notice';form.prepend(target);
    }
    target.textContent=message;
    target.hidden=false;
    target.scrollIntoView({block:'nearest'});
  }
  const msg=sessionStorage.getItem('refund-message');
  if(msg){show(msg);sessionStorage.removeItem('refund-message')}
  document.querySelectorAll('.rf form[method=post]').forEach(form=>{
    form.addEventListener('submit',async ev=>{
      ev.preventDefault();
      if(form.dataset.busy)return;
      const btn=ev.submitter;
      const question=btn?.dataset.confirm||form.dataset.confirm;
      if(question&&!confirm(question))return;
      const body=new FormData(form);
      if(btn?.name)body.set(btn.name,btn.value);
      form.dataset.busy='1';
      if(btn)btn.disabled=true;
      try{
        const response=await fetch(btn?.getAttribute("formaction")||form.action,{method:'POST',body});
        const result=await response.json();
        if(!response.ok||!result.success)throw Error(result.message||'Save failed.');
        sessionStorage.setItem('refund-message',result.message);
        if(form.id==="rowform"||form.id==="editfile")location.reload();else location.assign(result.redirect);
      }catch(err){show(err.message,form);delete form.dataset.busy;if(btn)btn.disabled=false}
    });
  });
  const by=id=>document.getElementById(id);
  document.querySelectorAll('[data-open]').forEach(el=>el.onclick=()=>by(el.dataset.open).showModal());
  document.querySelectorAll('.pencil').forEach(btn=>btn.onclick=()=>{
    const f=by('rowform'),path='/refunds/row/'+btn.dataset.id;
    f.action=path+'/edit';
    by('remove').setAttribute('formaction',path+'/delete');
    for(const key of ['name','passport','slip','remarks'])f.elements.namedItem(key).value=btn.dataset[key];
    f.querySelector('.notice')?.remove();
    by('rowedit').showModal();
  });
  const picks=[...document.querySelectorAll('.pick')];
  const chosen=()=>picks.filter(el=>el.checked);
  const bulk=by('bulk'),all=by('all');
  function update(){
    const n=chosen().length;
    all.indeterminate=n>0&&n<picks.length;
    all.checked=n>0&&n===picks.length;
    all.disabled=!picks.length;
    bulk.disabled=!n;
    bulk.textContent=n?'Mark received ('+n+')':'Mark received';
  }
  let saving=false;
  async function mark(inputs,value,rollback){
    if(saving){rollback();return}
    saving=true;
    const data=new FormData();
    inputs.forEach(el=>data.append('claim',el.value));
    data.set('received',value?'1':'0');
    try{
      const res=await fetch('/refunds/mark',{method:'POST',body:data});
      const json=await res.json();
      if(!res.ok||!json.success)throw Error(json.message||'Could not update.');
      location.reload();
    }catch(e){saving=false;rollback();show(e.message)}
  }
  if(bulk){
    update();
    picks.forEach(el=>el.onchange=update);
    all.onchange=()=>{picks.forEach(el=>el.checked=all.checked);update()};
    bulk.onclick=()=>{
      if(confirm('Mark '+chosen().length+' selected claims as received?'))mark(chosen(),true,()=>{});
    };
    document.querySelectorAll('.tick').forEach(el=>el.onchange=()=>{
      const undo=()=>el.checked=!el.checked;
      if(!el.checked&&!confirm('Return this claim to Pending?'))return undo();
      mark([el],el.checked,undo);
    });
  }
  document.querySelectorAll('.scan').forEach(button=>button.onclick=async()=>{
    let worker;
    const kind=button.dataset.kind;
    const dest=document.querySelector('#'+kind+' textarea');
    if(dest.value.trim()&&!confirm('Replace the unsaved manual rows with OCR suggestions?'))return;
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
      by('more').showModal();dest.value=data.rows;dest.focus();
      show('Verify these suggestions and remove any already saved rows before saving.');
    }catch(err){show(err.message||'Read failed. Enter rows manually.')}
    finally{button.disabled=false;if(worker)await worker.terminate()}
  });
  document.querySelector(".rf").inert=false;
})();
