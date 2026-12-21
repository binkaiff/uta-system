// Only offer suggestions. Keep unknown fields empty for manual review.
function parseOCRText(text) {
    const lines = text.replace(/[|]/g, ' ').split(/\r?\n/).map(s => s.trim().replace(/\s+/g,' ')).filter(Boolean);
    const data = {};
    const labels = {
        date: 'date', time:'time', transaction_id:'(?:transaction|txn|tran) *(?:id|number|no)',
        location:'location',account_number:'(?:account|a/c|acc) *(?:number|no|#)',
        account_name:'(?:account|a/c|acc) *name',nic_number:'nic(?: *number| *no)?',
        contact_number:'(?:contact|phone|tel|mobile)(?: *number| *no)?',
        reference_number:'(?:reference|ref)(?: *number| *no)?',
        cheque_no:'(?:cheque|check|chq) *(?:number|no|#)',bank:'bank(?: name)?',
        branch:'branch(?: name)?',amount:'(?:grand |net |deposit |total )?(?:total|amount)'
    };
    const label = new RegExp('(?:^|\\s)('+Object.values(labels).join('|')+')(?=\\s|[.:#=-]|$)\\.?\\s*[:#=-]?\\s*','gi');
    const fields = Object.entries(labels).map(([key,re])=>[key,new RegExp('^'+re+'$','i')]);
    function money(token){
        const s=token.replace(/^(?:LKR|Rs\.?|Rs\.? *\/|රු)\s*/i,'').replace(/\/-$/,'').trim();
        return /^(?:\d{1,12}|\d{1,3}(?:,\d{3}){1,3})(?:\.\d{1,2})?$/.test(s) ? s.replace(/,/g,'') : '';
    }
    const totals = [];
    for (const [i,line] of lines.entries()){
        const next=lines[i+1]||'';
        if (/^(?:cheque|chq|check) *(?:no|number).*bank.*branch.*amount/i.test(line)){
            const row=next.match(/^(\d[\d-]*)\s+(\S+)\s+(.+?)\s+(?:LKR |Rs\.? )?([\d,.]+)$/i);
            if(row && money(row[4])) Object.assign(data,{cheque_no:row[1],bank:row[2],branch:row[3],amount:money(row[4])});
            continue;
        }
        const total=line.match(/^(?:[^\w]*)(grand total|net total|total(?: (?:deposit(?:ed)?|cheque))?(?: amount)?|deposit amount|amount deposited|amount(?: paid)?|net amount)\b[\s.:=-]*(.*)$/i);
        if(total){
            const value=money(total[2]||next);
            if(value) totals.push([/^amount$/i.test(total[1])?1:/^grand/i.test(total[1])?3:2,value]);
        }
        const matches=Array.from(line.matchAll(label));
        matches.forEach((m,n)=>{
            const key=fields.find(([,re])=>re.test(m[1]))?.[0];
            if(!key||key==='amount'||data[key])return;
            const val=line.slice(m.index+m[0].length,matches[n+1]?.index).trim() ||
               (matches.length===1 && !next.match(label) ? next : '');
            if(val && (!/(number|_id|_no)$/.test(key)||/\d/.test(val)))data[key]=val;
        });
    }
    if(totals.length){
        const rank=Math.max(...totals.map(t=>t[0]));
        const options=new Set(totals.filter(t=>t[0]===rank).map(t=>t[1]));
        data.amount=options.size===1?[...options][0]:'';
    }
    const date=(data.date||text).match(/\b(\d{4}|\d{1,2})[./-](\d{1,2})[./-](\d{4}|\d{1,2})\b/);
    data.date='';
    const pad=n=>String(n).padStart(2,'0');
    if(date){
        const [y,m,d]=(date[1].length===4?date.slice(1):date.slice(1).reverse()).map(Number);
        const iso=(y<100?2000+y:y)+'-'+pad(m)+'-'+pad(d);
        const dt=new Date(iso+'T00:00:00Z');
        if(!isNaN(dt)&&dt.toISOString().startsWith(iso))data.date=iso;
    }
    const time=(data.time||text).match(/\b(\d{1,2}):([0-5]\d)(?::[0-5]\d)?\s*(AM|PM)?\b/i);
    data.time='';
    if(time){
        let h=Number(time[1]);
        if(time[3])h=h>=1&&h<=12?h%12+(/^p/i.test(time[3])?12:0):24;
        if(h<24)data.time=pad(h)+':'+time[2];
    }
    return data;
}

async function prepareSlip(file){
    let img;
    try{
        img=await createImageBitmap(file);
        const scale=Math.min(2,1800/img.width,2800/img.height);
        const canvas=document.createElement('canvas');
        canvas.width=Math.round(img.width*scale);
        canvas.height=Math.round(img.height*scale);
        const ctx=canvas.getContext('2d');
        ctx.fillStyle='white';
        ctx.fillRect(0,0,canvas.width,canvas.height);
        ctx.filter='grayscale(100%) contrast(135%)';
        ctx.drawImage(img,0,0,canvas.width,canvas.height);
        return canvas;
    }catch{return file;}
    finally{img?.close();}
}
