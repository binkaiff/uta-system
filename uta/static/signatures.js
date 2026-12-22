const signing = (() => {
  const dialog = document.querySelector('#signPanel');
  const trigger = document.querySelector('#chooseSign');
  const status = document.querySelector('#signStatus');
  const url = '/api/candidate/signatures';
  let selection = {signatureSlot:null, signatureVersion:null};
  function load(data = {}) {
    selection = {signatureSlot:data.signatureSlot || null, signatureVersion:data.signatureVersion || null};
    trigger.textContent = selection.signatureSlot ? 'Signature ' + selection.signatureSlot + ' ✓' : 'Add Signature';
    document.querySelector('#clearSign').textContent = selection.signatureSlot ? 'Remove Signature' : 'No signature';
  }
  function apply(data) {
    load(data);
    dialog.close();
    if (document.querySelector('#invoiceNote')) previewInvoice();
    else updateSalaryPreview();
  }
  async function refresh(input) {
    const controls = dialog.querySelectorAll('[data-slot],input');
    controls.forEach(el => el.disabled=true);
    status.textContent = input ? 'Uploading…' : 'Loading…';
    try {
      const opts = {};
      if (input) {
        const body = new FormData();
        body.set('slot', input.dataset.upload);
        body.set('file',input.files[0]);
        Object.assign(opts,{method:'POST',body});
      }
      const res = await fetch(url,opts);
      const result = await res.json();
      if (!res.ok) throw new Error(result.message);
      result.slots.forEach((version,index) => {
        const n = index+1;
        const button=dialog.querySelector('[data-slot="'+n+'"]');
        const img=button.querySelector('img');
        button.disabled=!version;
        img.hidden=!version;
        if(version) img.src=url+'/'+n+'?v='+version;
        button.querySelector('span').textContent='Signature '+n+(version?'':' · Empty');
        button.onclick=()=>apply({signatureSlot:n, signatureVersion:version});
      });
      status.textContent=input?'Uploaded. Select a signature to apply it.':'';
    } catch(err) { status.textContent=err.message || 'Could not load signatures.'; }
    finally {
      if(input) input.value='';
      dialog.querySelectorAll('input').forEach(el => el.disabled=false);
    }
  }
  trigger.onclick=()=>{dialog.showModal();refresh()};
  dialog.querySelector('#clearSign').onclick=()=>apply({});
  dialog.querySelectorAll('input').forEach(input=>input.onchange=()=>{if(input.files.length)refresh(input)});
  return {load, data:()=>selection};
})();
