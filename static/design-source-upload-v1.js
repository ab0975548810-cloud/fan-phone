/* Images stay in local cart/draft; only verified receipts enter create_order JSON. */
(function(){
  'use strict';
  const MAX_FILE=24*1024*1024,MAX_TOTAL=70*1024*1024,MAX_PIXELS=64000000;
  const PNG_PREFIX='data:image/png;base64,';
  let session;
  function ensureSession(){
    if(!session)session=fetch('/api/checkout-preparation',{credentials:'same-origin',cache:'no-store'})
      .then(response=>{if(!response.ok)throw Error('無法準備原始素材，請稍後再試');})
      .catch(error=>{session=null;throw error;});
    return session;
  }
  async function prepare(design){
    const result=structuredClone(design),checkout=crypto.randomUUID().replaceAll('-','');
    result.sourceCheckout=checkout;
    const sources=new Map();let total=0,pixels=0;
    function visit(items){for(const item of items){
      if(item.type==='image'){
        if(!item.src?.startsWith(PNG_PREFIX))throw Error('原始素材缺失，請重新加入購物車');
        const intrinsic=item.sourceSize||item,encoded=item.src.slice(PNG_PREFIX.length);
        if(encoded.length>Math.ceil(MAX_FILE/3)*4)throw Error('單張原始素材上限為 24MB');
        if(!sources.has(encoded)){
          total+=Math.floor(encoded.length*3/4)-(encoded.endsWith('==')?2:encoded.endsWith('=')?1:0);
          pixels+=intrinsic.width*intrinsic.height;
          if(total>MAX_TOTAL||pixels>MAX_PIXELS)throw Error('原始素材總容量或總像素過大，請減少圖片');
          sources.set(encoded,[]);
        }
        sources.get(encoded).push(item);
      }
      if(item.objects)visit(item.objects);
      if(item.clipPath)visit([item.clipPath]);
    }}
    visit(result.objects);visit(result.sourceAssets||[]);
    if(!sources.size)return result;
    await ensureSession();
    const iterator=sources.entries();
    let failed;
    async function worker(){
      for(const [encoded,items] of iterator){
        if(failed)return;
        try{
          const decoded=atob(encoded),bytes=new Uint8Array(decoded.length);
          for(let i=0;i<decoded.length;i++)bytes[i]=decoded.charCodeAt(i);
          if(!bytes.length||bytes.length>MAX_FILE)throw Error('單張原始素材上限為 24MB');
          const hash=Array.from(new Uint8Array(await crypto.subtle.digest('SHA-256',bytes)),v=>v.toString(16).padStart(2,'0')).join('');
          const form=new FormData();form.append('checkout',checkout);form.append('file',new Blob([bytes],{type:'image/png'}),'source.png');
          const response=await fetch('/api/design-sources',{method:'POST',body:form,credentials:'same-origin',cache:'no-store'}),data=await response.json();
          if(!response.ok||data.status!=='success')throw Error(data.msg||'原始素材上傳失敗');
          for(const item of items){
            item.sourceRef=data.sourceRef;
            const intrinsic=item.sourceSize||item;
            if(data.sha256!==hash||data.width!==intrinsic.width||data.height!==intrinsic.height)throw Error('原始素材驗證不一致');
            item.sourceSha256=hash;delete item.src;delete item.publicSrc;
          }
        }catch(error){failed=error;}
      }
    }
    await Promise.all([worker(),worker()]);
    if(failed){await release(result);throw failed;}
    return result;
  }
  async function release(design){const objects=[];const scan=items=>{for(const o of items||[]){if(o.sourceRef)objects.push({sourceRef:o.sourceRef});scan(o.objects);if(o.clipPath)scan([o.clipPath]);}};scan(design.objects);scan(design.sourceAssets);if(!objects.length)return;try{await fetch('/api/design-sources/release',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({render_contract_version:design.render_contract_version,sourceCheckout:design.sourceCheckout,objects}),credentials:'same-origin'});}catch(_){} }
  window.BenfuwanDesignSources={prepare,release};
})();
