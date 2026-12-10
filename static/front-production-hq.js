/* 本福丸：送單前完成固定 720 DPI 生產圖；禁止低解析預覽圖進入購物車。 */
(function(){
  'use strict';
  if(window.__benfuwanProductionHQInstalled)return;
  window.__benfuwanProductionHQInstalled=true;
  const oldOpen=window.openPreview;
  const oldConfirm=window.confirmDesignToCart;
  const oldSubmit=window.submitOrder;
  const PPM=28.3464567; // 720 DPI / 25.4
  const MAX_PIXELS=18000000;
  let previewRun=null;

  function pixelsForMm(mm){return Math.round(Number(mm)*PPM)}

  function pngDensity(dataUrl){
    const binary=atob(dataUrl.split(',')[1]);
    const input=Uint8Array.from(binary,c=>c.charCodeAt(0));
    const chunk=new Uint8Array(21),v=new DataView(chunk.buffer);v.setUint32(0,9);chunk.set([112,72,89,115],4);v.setUint32(8,Math.round(PPM*1000));v.setUint32(12,Math.round(PPM*1000));chunk[16]=1;
    let crc=0xffffffff;for(const byte of chunk.subarray(4,17)){crc^=byte;for(let bit=0;bit<8;bit++)crc=(crc>>>1)^((crc&1)?0xedb88320:0)}v.setUint32(17,(crc^0xffffffff)>>>0);
    const parts=[input.subarray(0,33),chunk],src=new DataView(input.buffer);for(let p=33;p<input.length;){const end=p+src.getUint32(p)+12;if(!(input[p+4]===112&&input[p+5]===72&&input[p+6]===89&&input[p+7]===115))parts.push(input.subarray(p,end));p=end}
    const out=new Uint8Array(parts.reduce((s,a)=>s+a.length,0));let off=0;for(const a of parts){out.set(a,off);off+=a.length}const ss=[];for(let p=0;p<out.length;p+=32768)ss.push(String.fromCharCode(...out.subarray(p,p+32768)));return 'data:image/png;base64,'+btoa(ss.join(''));
  }

  function createGate(){
    let active=null;
    function begin(context,work){
      const record={context,status:'pending',promise:null,error:null};
      record.promise=Promise.resolve().then(work).then(value=>{record.status='ready';return value},error=>{record.status='failed';record.error=error;throw error});
      active=record;
      return record.promise;
    }
    function wait(context){
      if(!active||active.context!==context)return Promise.reject(new Error('請重新按「完成」產生高清生產圖。'));
      return active.promise;
    }
    function state(){return active?{context:active.context,status:active.status,error:active.error}:null}
    return {begin,wait,state};
  }

  const gate=createGate();

  // Store the specimen preview in calibrated mode. Legacy film thumbnails
  // still come from the original print-derived preview.
  function showFilmProductionPreview(output,context,width,height,physical=false){
    const profile=window.BenfuwanModelProfile;
    const model=typeof shopData==='undefined'?null:(shopData.models||[])
      .find(item=>String(item.id)===String(context.modelId));
    if(!profile?.isFilm(model))return;
    const scale=Math.min(1,1200/Math.max(width,height));
    const thumb=document.createElement('canvas');
    thumb.width=Math.max(1,Math.round(width*scale));
    thumb.height=Math.max(1,Math.round(height*scale));
    try{
      const g=thumb.getContext('2d');
      if(!g)throw new Error('生產圖預覽無法建立，請重新按「完成」。');
      g.imageSmoothingEnabled=true;
      g.imageSmoothingQuality='high';
      g.drawImage(output,0,0,width,height,0,0,thumb.width,thumb.height);
      const preview=thumb.toDataURL('image/png');
      context.mockupBase64=preview;
      const image=document.getElementById('preview-image');
      if(image)image.src=preview;
      const checker=document.querySelector('.design-checker');
      if(checker)checker.style.aspectRatio=width+' / '+height;
      const info=document.querySelector('.preview-info p');
      if(info)info.textContent=physical
        ?'這是依實物外形顯示的底膜預覽。生產檔另外保留印刷出血。'
        :'此預覽直接來自將送往銳印的 720 DPI 生產圖。鏡頭孔透明處不印刷；請核對圖案與孔位，若與編輯畫面不同請返回調整。';
    }finally{
      thumb.width=thumb.height=1;
    }
  }

  async function rebuildHQ(target,context){
    const maskApi=window.BenfuwanPrintMask;
    if(!maskApi)throw new Error('高清生產圖元件尚未載入，請重新整理後再試。');
    const frame=context.filmFrame;
    const registered=maskApi.usesRegisteredFilm(frame);
    const border=frame?2*frame.bleed:0;
    const width=pixelsForMm(context.printW+border),height=pixelsForMm(context.printH+border);
    if(!(width>0&&height>0)||width*height>MAX_PIXELS)throw new Error('手機殼生產尺寸設定有誤，請聯絡店家。');
    const maskUrl=context.printLineUrl||'';
    if(!maskUrl)throw new Error('這個型號尚未設定可印範圍，請聯絡店家。');
    const state=await maskApi.ensureClip(target,registered?context.maskUrl:maskUrl,true,frame);
    const physicalMask=registered?await maskApi.loadImage(maskUrl,'打印線圖無法載入'):null;
    if(canvas!==target||ctx!==context||context.printLineUrl!==maskUrl)throw new Error('型號或設計已切換，請重新按「完成」。');
    await new Promise(resolve=>requestAnimationFrame(resolve));
    const output=registered?maskApi.renderPhysicalFilm(target,physicalMask,width,height,frame)
      :frame?maskApi.renderEdgeBleed(target,state.mask,width,height,frame)
      :maskApi.renderPrint(target,state.mask,width,height);
    let data;
    try{
      data=pngDensity(output.toDataURL('image/png'));
      if(canvas!==target||ctx!==context||context.printLineUrl!==maskUrl)throw new Error('型號或設計已切換，請重新按「完成」。');
      if(registered){
        const previewWidth=pixelsForMm(context.printW),previewHeight=pixelsForMm(context.printH);
        const preview=maskApi.renderPhysicalFilm(target,state.image,previewWidth,previewHeight,frame,true);
        try{showFilmProductionPreview(preview,context,previewWidth,previewHeight,true);}
        finally{preview.width=preview.height=1;}
      }else if(frame){
        const previewWidth=pixelsForMm(context.printW),previewHeight=pixelsForMm(context.printH);
        const preview=maskApi.renderPrint(target,state.mask,previewWidth,previewHeight);
        try{showFilmProductionPreview(preview,context,previewWidth,previewHeight,true);}
        finally{preview.width=preview.height=1;}
      }else showFilmProductionPreview(output,context,width,height);
    }finally{
      output.width=output.height=1;
    }
    context.printBase64=data;
    context.productionMeta={ppm:PPM,dpi:720,width,height,...(frame?{filmFrame:frame}:{maskBounds:{...state.mask.bounds}})};
    if(registered){
      const overlay=document.getElementById('preview-phone-mask');
      if(overlay)overlay.style.display='none';
      document.getElementById('preview-title').textContent=[context.modelName,context.styleName].filter(Boolean).join('・');
      navigate('page-preview');
    }
    console.info('[PRINT] 720 DPI production PNG ready',width,height,frame||state.mask.bounds);
    return context.productionMeta;
  }

  function requireReady(context){
    return gate.wait(context).then(()=>{
      const meta=context&&context.productionMeta;
      if(!context?.printBase64||!meta||Math.abs(Number(meta.ppm)-PPM)>0.0001)throw new Error('高清生產圖尚未完成，請重新按「完成」。');
      return meta;
    });
  }

  window.openPreview=function(){
    if(previewRun)return previewRun;
    if(typeof canvas==='undefined'||!canvas||typeof ctx==='undefined'||!ctx)return;
    const target=canvas,context=ctx;
    context.productionMeta=null;
    const work=gate.begin(context,async()=>{
      let result;
      if(!window.BenfuwanPrintMask.usesRegisteredFilm(context.filmFrame)){
        result=typeof oldOpen==='function'?await oldOpen.apply(this,arguments):undefined;
        if(canvas!==target||ctx!==context||!context.mockupBase64)throw new Error('預覽尚未完成，請再試一次。');
      }
      context.printBase64=null;
      setBusy(true,'正在完成 720 DPI 高清生產圖...');
      await rebuildHQ(target,context);
      return result;
    });
    previewRun=work.catch(error=>{
      context.printBase64=null;
      context.productionMeta=null;
      console.error('[PRINT] HQ production render failed',error);
      toast('高清生產圖產生失敗：'+(error?.message||'請返回設計後再試一次'));
      return false;
    }).finally(()=>{previewRun=null;setBusy(false)});
    return previewRun;
  };

  window.confirmDesignToCart=async function(){
    const context=ctx;
    setBusy(true,'正在確認高清生產圖...');
    try{
      const meta=await requireReady(context);
      await oldConfirm.apply(this,arguments);
      if(!cartItem||cartItem.printBase64!==context.printBase64)throw new Error('購物車未能保存高清生產圖，請再試一次。');
      cartItem.productionMeta={...meta};
      await idbSet('cart',cartItem);
    }catch(error){
      console.error('[PRINT] cart blocked until HQ is ready',error);
      toast(error?.message||'高清生產圖尚未完成，請再試一次。');
    }finally{setBusy(false)}
  };

  function isReadyCart(item){
    return Boolean(item?.printBase64&&Math.abs(Number(item.productionMeta?.ppm)-PPM)<=0.0001);
  }

  window.submitOrder=async function(){
    if(!cartItem)cartItem=await idbGet('cart');
    if(!isReadyCart(cartItem)){
      toast('購物車內的生產圖不是 720 DPI 高清版本，請返回設計並重新加入購物車。');
      return;
    }
    return oldSubmit.apply(this,arguments);
  };

  window.BenfuwanProductionHQ=Object.freeze({
    PPM,
    DPI:720,
    pixelsForMm,
    createGate,
    isReadyCart,
    begin:(context,work)=>gate.begin(context,work),
    whenReady:context=>requireReady(context),
    state:()=>gate.state()
  });
})();
