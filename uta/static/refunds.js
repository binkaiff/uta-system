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
        const response=await fetch(form.action,{method:'POST',body});
        const result=await response.json();
        if(!response.ok||!result.success)throw Error(result.message||'Save failed.');
        sessionStorage.setItem('refund-message',result.message);
        location.assign(result.redirect);
      }catch(err){show(err.message,form);delete form.dataset.busy;if(btn)btn.disabled=false}
    });
  });
  const alloc=document.querySelector('#allocate');
  if(alloc)alloc.oninput=()=>{
    const total=Array.from(alloc.querySelectorAll('input:checked')).reduce((s,i)=>s+Number(i.dataset.cents),0);
    const amount=k=>Math.round(Number(alloc.elements[k].value)*100);
    const fmt=c=>(c/100).toLocaleString('en-US',{minimumFractionDigits:2});
    const net=total-amount('stamp')-amount('deductions');
    document.querySelector('#balance').textContent='Gross LKR '+fmt(total)+' · Net LKR '+fmt(net)+' · Difference LKR '+fmt(net-amount('amount'));
  };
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
      dest.value=data.rows;dest.focus();
      show('Verify these suggestions and remove any already saved rows before saving.');
    }catch(err){show(err.message||'Read failed. Enter rows manually.')}
    finally{button.disabled=false;if(worker)await worker.terminate()}
  });
})();
