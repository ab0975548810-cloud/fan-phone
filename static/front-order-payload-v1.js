/* 本福丸前台訂單：送單前移除 design_json 內重複的 data/blob 圖片資料，保留生產 PNG 與設計結構。 */
(function(){
  'use strict';
  if(window.__bfFrontOrderPayloadV1)return;window.__bfFrontOrderPayloadV1=true;

  const LIMIT=1500000;
  const embedded=v=>typeof v==='string'&&(/^(?:data:|blob:)/i.test(v));
  const safeUrl=v=>typeof v==='string'&&v&&!embedded(v)?v:'';

  function cloneCompact(value){
    if(value==null||typeof value==='number'||typeof value==='boolean')return value;
    if(typeof value==='string')return embedded(value)?'':value;
    if(Array.isArray(value))return value.map(cloneCompact);
    if(typeof value!=='object')return null;
    const out={};
    for(const [key,val] of Object.entries(value)){
      if(typeof val==='string'&&embedded(val)){
        if(key==='src'){
          const publicSrc=safeUrl(value.publicSrc);
          if(publicSrc)out.src=publicSrc;
        }
        continue;
      }
      out[key]=cloneCompact(val);
    }
    return out;
  }

  function manifestObject(o){
    if(!o||typeof o!=='object')return null;
    const keys=[
      'type','role','left','top','width','height','scaleX','scaleY','angle','flipX','flipY','opacity','visible',
      'text','fontFamily','fontSize','fontWeight','fontStyle','fill','stroke','strokeWidth','textAlign','charSpacing','lineHeight',
      'slotId','materialType','originalName','aiBackgroundRemoved','aiHeadCutout','aiHeadMode','aiOutlineStrength','aiOutlineColor',
      'editableStickerId','editableStickerInstanceId','assetId','minFontSize','requestedFontSize','originX','originY'
    ];
    const out={};
    for(const key of keys){
      const val=o[key];
      if(val==null||typeof val==='function')continue;
      if(typeof val==='string'&&embedded(val))continue;
      if(['string','number','boolean'].includes(typeof val))out[key]=val;
    }
    const src=safeUrl(o.publicSrc)||safeUrl(o.src);
    if(src)out.src=src;
    if(o.textArea)out.textArea=cloneCompact(o.textArea);
    if(o.clipPath)out.clipPath=cloneCompact(o.clipPath);
    return out;
  }

  function compactDesign(design){
    if(design==null)return null;
    if(typeof design!=='object')return null;
    // This contract is already deduplicated into one original image per object.
    // A text/source manifest must never be silently stripped or truncated.
    if(design.render_contract_version==='editable-text-v1'){
      if(designBytes(design)>1500000)throw new Error('設計結構過大，請減少物件');
      const check=o=>{if(o.type==='image'&&(!o.sourceRef||o.src))throw Error('原始素材必須先上傳');(o.objects||[]).forEach(check);if(o.clipPath)check(o.clipPath);};(design.objects||[]).forEach(check);
      return structuredClone(design);
    }
    let compact=cloneCompact(design);
    if(compact&&typeof compact==='object')compact.__benfuwanCompactVersion=1;
    try{
      if(JSON.stringify(compact).length<=LIMIT)return compact;
    }catch(e){}

    const objects=Array.isArray(design.objects)?design.objects.map(manifestObject).filter(Boolean):[];
    compact={
      __benfuwanCompactVersion:1,
      manifestOnly:true,
      objectCount:objects.length,
      background:typeof design.background==='string'&&!embedded(design.background)?design.background:null,
      objects
    };
    try{
      if(JSON.stringify(compact).length<=LIMIT)return compact;
    }catch(e){}
    return {__benfuwanCompactVersion:1,manifestOnly:true,truncated:true,objectCount:objects.length};
  }

  function designBytes(design){
    try{return new TextEncoder().encode(JSON.stringify(design??null)).length}catch(e){return 0}
  }

  async function compactCartBeforeSubmit(){
    let item=null;
    try{
      if(typeof cartItem!=='undefined'&&cartItem)item=cartItem;
      if(!item&&typeof idbGet==='function')item=await idbGet('cart');
      if(!item)return;
      const before=designBytes(item.designJson);
      if(item.designJson?.render_contract_version==='editable-text-v1'){
        item.designJson=await BenfuwanDesignSources.prepare(item.designJson);
        if(designBytes(item.designJson)+(item.printBase64?.length||0)+(item.mockupBase64?.length||0)+65536>36*1024*1024)throw new Error('生產圖與預覽總容量過大，請減少圖片；原圖不會被壓縮');
      }
      item.designJson=compactDesign(item.designJson);
      const after=designBytes(item.designJson);
      if(typeof cartItem!=='undefined')cartItem=item;
      if(typeof idbSet==='function'&&item.designJson?.render_contract_version!=='editable-text-v1')await idbSet('cart',item);
      console.info('[ORDER] compact design payload',before,'->',after,'bytes');
    }catch(e){
      if(item?.designJson?.render_contract_version==='editable-text-v1')throw e;
      console.warn('[ORDER] design compaction fallback',e);
      try{
        if(item){item.designJson=null;if(typeof cartItem!=='undefined')cartItem=item}
      }catch(_){}
    }
  }

  const baseSubmit=window.submitOrder;
  const prepared=new WeakMap(), drafts=new Map(), CACHE_KEY='checkout-preparation';
  const revisionKey=item=>item.draftKey&&item.draftRevision?JSON.stringify([item.draftKey,item.draftRevision]):null;
  const fresh=stage=>stage?.expiresAt*1000>Date.now()+15000;
  function isLegacy(item){return Boolean(item?.orderKey&&!item.checkoutMode);}
  // Match the multipart endpoint. Reserve space for boundaries and headers.
  const checkoutBudget=36*1024*1024-65536;
  function pngSize(value){
    const prefix='data:image/png;base64,';
    if(typeof value!=='string'||!value.startsWith(prefix))throw Error('圖片資料格式錯誤');
    const length=value.length-prefix.length;
    if(!length||length%4)throw Error('圖片資料格式錯誤');
    return length/4*3-(value.endsWith('==')?2:value.endsWith('=')?1:0);
  }
  function pngBlob(value){
    const prefix='data:image/png;base64,';
    const encoded=value.slice(prefix.length), parts=[];
    for(let i=0;i<encoded.length;i+=65536){
      const bytes=atob(encoded.slice(i,i+65536)), part=new Uint8Array(bytes.length);
      for(let j=0;j<bytes.length;j++)part[j]=bytes.charCodeAt(j);
      parts.push(part);
    }
    return new Blob(parts,{type:'image/png'});
  }
  function prepareCheckout(item){
    if(fresh(item.checkoutStage))return Promise.resolve(item.checkoutStage);
    const revision=revisionKey(item), cache=revision?drafts:prepared, id=revision||item;
    const previous=cache.get(id);
    if(previous&&(!item.orderKey||item.orderKey===previous.key)&&(!previous.expiresAt||fresh(previous)))return previous.promise;
    const entry={key:item.orderKey||crypto.randomUUID()};
    entry.promise=(async()=>{
      if(revision){
        const saved=await idbGet(CACHE_KEY);
        if(saved?.revision===revision&&fresh(saved.stage)&&(!item.orderKey||item.orderKey===saved.stage.key)){
          entry.key=saved.stage.key;entry.expiresAt=saved.stage.expiresAt;
          return saved.stage;
        }
      }
      let design=item.designJson;
      if(design?.render_contract_version==='editable-text-v1')design=await BenfuwanDesignSources.prepare(design);
      try{
        const preview=item.mockupBase64||item.printBase64;
        const samePreview=preview===item.printBase64;
        const order={idempotency_key:entry.key,model_id:item.modelId,style_id:item.styleId,
          design_json:compactDesign(design)};
        const metadata=new Blob([JSON.stringify({...order,reuse_print_as_preview:samePreview})],{type:'application/json'});
        // Check decoded sizes before allocating either image on mobile.
        if(metadata.size+pngSize(item.printBase64)+(samePreview?0:pngSize(preview))>checkoutBudget)
          throw Error('生產圖、預覽圖與設計資料合計超過 36 MB，請減少圖片後再試。原圖未壓縮');
        const print=pngBlob(item.printBase64), mockup=samePreview?null:pngBlob(preview);
        const body=new FormData();
        body.append('metadata',metadata,'metadata.json');
        body.append('print_file',print,'print.png');
        if(mockup)body.append('mockup_file',mockup,'preview.png');
        let response=await fetch('/api/checkout-preparation',{method:'POST',cache:'no-store',body});
        let result=await response.json();
        // A browser that already loaded this script can outlive a server rollback.
        // Only retry when the older endpoint rejected the format before any writes.
        if(response.status===400&&!result.code&&result.msg==='購物車資料格式無效'){
          const legacy=JSON.stringify({...order,print_file:item.printBase64,mockup_file:preview});
          if(legacy.length>36*1024*1024)throw Error('生產圖與預覽總容量過大，請減少圖片；原圖不會被壓縮');
          response=await fetch('/api/checkout-preparation',{method:'POST',cache:'no-store',
            headers:{'Content-Type':'application/json'},body:legacy});
          result=await response.json();
        }
        if(!response.ok||result.status!=='success')throw Error(result.msg||'購物車檔案無法準備，請重試');
        entry.expiresAt=result.expiresAt;
        const stage={key:entry.key,ticket:result.ticket,expiresAt:result.expiresAt};
        if(revision)void idbSet(CACHE_KEY,{revision,stage});
        return stage;
      }catch(error){
        if(design?.sourceCheckout)await BenfuwanDesignSources.release(design);
        throw error;
      }
    })().catch(error=>{if(cache.get(id)===entry)cache.delete(id);throw error;});
    cache.set(id,entry);
    if(drafts.size>4)drafts.delete(drafts.keys().next().value);
    return entry.promise;
  }
  function warmCheckout(item){
    if(window.BenfuwanProductionHQ.isReadyCart(item)&&!isLegacy(item))void prepareCheckout(item).catch(()=>{});
  }
  async function invalidateCheckout(item){
    delete item.checkoutStage;
    prepared.delete(item);drafts.delete(revisionKey(item));
    await Promise.all([idbDel(CACHE_KEY),idbSet('cart',item)]);
  }
  let preparing=false;
  if(typeof baseSubmit==='function'&&!baseSubmit.__bfPayloadWrapped){
    const wrapped=async function(){
      if(preparing)return;
      if(!document.getElementById('form-surname')?.value.trim())return baseSubmit.apply(this,arguments);
      preparing=true;let original=null,submitted=null,item=null;
      try{
        item=cartItem||await idbGet('cart');original=item?.designJson;
        if(item)cartItem=item;
        if(!window.BenfuwanProductionHQ.isReadyCart(item))return await baseSubmit.apply(this,arguments);
        if(!isLegacy(item)){
          const stage=await prepareCheckout(item);
          if(cartItem!==item||(item.orderKey&&item.orderKey!==stage.key))throw Error('購物車已變更，請重新確認');
          item.checkoutStage=stage;item.checkoutMode='prepared';item.orderKey=stage.key;
          await idbSet('cart',item);
          return await baseSubmit.apply(this,arguments);
        }
        if(original?.render_contract_version==='editable-text-v1'&&!item.orderKey){item.orderKey=crypto.randomUUID();await idbSet('cart',item);}
        await compactCartBeforeSubmit();submitted=item?.designJson;
        return await baseSubmit.apply(this,arguments);
      }catch(error){if(typeof toast==='function')toast(error.message||'設計資料無法保存');}
      finally{
        submitted=submitted||item?.designJson;
        if(submitted?.sourceCheckout)await BenfuwanDesignSources.release(submitted);
        preparing=false;
        if(item&&cartItem===item&&original?.render_contract_version==='editable-text-v1')item.designJson=original;
      }
    };
    wrapped.__bfPayloadWrapped=true;
    window.submitOrder=wrapped;
  }

  window.BenfuwanOrderPayload={version:'1.0-compact-design',compactDesign,designBytes,warmCheckout,invalidateCheckout};
  console.info('[ORDER] compact design payload enabled');
})();
