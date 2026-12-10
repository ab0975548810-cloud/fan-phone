/* Order recovery uses the existing storefront editor, in an isolated admin mode. */
(function(){
  'use strict';
  if(window.BenfuwanPixelEditor)return;
  const core=()=>window.BenfuwanEditableSticker;
  for(const key of ['aiOutlineSource','aiRemovalMode','aiOutlineStyle','aiOutlineStrength','aiOutlineWidth','aiOutlineColor'])if(!CUSTOM_PROPS.includes(key))CUSTOM_PROPS.push(key);
  // Match the isolated production renderer without changing interactive caching.
  const preview=window.openPreview;let previewWork=null;
  window.openPreview=function(){
    if(previewWork)return previewWork;
    const target=canvas;if(!target)return preview.apply(this,arguments);
    const objects=target.getObjects().map(o=>[o,o.objectCaching]);
    const args=arguments;
    previewWork=(async()=>{try{objects.forEach(([o])=>o.set('objectCaching',false));return await preview.apply(this,args);}
      finally{objects.forEach(([o,cached])=>o.set('objectCaching',cached));if(canvas===target)target.requestRenderAll();}})().finally(()=>{previewWork=null;});
    return previewWork;
  };
  async function serialize(){
    await ensureCanvasFonts();
    const data=canvas.layer_contract_version==='multilayer-v1'?await BenfuwanMultilayer.serialize(canvas,ctx):await core().serialize(canvas,ctx);
    data.orderDesignVersion=1;
    return data;
  }
  if(!window.__bfOrderDesignMode){
    // Capture before the cart's existing draft transaction, not after navigation.
    const confirm=window.confirmDesignToCart,set=window.idbSet;let pending=null,running=false;
    window.idbSet=function(key,value){if(key==='cart'&&pending&&value?.printBase64===pending.print&&value.modelId===pending.design.modelId&&value.styleId===pending.design.styleId)value.designJson=pending.design;return set.apply(this,arguments);};
    window.confirmDesignToCart=async function(){
      if(running)return;running=true;
      try{const design=await serialize();pending={design,print:ctx.printBase64};return await confirm.apply(this,arguments);}
      catch(error){toast('原始設計無法完整保存：'+error.message);}
      finally{pending=null;running=false;}
    };
    return;
  }
  let work=null,saving=false,ready=false,dirty=false,generation=0;
  const orderId=decodeURIComponent(location.pathname.split('/').pop());
  const root='/api/admin/order-design/'+encodeURIComponent(orderId);
  const livePreview=window.openPreview;
  let savedPreview=null;
  window.openPreview=function(){
    if(savedPreview)return savedPreview;
    if(!work||!ready||dirty||work.design.production?.filmFrame)return livePreview.apply(this,arguments);
    const version=work.version,target=canvas;
    savedPreview=(async()=>{
      setBusy(true,'正在讀取已儲存的 720 DPI 生產圖…');
      ctx.printBase64=ctx.mockupBase64=ctx.productionMeta=null;
      try{
        const response=await fetch(root+'/saved-preview/'+version,{cache:'no-store'});
        if(response.status===404)return await livePreview();
        if(!response.ok)throw Error('已儲存的生產圖暫時無法驗證');
        const blob=await response.blob();
        const dimensions=new DataView(await blob.slice(16,24).arrayBuffer());
        const data=await new Promise((resolve,reject)=>{
          const reader=new FileReader();reader.onload=()=>resolve(reader.result);reader.onerror=reject;
          reader.readAsDataURL(blob);
        });
        if(dirty||work.version!==version||canvas!==target)return await livePreview();
        const width=dimensions.getUint32(0),height=dimensions.getUint32(4);
        ctx.printBase64=ctx.mockupBase64=data;
        ctx.productionMeta={dpi:720,ppm:28.3464567,width,height};
        document.querySelector('.design-checker').style.aspectRatio=width+' / '+height;
        const overlay=document.getElementById('preview-phone-mask');
        if(overlay)overlay.style.display='none';
        document.getElementById('preview-image').src=data;
        document.getElementById('preview-title').textContent=[ctx.modelName,ctx.styleName].filter(Boolean).join('・');
        document.querySelector('.preview-info p').textContent='此預覽來自已儲存的 720 DPI 圖檔。送印須另通過歷史定位驗證。';
        navigate('page-preview');
      }catch(error){toast(error.message||'已儲存的生產圖無法讀取');}
      finally{setBusy(false);savedPreview=null;}
    })();
    return savedPreview;
  };
  // This tab never reads or writes the customer's local cart/draft database.
  window.idbGet=async()=>null;window.idbSet=async()=>{};window.idbDel=async()=>{};
  window.submitOrder=()=>toast('此處只保存設計修改，不建立銷售訂單');
  window.confirmDesignToCart=()=>save();
  window.startNewDesign=()=>false;
  window.navBack=()=>{if(document.querySelector('#page-preview.active'))navigate('page-editor');else location.href='/admin';};
  window.addEventListener('beforeunload',event=>{if(ready&&dirty){event.preventDefault();event.returnValue='';}});
  async function api(path,body){
    const early=path==='/open'?window.__bfOrderDesignQuick?.open:null;
    const r=early?await early:await fetch(root+path,{method:'POST',credentials:'same-origin',cache:'no-store',headers:{'Content-Type':'application/json','X-Order-Design':'1'},body:JSON.stringify(body||{})});
    if(!r)throw Error('無法連線讀取訂單設計，請重新整理');
    const data=await r.json();
    if(!r.ok||data.status!=='success'){
      const error=Error(data.msg||'設計服務暫時無法使用');error.code=data.code;throw error;
    }
    return data;
  }
  async function save(sendNow=false){
    if(!work||saving||!ready)return;
    saving=true;
    const buttons=[document.getElementById('order-design-save'),document.querySelector('#page-editor .done')];
    const status=document.getElementById('order-design-status');
    const finish=buttons[1], originalLabel=finish.textContent;
    const progress=(label,message)=>{
      if(sendNow)finish.textContent=label;
      status.textContent=message;
    };
    buttons.forEach(button=>button.disabled=true);
    if(sendNow)finish.setAttribute('aria-busy','true');
    progress('處理中…','正在整理圖層…');
    let uploaded=null;
    try{
      // Let the browser display the locked button before serializing large designs.
      await new Promise(resolve=>setTimeout(resolve,0));
      clearTimeout(historyTimer);recordHistory();
      if(sendNow&&!dirty&&work.version<2){status.textContent='請先修改設計';toast(status.textContent);return;}
      if(dirty||!sendNow){
        const submitted=generation;
        progress('準備圖檔…','正在準備原始素材…');
        const design=await serialize();uploaded=await BenfuwanDesignSources.prepare(design);
        progress('產生印檔…','正在儲存設計並輸出 720 DPI 生產圖…');
        const result=await api('/save',{work:work.work,design:uploaded});
        work={...work,version:result.version,hash:result.hash,work:result.work};
        dirty=generation!==submitted;
        // The saved version now owns immutable assets. Release temporary uploads
        // independently; neither release nor its network response gates dispatch.
        void BenfuwanDesignSources.release(uploaded);
        uploaded=null;
        status.textContent=`V${work.version} 草稿已保存；原生產圖未變更`;
      }
      if(!sendNow)return;
      if(dirty)throw Error('儲存期間設計又有變更，請按「完成」儲存最新修改');
      progress('送瑞印中…',`V${work.version} 已儲存，正在確認瑞印任務…`);
      const result=await BenfuwanRevisionReview.finish(orderId,work);
      status.textContent=`V${result.version} 傳送成功 · 瑞印任務編號 ${result.vendorTaskId}`;
      if(!dirty)BenfuwanRevisionReview.returnToOrders(orderId,result);
      else status.textContent+='；仍有未儲存的修改';
    }catch(error){
      status.textContent=(sendNow&&work.version>=2&&!dirty?`V${work.version} 已儲存。 `:'')+error.message;
      toast(status.textContent);
    }finally{
      if(uploaded)void BenfuwanDesignSources.release(uploaded);
      if(sendNow){finish.removeAttribute('aria-busy');finish.textContent=originalLabel;}
      saving=false;buttons.forEach(button=>button.disabled=false);
    }
  }
  async function compare(){
    if(!work||saving||!ready)return;
    if(dirty){toast('請先儲存修改，再比較實際保存的 V1／V2');return;}
    const reviewed=work,stamp=JSON.stringify(canvas.toJSON(CUSTOM_PROPS));
    try{await BenfuwanRevisionReview.open({orderId,work:reviewed,valid:()=>!dirty&&work.hash===reviewed.hash&&JSON.stringify(canvas.toJSON(CUSTOM_PROPS))===stamp});}
    catch(error){toast(error.message);document.getElementById('order-design-status').textContent=error.message;}
  }
  async function boot(){
    showPage('page-editor');
    const finish=document.querySelector('#page-editor .done');finish.disabled=true;
    finish.onclick=()=>save(true);
    BenfuwanRevisionReview.toolbar('<button id="order-design-save" disabled>儲存草稿</button><button id="order-design-review" disabled>版本紀錄</button>',
      '<span id="order-design-status" role="status">正在驗證原始設計…</span>');
    document.getElementById('order-design-save').onclick=()=>save();
    document.getElementById('order-design-review').onclick=compare;
    try{
      void loadEditorLibraries();
      work=await api('/open');const d=work.design,p=d.production,c=d.editorContext||{};
      const profile={preview_mask_img:c.previewPath||p.maskPath,print_line_img:p.maskPath,print_w:p.printW,print_h:p.printH,print_x:c.printX||0,print_y:c.printY||0,print_angle:c.printAngle||0};
      if(p.filmFrame)Object.assign(profile,{film_bleed_mm:p.filmFrame.bleed,film_pages:p.filmFrame.sources,
        film_rotated_xy:p.filmFrame.rotatedXY,
        ...(p.filmFrame.version==='physical-film-edge-v1'?{film_bleed_source:p.filmFrame.version}:{})});
      const model={id:d.modelId,name:c.modelName||d.modelId,status:true,brand:'訂單快照',product_type:c.productType||'phone_case',direct_style_id:d.styleId,case_profiles:{[d.styleId]:profile}};
      const style={id:d.styleId,name:c.styleName||d.styleId,status:true,product_type:model.product_type,price:1,colors:[]};
      shopData.models=[model];shopData.styles=[style];shopData.brands=['訂單快照'];
      ctx={...ctx,modelId:d.modelId,styleId:d.styleId,modelName:model.name,styleName:style.name,maskUrl:profile.preview_mask_img,printLineUrl:profile.print_line_img,printW:p.printW,printH:p.printH,printX:profile.print_x,printY:profile.print_y,printAngle:profile.print_angle,filmFrame:p.filmFrame||null,backgroundColor:d.background||'transparent',backgroundOpacity:1};
      await startEditor(false);
      restoringHistory=true;
      canvas.setDimensions(d.logicalCanvas);
      const editor=canvas;
      const clip=BenfuwanPrintMask.ensureClip(editor,BenfuwanPrintMask.usesRegisteredFilm(ctx.filmFrame)?ctx.maskUrl:ctx.printLineUrl,false,ctx.filmFrame);
      const objects=d.objects.concat(d.emptyTemplateSlots||[],d.editorGuides||[]);
      // Fabric already loads and decodes the assets. Check nested groups and
      // clip paths too, since Fabric may silently drop an undecodable child.
      const restored=(expected,actual)=>expected.length===actual.length&&expected.every((o,i)=>{
        const layer=actual[i];
        return o.type===layer?.type&&(!o.objects||restored(o.objects,layer.getObjects?.()||[]))&&
          (!o.clipPath||restored([o.clipPath],[layer.clipPath]));
      });
      await Promise.all([clip,new Promise((resolve,reject)=>editor.loadFromJSON(
        {...d,objects,templateState:d.editorState},()=>restored(objects,editor.getObjects())?
          resolve():reject(Error('原始素材無法解碼，圖層未完整恢復'))
      ))]);
      const restoreSources=(objects,assets)=>{for(const o of objects){if(o.orderOutlineSourceId){const a=assets?.find(a=>a.id===o.orderOutlineSourceId);if(!a)throw Error('描邊原始素材缺失');o.aiOutlineSource=a.src;}restoreSources(o._objects||o.objects||[],assets);}};restoreSources(canvas.getObjects(),d.sourceAssets);
      if(d.layer_contract_version){const state=structuredClone(d.editorState);restoreSources(state.initial,state.sourceAssets);canvas.layer_contract_version=d.layer_contract_version;canvas.templateState=BenfuwanMultilayer.freeze(state);}
      rehydrateCanvas();await core().textFonts(canvas);await core().rehydrate(canvas);
      // loadFromJSON clears the Canvas clip; reapply the already decoded guide.
      await BenfuwanPrintMask.ensureClip(canvas,ctx.filmFrame?ctx.maskUrl:ctx.printLineUrl,false,ctx.filmFrame);
      restoringHistory=false;historyStack=[];historyIndex=-1;recordHistory(true);renderLayerList();canvas.renderAll();
      window.BenfuwanEditorAccess?.fitCanvas?.();
      ready=true;finish.disabled=false;document.getElementById('order-design-save').disabled=false;
      document.getElementById('order-design-review').disabled=false;
      const changed=()=>{dirty=true;generation++;};
      for(const event of ['object:added','object:removed','object:modified','text:changed'])canvas.on(event,changed);
      const record=window.recordHistory;
      window.recordHistory=function(...args){
        const previous=historyStack[historyIndex];
        const result=record.apply(this,args);
        if(historyStack[historyIndex]!==previous)changed();
        return result;
      };
      document.getElementById('order-design-status').textContent=`正在編輯 V${work.version}${d.remakeNotice?' · '+d.remakeNotice:''}`;
      const previewSave=document.querySelector('.preview-buttons .primary');if(previewSave)previewSave.textContent='儲存修改（不送印）';
      window.__bfOrderDesignQuick?.done();
    }catch(error){
      window.__bfOrderDesignQuick?.done();
      if(error.code==='PIXEL_SOURCE_AVAILABLE'){
        location.replace(location.pathname+'?pixel=1');return;
      }
      console.error('Order design initialization failed',error);
      restoringHistory=false;ready=false;
      document.body.replaceChildren();const msg=document.createElement('p');msg.style.cssText='padding:24px;white-space:pre-wrap';msg.textContent='無法重新編輯此訂單\n'+error.message;
      const back=document.createElement('a');back.href='/admin';back.textContent='返回後台';document.body.append(msg,back);
      const pixel=document.createElement('a');pixel.href=location.pathname+'?pixel=1';pixel.textContent='以原始生產圖進行修改（保留排版）';pixel.style.cssText='display:block;padding:16px';document.body.append(pixel);
      const remake=document.createElement('button');remake.textContent='建立獨立重製草稿（不恢復舊圖層）';
      remake.onclick=async()=>{
        if(!confirm('將以目前商品設定建立空白草稿，原訂單及原圖會保留。確定開始？'))return;
        remake.disabled=true;
        try{await api('/remake',{confirm:'new-design-current-profile'});location.reload();}
        catch(e){msg.textContent=e.message;remake.disabled=false;}
      };
      document.body.append(remake);
    }
  }
  if(document.readyState==='loading')document.addEventListener('DOMContentLoaded',boot,{once:true});else boot();
})();
