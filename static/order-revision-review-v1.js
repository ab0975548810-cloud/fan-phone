/* Immutable revision history and dispatch shared by both admin editing modes. */
(function(){
  'use strict';
  const style=document.createElement('style');style.textContent='.revision-compare{max-width:95vw;max-height:90vh;overflow:auto}.revision-compare button{min-height:44px;margin:4px;font-size:16px;max-width:100%}.revision-pair{display:flex;gap:8px}.revision-pair a{width:50%;min-width:0;text-align:center}.revision-pair img{display:block;width:100%;height:45vh;object-fit:contain;background:repeating-conic-gradient(#ddd 0% 25%,#fff 0% 50%) 0/12px 12px}';document.head.append(style);
  async function api(orderId,path,work){
    let response;
    try{
      response=await fetch('/api/admin/order-design/'+encodeURIComponent(orderId)+'/revision'+path,{
        method:'POST',credentials:'same-origin',cache:'no-store',
        headers:{'Content-Type':'application/json','X-Order-Design':'1'},
        body:JSON.stringify({version:work.version,hash:work.hash})
      });
    }catch(_){throw Error('暫時無法取得回覆，請再按「完成」查詢目前的派送結果');}
    const result=await response.json().catch(()=>null);
    if(!response.ok||result?.status!=='success'){
      throw Error(result?.msg||(response.status===401?'請重新登入後台後再查核':'暫時無法取得回覆，請再按「完成」查詢目前的派送結果'));
    }
    return result;
  }
  function toolbar(content, message){
    const original=document.querySelector('#page-editor > .toolbar');
    const status=document.createElement('div');status.className='order-editor-message';status.innerHTML=message;
    const tools=document.createElement('div');tools.className='order-editor-tools';tools.setAttribute('aria-label','訂單編輯工具');
    tools.innerHTML=content;
    original.before(status,tools);
    style.textContent+='.order-editor-message{background:#fff;padding:2px 10px;font-size:11px;line-height:1.35;max-height:44px;overflow:auto}.order-editor-message:empty{display:none}.order-editor-tools{display:flex;flex:none;overflow:auto;gap:5px;padding:3px 7px;background:#fff;border-top:1px solid var(--line)}.order-editor-tools button{white-space:nowrap;min-height:36px;padding:4px 9px;border:1px solid var(--line);border-radius:10px;background:#fff;color:#73475a;font-size:12px}.order-editor-tools button[aria-pressed=true]{background:#fff0f5;color:#a5365e;border-color:#f38fb1}';
    return tools;
  }
  window.BenfuwanRevisionReview={
    toolbar,
    finish:(orderId,work)=>api(orderId,'/finish',work),
    returnToOrders(orderId,result){
      try{sessionStorage.setItem('bf-revision-sent',JSON.stringify({
        orderId:result.orderId||orderId,version:result.version,task:result.vendorTaskId,remake:!!result.orderId
      }));}catch(_){}
      location.assign('/admin');
    },
    async open({orderId,work,valid,prefix='revision'}){
    if(document.getElementById(prefix+'-compare'))return;
    const reviewed=await api(orderId,'/review',work);
    if(document.getElementById(prefix+'-compare'))return;
    if(!valid())throw Error('設計已變更，請重新保存與比較');
    const dialog=document.createElement('dialog');dialog.id=prefix+'-compare';dialog.className='revision-compare';
    const label=document.createElement('p');label.textContent='V1 原生產圖 ／ V'+work.version+' 修改生產圖（可開原尺寸圖片核對）';dialog.append(label);
    const pair=document.createElement('div');pair.className='revision-pair';dialog.append(pair);const loaded=[];
    for(const key of ['basePath','outputPath']){const a=document.createElement('a');a.href=reviewed.design[key];a.target='_blank';a.rel='noopener';const caption=document.createElement('strong');caption.textContent=key==='basePath'?'V1 原圖':'V'+work.version+' 修改圖';const im=new Image();im.alt=caption.textContent;loaded.push(new Promise((ok,no)=>{im.onload=ok;im.onerror=()=>no(Error('比較圖片載入失敗'));}));im.src=reviewed.design[key==='basePath'?'basePreview':'outputPreview']||a.href;a.append(caption,im);pair.append(a);}
    const warning=document.createElement('p');warning.textContent=!reviewed.design.profile?'缺少可核對的歷史列印定位，此版本禁止送印。':!reviewed.enabled?'修改版送印尚未啟用。':'此版本沿用已核對的歷史列印定位。';dialog.append(warning);
    dialog.addEventListener('close',()=>{
      for(const img of pair.querySelectorAll('img'))img.removeAttribute('src');
      dialog.remove();
    },{once:true});
    const close=document.createElement('button');close.textContent='關閉';close.id=prefix+'-close';close.onclick=()=>dialog.close();
    dialog.append(close);document.body.append(dialog);dialog.showModal();
    try{await Promise.all(loaded);}catch(e){warning.textContent=e.message;}
  }};
})();
