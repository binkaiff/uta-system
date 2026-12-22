// One renderer for the on-screen proof and the physical-size PDF.
let proofTimer, proofURL, proofRun=0;
function drawProof(kind,data,print=false){
 const el=document.getElementById(kind==='invoice'?'a4Content':'salarySlip');
 const notify=kind==='invoice'?showInvoiceToast:showSalaryToast;
 if(print && ![...document.querySelectorAll('input[type=number]')].every(x=>x.reportValidity()))return;
 const popup=print?window.open('','_blank'):null;
 if(print&&!popup)return notify('Allow popups to print the PDF.','error');
 if(popup)popup.document.body.textContent='Preparing PDF…';
 const request=async run=>{
   try{
    const res=await fetch('/api/candidate/document/'+kind+'?format='+(print?'pdf':'png'),{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(data)});
    if(!res.ok)throw new Error((await res.json()).message||'Check the document fields.');
    const blob=await res.blob();
    if(print){
      const link=URL.createObjectURL(blob);
      popup.location.replace(link);
      setTimeout(()=>URL.revokeObjectURL(link),180000);
    }else if(run===proofRun){
      if(proofURL)URL.revokeObjectURL(proofURL);
      const img=new Image();img.src=proofURL=URL.createObjectURL(blob);img.alt='Print preview';
      img.style.cssText='display:block;width:100%;height:auto';el.replaceChildren(img);
      const copy=new Image();copy.id='printCopy';copy.src=proofURL;copy.alt='';
      document.body.append(copy);
    }
   }catch(e){
    if(print){popup.close();notify(e.message,'error')}
    else if(run===proofRun)el.textContent=e.message;
   }
 };
 if(print)return request();
 document.getElementById('printCopy')?.remove();
 const run=++proofRun;
 clearTimeout(proofTimer);
 proofTimer=setTimeout(()=>request(run),320);
}
