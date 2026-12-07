/* Pixel repair mode reuses the storefront canvas and tools, never its checkout. */
(function(){
  'use strict';
  if(!window.__bfOrderDesignMode||new URLSearchParams(location.search).get('pixel')!=='1')return;
  if(window.BenfuwanPixelEditor)return;
  window.BenfuwanPixelEditor=true;
  window.idbGet=async()=>null;window.idbSet=async()=>{};window.idbDel=async()=>{};
  const editorURL = new URL(location.href);
  const order=decodeURIComponent(location.pathname.split('/').pop()),root='/api/admin/order-design/'+encodeURIComponent(order)+'/pixel';
  let work,busy=false,dirty=false,generation=0,checkpointQueued=false,durableGeneration=-1;
  let productClip=null,printGuideReady=false;
  let checkpointWrite=Promise.resolve(), recoveryReady=false, recoveryUnavailable=false, checkpointScene=null;
  const localImages=new Map();
  const recoveryBytes=new WeakMap();
  let lastRemoved=null,backgroundState=null;
  const props=()=>CUSTOM_PROPS.concat(['pixelErase','pixelExtractionMask','pixelExtractionBounds','pixelExtractionMaskKey','pixelBackdrop']);
  const emit=(name,details={})=>window.dispatchEvent(new CustomEvent('pixel-editor-diagnostic',{detail:{name,...details}}));
  const reportRecovery=()=>{
    const el=document.getElementById('pixel-recovery');
    if(el)el.textContent=recoveryUnavailable?'本機草稿暫存失敗，請先儲存修改再離開。':dirty?(durableGeneration===generation?'已暫存至此裝置。重新載入後可繼續編輯。':'正在暫存本機草稿…'):'';
  };
  function checkpoint(scene=null){
    if(!recoveryReady||!dirty)return;
    checkpointScene=scene;
    if(checkpointQueued)return;
    checkpointQueued=true;reportRecovery();
    queueMicrotask(()=>{
      checkpointQueued=false;
      const scene=checkpointScene;checkpointScene=null;
      if(!dirty||restoringHistory||!canvas)return;
      const objects=scene?JSON.parse(scene).objects:canvas.getObjects().map(o=>o.toObject(props()));
      const serialized=scene||JSON.stringify(objects);
      const assets=[...localImages].filter(([url])=>serialized.includes(url));
      const captured=generation,hash=work.hash;
      checkpointWrite=checkpointWrite.catch(()=>{}).then(async()=>{
        // WebKit can reject Blob values in IndexedDB. Convert off the
        // interaction path and reuse the bytes across undo checkpoints.
        const stored=await Promise.all(assets.map(async([url,blob])=>{
          if(!recoveryBytes.has(blob))recoveryBytes.set(blob,blob.arrayBuffer());
          return [url,await recoveryBytes.get(blob)];
        }));
        await BenfuwanPixelRecovery.write(order,{hash,objects,assets:stored});
        durableGeneration=captured;recoveryUnavailable=false;reportRecovery();
      }).catch(error=>{
        recoveryUnavailable=true;reportRecovery();
        emit('checkpoint-error',{cause:error.name});
      });
    });
  }
  function reviveSources(value, urls){
    if(typeof value==='string')return urls.get(value)||value;
    if(Array.isArray(value))return value.map(item=>reviveSources(item,urls));
    if(value&&typeof value==='object')return Object.fromEntries(Object.entries(value).map(([key,item])=>[key,reviveSources(item,urls)]));
    return value;
  }
  async function restoreDraft(design){
    const draft=await BenfuwanPixelRecovery.read(order);
    if(!draft||draft.hash!==design.hash)return false;
    const urls=new Map();
    for(const [src,stored] of draft.assets){
      const blob=stored instanceof Blob?stored:new Blob([stored],{type:'image/png'});
      const url=URL.createObjectURL(blob);
      urls.set(src,url);localImages.set(url,blob);
      if(stored instanceof ArrayBuffer)recoveryBytes.set(blob,Promise.resolve(stored));
    }
    const objects=await enliven(reviveSources(draft.objects,urls));
    canvas.getObjects().slice().forEach(obj=>canvas.remove(obj));
    objects.forEach(obj=>canvas.add(obj));
    dirty=true;return true;
  }
  const enliven=objects=>new Promise((ok,no)=>fabric.util.enlivenObjects(objects,ready=>
    ready.length===objects.length?ok(ready):no(Error('部分素材無法復原，請重新開啟'))));
  function pruneImages(){
    for(const [url] of localImages){
      if(historyStack.some(scene=>scene.includes(url)))continue;
      URL.revokeObjectURL(url);localImages.delete(url);
    }
  }
  const api=async(path,data)=>{const binary=data instanceof FormData;const r=await fetch(root+path,{method:'POST',headers:binary?{'X-Order-Design':'1'}:{'Content-Type':'application/json','X-Order-Design':'1'},body:binary?data:JSON.stringify(data||{})});if(r.status===413)throw Error('修改內容超過上傳容量，請減少新增圖片後再儲存');const j=await r.json();if(!r.ok||j.status!=='success')throw Error(j.msg||'操作失敗，原圖未變更');return j;};
  const status=message=>{document.getElementById('pixel-status').textContent=message;};
  async function loadProductGuide(path){
    const notice=document.getElementById('pixel-guide-status');
    const validation=document.getElementById('pixel-print-status');
    const controller=new AbortController();
    const timer=setTimeout(()=>controller.abort(),20000);
    try{
      const response=await fetch(path,{signal:controller.signal});
      if(!response.ok)throw Error('商品預覽無法載入');
      const {guide,notice:reason}=await response.json();
      if(!guide){notice.textContent=reason;validation.textContent='缺少可驗證的歷史刀圖，禁止送印。';return;}
      const [mask,preview]=await Promise.all([
        BenfuwanPrintMask.loadImage(guide.mask,'刀圖無法載入'),
        BenfuwanPrintMask.loadImage(guide.preview,'商品預覽無法載入')
      ]);
      const [left,top,width,height]=guide.crop;
      let geometry={width:canvas.width/width,height:canvas.height/height};
      if(guide.geometry){
        const [printW,printH]=guide.geometry,[frameW,frameH]=guide.maskFrame;
        geometry=BenfuwanModelProfile.editorGeometry({product_type:guide.productType},
          {printW,printH},{width:frameW,height:frameH});
      }
      productClip=BenfuwanPrintMask.mountCroppedEditorFrame(canvas,mask,preview,
        {left,top,width,height,editorWidth:geometry.width,editorHeight:geometry.height,productType:guide.productType},
        guide.source==='archive'?'原訂單商品預覽':'商品後台上傳的預覽');
      printGuideReady=guide.printReady;
      notice.textContent=reason||(work.design.proof?.alphaExpansion?'按完成會按原刀圖重新產生生產圖，並保留已儲存的草稿。':'');
      validation.textContent='';
      rebuildBackground();
      window.BenfuwanEditorAccess?.fitCanvas?.();
    }catch(_){validation.textContent='';notice.textContent='商品預覽或刀圖暫時無法載入，請重新開啟後核對。';}
    finally{clearTimeout(timer);}
  }
  window.submitOrder=()=>toast('修補模式不建立銷售訂單');window.confirmDesignToCart=()=>save();
  window.openPreview=()=>compare();
  window.startNewDesign=()=>false;
  window.applyCaseBoundaryClip=()=>{if(typeof canvas!=='undefined'&&canvas)canvas.clipPath=productClip;};
  window.addEventListener('beforeunload',e=>{if(dirty&&durableGeneration!==generation){e.preventDefault();e.returnValue='';}});
  const button=(text,id,fn)=>{const b=document.createElement('button');b.textContent=text;b.id=id;b.onclick=fn;return b;};
  let selecting=false,manualSelecting=false,firstCorner=null,originalPreview=null,previewBitmap=null,previewBackground=null,originalBackground=null,backdropBitmap=null;
  const fabricImage=url=>new Promise((resolve,reject)=>fabric.Image.fromURL(url,im=>im?resolve(im):reject(Error('提取素材無法載入')),{crossOrigin:'anonymous'}));
  let contour=null;
  function updateSelectionMode(){
    canvas.skipTargetFind=Boolean(selecting||manualSelecting||contour);
    if(canvas.skipTargetFind)canvas.discardActiveObject();
    document.getElementById('pixel-extract').setAttribute('aria-pressed',String(selecting));
    document.getElementById('pixel-rectangle').setAttribute('aria-pressed',String(manualSelecting));
    document.getElementById('pixel-contour').setAttribute('aria-pressed',String(Boolean(contour)));
    canvas.requestRenderAll();
  }
  function rebuildBackground(){
    if(!originalPreview||!canvas)return;
    const masks=canvas.getObjects().filter(obj=>obj.pixelExtractionMask&&obj.type==='image');
    const backdrop=canvas.getObjects().find(obj=>obj.pixelBackdrop)?.pixelBackdrop;
    const w=canvas.getWidth(),h=canvas.getHeight();
    const key=JSON.stringify([w,h,printGuideReady,backdrop,masks.map(obj=>[
      obj.getSrc(),obj.left,obj.top,obj.width,obj.height,obj.scaleX,obj.scaleY
    ])]);
    if(backgroundState?.key===key){
      if(canvas.backgroundImage!==backgroundState.image)canvas.setBackgroundImage(backgroundState.image);
      return;
    }
    if(!masks.length&&!backdrop){
      backgroundState={key,image:originalBackground};
      canvas.setBackgroundImage(originalBackground,()=>canvas.requestRenderAll());
      return;
    }
    if(!previewBitmap){
      previewBitmap=document.createElement('canvas');
      previewBitmap.width=Math.ceil(w);previewBitmap.height=Math.ceil(h);
      previewBackground=new fabric.Image(previewBitmap,{
        scaleX:w/previewBitmap.width,scaleY:h/previewBitmap.height,
        selectable:false,evented:false,objectCaching:false
      });
    }
    const context=previewBitmap.getContext('2d');
    context.setTransform(previewBitmap.width/w,0,0,previewBitmap.height/h,0,0);
    context.clearRect(0,0,w,h);
    context.drawImage(originalPreview,0,0,w,h);
    context.globalCompositeOperation='destination-out';
    for(const obj of masks){
      const source=obj.getElement();
      if(source)context.drawImage(source,obj.left,obj.top,obj.width*obj.scaleX,obj.height*obj.scaleY);
    }
    if(backdrop){
      if(!backdropBitmap){
        backdropBitmap=document.createElement('canvas');
        backdropBitmap.width=previewBitmap.width;backdropBitmap.height=previewBitmap.height;
      }
      const paint=backdropBitmap.getContext('2d');
      paint.clearRect(0,0,backdropBitmap.width,backdropBitmap.height);
      paint.globalCompositeOperation='source-over';paint.globalAlpha=backdrop.opacity;
      paint.fillStyle=backdrop.color;paint.fillRect(0,0,backdropBitmap.width,backdropBitmap.height);
      paint.globalAlpha=1;
      if(!printGuideReady){
        paint.globalCompositeOperation='destination-in';
        paint.drawImage(originalPreview,0,0,backdropBitmap.width,backdropBitmap.height);
      }
      context.globalCompositeOperation='destination-over';context.drawImage(backdropBitmap,0,0,w,h);
    }
    context.globalCompositeOperation='source-over';
    backgroundState={key,image:previewBackground};
    canvas.setBackgroundImage(previewBackground,()=>canvas.requestRenderAll());
  }
  function applyBackground(color,opacity){
    ctx.backgroundColor=color;ctx.backgroundOpacity=opacity;
    const existing=canvas.getObjects().find(obj=>obj.pixelBackdrop);
    if(color==='transparent'&&existing)canvas.remove(existing);
    if(/^#[0-9a-f]{6}$/i.test(color)){
      const config={color,opacity};
      if(existing)existing.pixelBackdrop=config;
      else canvas.add(new fabric.Rect({width:1,height:1,role:'guide',visible:false,selectable:false,evented:false,pixelBackdrop:config}));
    }
    rebuildBackground();recordHistory();
  }
  async function extractionImage(source){
    const prefix='data:image/png;base64,', parts=[];
    if(!source.startsWith(prefix))throw Error('提取素材格式錯誤');
    for(let i=prefix.length;i<source.length;i+=32768){
      const segment=atob(source.slice(i,i+32768));
      parts.push(Uint8Array.from(segment,ch=>ch.charCodeAt(0)));
    }
    const blob=new Blob(parts,{type:'image/png'});
    const url=URL.createObjectURL(blob);
    try{return {image:await fabricImage(url),url,blob};}
    catch(error){URL.revokeObjectURL(url);throw error;}
  }
  async function extractAt(point,rectangle=null,polygon=null){
    if(busy||!work)return;
    busy=true;status('正在從原圖提取素材…');
    const loaded=[];
    try{
      const payload=polygon?{work:work.work,polygon}:rectangle?{work:work.work,rectangle}:{work:work.work,x:point.x,y:point.y};
      const result=await api('/extract',payload);
      const bounds=result.bounds,factor=work.design.factor;
      if(canvas.getObjects().some(o=>o.pixelExtractionBounds&&JSON.stringify(o.pixelExtractionBounds)===JSON.stringify(bounds)))
        throw Error('這個圖案已經提取過，請直接移動既有圖層');
      const key=result.eraseHash+':'+bounds.join(',');
      const existing=canvas.getObjects().find(o=>o.pixelExtractionMaskKey===key);
      const assets=await Promise.allSettled([extractionImage(result.cutout),...(existing?[]:[extractionImage(result.erase)])]);
      for(const asset of assets)if(asset.status==='fulfilled')loaded.push(asset.value);
      const failure=assets.find(asset=>asset.status==='rejected');
      if(failure)throw failure.reason;
      for(const {url,blob} of loaded)localImages.set(url,blob);
      const picture=loaded[0].image;
      const mask=existing||loaded[1].image;
      const placement={left:bounds[0]/factor,top:bounds[1]/factor,scaleX:1/factor,scaleY:1/factor};
      mask.set({...placement,pixelErase:true,pixelExtractionMask:true,pixelExtractionMaskKey:key,visible:false,selectable:false,evented:false,objectCaching:false});
      picture.set({...placement,pixelExtractionBounds:bounds,objectCaching:false});
      if(!existing)canvas.add(mask);
      canvas.add(picture);canvas.setActiveObject(picture);
      canvas.requestRenderAll();recordHistory();
      status('已提取 '+result.pixels+' 個像素：現在可以移動、縮放、旋轉或刪除圖層。原始 V1 不變。');
    }catch(error){status(error.message);}
    finally{
      for(const asset of loaded)if(!localImages.has(asset.url))URL.revokeObjectURL(asset.url);
      busy=false;pruneImages();
    }
  }
  function mark(scene){dirty=true;generation++;checkpoint(typeof scene==='string'?scene:null);}
  async function rasterObject(o,form,uploads){
    const value=o.toObject(props());
    if(o.type==='image' && !/^data:image\/png;base64,/.test(value.src)){
      const src=new URL(value.src,location.href);
      const archived=root+'/assets/';
      const reference=src.pathname.slice(archived.length).match(/^\d+\/[a-f0-9]{64}$/);
      if(src.origin===location.origin&&src.pathname.startsWith(archived)&&reference){
        value.src=src.pathname;
      }else{
        let name=uploads.get(value.src);
        if(!name){
          name='layer-'+uploads.size;
          let blob=localImages.get(value.src);
          if(!blob){
            const el=o.getElement(),bitmap=document.createElement('canvas');
            bitmap.width=el.naturalWidth||el.width;bitmap.height=el.naturalHeight||el.height;
            try{bitmap.getContext('2d').drawImage(el,0,0);blob=await pngBlob(bitmap);}
            finally{bitmap.width=bitmap.height=0;}
          }
          form.append(name,blob,name+'.png');
          uploads.set(value.src,name);
        }
        value.src=name;
      }
    }
    if(o._objects){
      value.objects=[];
      for(const child of o._objects)value.objects.push(await rasterObject(child,form,uploads));
    }
    if(o.clipPath)value.clipPath=await rasterObject(o.clipPath,form,uploads);
    return value;
  }
  const pngBlob=bitmap=>new Promise((ok,no)=>bitmap.toBlob(
    blob=>blob?.size?ok(blob):no(Error('圖片編碼失敗，請重試')),'image/png'));
  const tileEdge=1024;
  function renderTile(design,objects,name,x,y,width,height){
    const background=canvas.backgroundImage,clip=canvas.clipPath,view=canvas.viewportTransform.slice();
    const skip=canvas.skipOffscreen;
    const settings=objects.map(o=>[o,o.visible,o.objectCaching]);
    try{
      canvas.backgroundImage=null;
      canvas.clipPath=null;
      canvas.skipOffscreen=false;
      canvas.setViewportTransform([1,0,0,1,0,0]);
      settings.forEach(([o,v])=>o.set({visible:name==='erase'?!!o.pixelErase&&(v||!!o.pixelExtractionMask):v&&!o.pixelErase,objectCaching:false}));
      return canvas.toCanvasElement(design.factor,{
        left:x/design.factor,top:y/design.factor,
        width:(width+.001)/design.factor,height:(height+.001)/design.factor
      });
    }finally{
      canvas.backgroundImage=background;canvas.clipPath=clip;canvas.skipOffscreen=skip;canvas.setViewportTransform(view);
      settings.forEach(([o,v,c])=>o.set({visible:v,objectCaching:c}));canvas.requestRenderAll();
    }
  }
  async function saveDraft(){
      await ensureCanvasFonts();canvas.discardActiveObject();
      clearTimeout(historyTimer);recordHistory();
      const submitted=generation, objects=canvas.getObjects().slice(), design=work.design;
      const form=new FormData();
      form.append('work',work.work);
      await Promise.resolve();await checkpointWrite;
      const uploads=new Map(), serial=[];
      for(const object of objects)serial.push(await rasterObject(object,form,uploads));
      form.append('objects',new Blob([JSON.stringify(serial)],{type:'application/json'}),'objects.json');
      form.append('tiles','1024');
      const [fullWidth,fullHeight]=design.size;
      const exportStart=performance.now();
      for(const name of ['overlay','erase']){
        status(name==='overlay'?'正在儲存圖層…':'正在儲存擦除範圍…');
        for(let y=0;y<fullHeight;y+=tileEdge){
          for(let x=0;x<fullWidth;x+=tileEdge){
            if(generation!==submitted||restoringHistory)throw Error('畫布已變更，請重新儲存');
            const width=Math.min(tileEdge,fullWidth-x),height=Math.min(tileEdge,fullHeight-y);
            const bitmap=renderTile(design,objects,name,x,y,width,height);
            try{
              if(bitmap.width!==width||bitmap.height!==height)throw Error('高解析度畫布尺寸不符，請重新開啟再試');
              form.append(name+'-'+x+'-'+y,await pngBlob(bitmap),name+'.png');
            }finally{bitmap.width=bitmap.height=0;}
          }
        }
      }
      emit('export',{ms:performance.now()-exportStart,pixels:tileEdge*tileEdge});
      if(generation!==submitted||restoringHistory)throw Error('畫布已變更，請重新儲存');
      const result=await api('/save',form);
      work=result;dirty=generation!==submitted;
      if(dirty){checkpoint();}
      else{
        try{await BenfuwanPixelRecovery.remove(order);}
        catch(e){emit('checkpoint-error');}
        reportRecovery();
      }
      document.getElementById('pixel-guide-status').textContent='';
      status('V'+work.version+' 已保存'+(work.design.profile?'；尚未送印':'；缺少可驗證的商品刀圖，禁止送印')+(dirty?'；另有尚未保存的修改':''));
  }
  async function save(sendNow=false){
    if(!work||!recoveryReady||busy)return;
    if(sendNow&&!dirty&&work.version<2){status('請先修改設計');return;}
    busy=true;
    const buttons=[document.getElementById('pixel-save'),document.querySelector('#page-editor .done')];
    buttons.forEach(button=>button.disabled=true);
    try{
      const blockedLegacyDraft=work.design.proof?.alphaExpansion&&!work.design.proof?.printMask;
      if(dirty||!sendNow||(blockedLegacyDraft&&printGuideReady))await saveDraft();
      if(!sendNow)return;
      if(dirty)throw Error('儲存期間設計又有變更，請按「完成」儲存最新修改');
      status('V'+work.version+' 已儲存，正在確認瑞印任務…');
      const result=await BenfuwanRevisionReview.finish(order,work);
      status('V'+result.version+' 傳送成功 · 瑞印任務編號 '+result.vendorTaskId+(dirty?'；仍有未儲存的修改':''));
      if(!dirty)BenfuwanRevisionReview.returnToOrders(order,result);
    }catch(e){status((sendNow&&work.version>=2&&!dirty?'V'+work.version+' 已儲存。 ':'')+e.message);}
    finally{busy=false;buttons.forEach(button=>button.disabled=false);}
  }
  async function compare(){
    if(!work||busy)return;
    if(dirty){status('請先儲存修改，再比較實際保存的 V1／V2');return;}
    const layers=()=>JSON.stringify(canvas.getObjects().map(o=>o.toObject(CUSTOM_PROPS)));
    const reviewed=work,stamp=layers();
    try{await BenfuwanRevisionReview.open({orderId:order,work:reviewed,prefix:'pixel',valid:()=>!dirty&&work.hash===reviewed.hash&&layers()===stamp});}
    catch(e){status(e.message);}
  }
  async function restorePixelHistory(json, previousIndex){
    const editor=canvas;
    const expected=JSON.parse(json).objects;
    const previous=editor.getObjects().slice();
    const available=new Map();
    for(const layer of new Set([...previous,...(lastRemoved?[lastRemoved]:[])])){
      const key=JSON.stringify(layer.toDatalessObject(CUSTOM_PROPS));
      const matches=available.get(key)||[];
      matches.push(layer);available.set(key,matches);
    }
    restoringHistory=true;
    try{
      const missing=[],indices=[];
      const layers=expected.map((serialized,index)=>{
        const match=available.get(JSON.stringify(serialized))?.shift();
        if(!match){missing.push(serialized);indices.push(index);}
        return match;
      });
      if(missing.length)(await enliven(missing)).forEach((layer,index)=>{layers[indices[index]]=layer;});
      if(canvas!==editor)return;
      const renderOnAdd=editor.renderOnAddRemove;
      editor.renderOnAddRemove=false;
      try{
        editor.discardActiveObject();
        const retained=new Set(layers);
        lastRemoved=previous.find(layer=>!retained.has(layer)&&layer.pixelExtractionBounds)||null;
        for(const layer of previous)if(!retained.has(layer))editor.remove(layer);
        layers.forEach((layer,index)=>{
          if(!previous.includes(layer))editor.insertAt(layer,index);
          else if(editor.item(index)!==layer)editor.moveTo(layer,index);
        });
        rehydrateCanvas();
      }finally{editor.renderOnAddRemove=renderOnAdd;}
      editor.requestRenderAll();renderLayerList();
    }catch(error){
      historyIndex=previousIndex;status(error.message);
    }finally{restoringHistory=false;}
  }

  async function boot(){
    showPage('page-editor');
    const finish=document.querySelector('#page-editor .done');finish.disabled=true;
    finish.onclick=()=>save(true);
    const style=document.createElement('style');style.textContent='#page-editor #canvas-shell{border-radius:0!important}#page-editor #safe-guide{display:none!important}#page-editor #canvas-shell.bf-pixel-product-frame{overflow:visible;background:transparent;box-shadow:none}';document.head.append(style);
    const tools=BenfuwanRevisionReview.toolbar('', '<span id="pixel-status" role="status">正在讀取原生產圖…</span> <span id="pixel-print-status" aria-live="polite"></span> <span id="pixel-guide-status" aria-live="polite"></span> <span id="pixel-recovery" aria-live="polite"></span>');
    tools.append(button('儲存草稿','pixel-save',()=>save()),button('版本紀錄','pixel-review',compare));
    tools.append(button('點選原圖素材（提取成圖層）','pixel-extract',()=>{if(!work||busy)return;contour=null;manualSelecting=false;firstCorner=null;selecting=!selecting;updateSelectionMode();status(selecting?'請點一下原始圖案。再次按此鍵取消。':'已取消原圖選取。');}));
    tools.append(button('手動框選素材（點兩個角落）','pixel-rectangle',()=>{if(!work||busy)return;contour=null;manualSelecting=!manualSelecting;selecting=false;firstCorner=null;updateSelectionMode();status(manualSelecting?'請依序點選圖案範圍的左上、右下兩角；可能會切到相鄰圖案，需人工檢查。':'已取消手動框選。');}));
    tools.append(button('沿輪廓點選','pixel-contour',()=>{
      if(!work||busy)return;
      selecting=manualSelecting=false;firstCorner=null;contour=contour?null:[];
      updateSelectionMode();status(contour?'沿素材邊緣依序點選，再按「完成圈選」。再次按此鍵可取消。':'已取消圈選');
    }),button('完成圈選','pixel-contour-done',()=>{
      if(busy)return;
      if(!contour||contour.length<3){status('請先沿素材邊緣選至少三點');return;}
      const polygon=contour;contour=null;updateSelectionMode();void extractAt(null,null,polygon);
    }),button('退回一點','pixel-contour-undo',()=>{
      if(!busy&&contour?.length){contour.pop();canvas.requestRenderAll();status('圈選已標記 '+contour.length+' 點');}
    }));
    tools.append(button('新增局部遮蓋','pixel-cover',()=>{canvas.add(new fabric.Rect({left:10,top:10,width:40,height:40,fill:'#ffffff'}));mark();}));
    tools.append(button('新增擦除區（可移動／縮放）','pixel-erase',()=>{const rect=new fabric.Rect({left:10,top:10,width:40,height:40,fill:'#ff00ff',opacity:1,pixelErase:true});canvas.add(rect);canvas.setActiveObject(rect);mark();}));
    const back=document.querySelector('#page-editor > .top .back');
    back.id='pixel-back';back.setAttribute('aria-label','返回後台');
    back.onclick=async()=>{
      if(busy||restoringHistory)return;
      clearTimeout(historyTimer);recordHistory();
      await Promise.resolve();await checkpointWrite;
      if(recoveryUnavailable&&dirty&&!confirm('本機草稿尚未備妥，確定離開？'))return;
      location.href='/admin';
    };
    try{
      void loadEditorLibraries();
      work=await api('/open');const d=work.design;
      ctx={...ctx,modelId:'pixel-original',styleId:'pixel-original',modelName:d.modelName||'原生產 PNG',styleName:d.styleName||'像素修補',printW:d.size[0]/d.factor/3,printH:d.size[1]/d.factor/3,maskUrl:'',printLineUrl:'',backgroundColor:'transparent',backgroundOpacity:0};
      document.getElementById('editor-model').textContent=ctx.modelName;document.getElementById('editor-style').textContent=ctx.styleName;
      editorURL.hash='editor';history.replaceState({page:'page-editor'},'',editorURL);showPage('page-editor');initCanvas();editorHasSession=true;
      canvas.setDimensions({width:d.size[0]/d.factor,height:d.size[1]/d.factor});canvas.backgroundColor='transparent';canvas.clipPath=null;
      baseClip=new fabric.Rect({left:0,top:0,width:d.size[0]/d.factor,height:d.size[1]/d.factor,absolutePositioned:true});
      // BackgroundImage is outside the selectable object list and all layer controls.
      if(!d.profile)document.getElementById('pixel-print-status').textContent='正在核對此草稿的刀圖及歷史列印定位。';
      void loadProductGuide(d.guidePath);
      const [baseImage,layers]=await Promise.all([fabricImage(d.previewPath||d.basePath),enliven(d.objects)]);
      originalPreview=baseImage.getElement();
      baseImage.set({scaleX:canvas.getWidth()/baseImage.width,scaleY:canvas.getHeight()/baseImage.height,
        selectable:false,evented:false,objectCaching:false});
      originalBackground=baseImage;
      const renderOnAdd=canvas.renderOnAddRemove;
      canvas.renderOnAddRemove=false;
      layers.forEach(o=>canvas.add(o));
      let recovered=false;
      try{recovered=await restoreDraft(work);}
      catch(e){recoveryUnavailable=true;reportRecovery();emit('checkpoint-error',{cause:e.name});}
      canvas.renderOnAddRemove=renderOnAdd;
      for(const name of ['applyTemplate','applyTemplateById'])if(typeof window[name]==='function')window[name]=()=>toast('像素修補不套用模板');
      window.setCanvasBackground=color=>{applyBackground(color,color==='transparent'?0:ctx.backgroundOpacity||1);openBackgroundSheet();};
      window.changeBackgroundOpacity=value=>{
        const opacity=Math.max(0,Math.min(1,Number(value)/100));
        document.getElementById('bg-opacity-label').textContent=value+'%';
        applyBackground(ctx.backgroundColor,opacity);
      };
      window.openPreview=compare;window.confirmDesignToCart=()=>save();
      const rehydrate=window.rehydrateCanvas;
      window.rehydrateCanvas=function(){
        const result=rehydrate.apply(this,arguments);
        for(const obj of canvas.getObjects()){
          if(obj.pixelExtractionMask)obj.set({visible:false,selectable:false,evented:false});
          obj.objectCaching=false;
        }
        const backdrop=canvas.getObjects().find(obj=>obj.pixelBackdrop)?.pixelBackdrop;
        ctx.backgroundColor=backdrop?.color||'transparent';ctx.backgroundOpacity=backdrop?.opacity||0;
        rebuildBackground();
        mark();
        return result;
      };
      const originalRecord=window.recordHistory;
      window.recordHistory=function(...args){
        const background=canvas.backgroundImage,clip=canvas.clipPath;
        canvas.backgroundImage=null;
        canvas.clipPath=null;
        const previous=historyStack[historyIndex];
        try{return originalRecord.apply(this,args);}
        finally{
          canvas.backgroundImage=background;
          canvas.clipPath=clip;
          if(recoveryReady&&historyStack[historyIndex]!==previous)mark(historyStack[historyIndex]);
          pruneImages();
        }
      };
      for(const field of ['pixelErase','pixelExtractionMask','pixelExtractionBounds','pixelExtractionMaskKey','pixelBackdrop'])if(!CUSTOM_PROPS.includes(field))CUSTOM_PROPS.push(field);
      historyStack=[];historyIndex=-1;
      window.rehydrateCanvas();dirty=recovered;recordHistory(true);recoveryReady=true;
      finish.disabled=false;
      if(recovered)durableGeneration=generation;
      if(recovered||recoveryUnavailable)reportRecovery();
      for(const name of ['undoCanvas','redoCanvas']){
        window[name]=function(){
          if(busy||restoringHistory)return;
          clearTimeout(historyTimer);
          recordHistory();
          const previous=historyIndex;
          const next=previous+(name==='undoCanvas'?-1:1);
          if(next<0||next>=historyStack.length){
            toast(next<0?'已經是最前一步':'沒有可重做的步驟');return;
          }
          historyIndex=next;
          void restorePixelHistory(historyStack[next],previous);
        };
      }
      const layerChanged=event=>{
        if(restoringHistory)return;
        if(event.target)event.target.objectCaching=false;
        mark();
        if(event.target?.pixelExtractionMask)rebuildBackground();
      };
      canvas.on('object:added',layerChanged);
      canvas.on('object:removed',event=>{
        if(!restoringHistory&&event.target?.pixelExtractionBounds)lastRemoved=event.target;
        layerChanged(event);
      });
      canvas.on('object:modified',mark);
      canvas.on('mouse:down',event=>{
        if(busy||event.target)return;
        const point=canvas.getPointer(event.e);
        if(contour){
          if(contour.length>=256){status('已達 256 點，請完成圈選或退回一點');return;}
          contour.push([point.x,point.y]);canvas.requestRenderAll();status('圈選已標記 '+contour.length+' 點');return;
        }
        if(manualSelecting){
          if(!firstCorner){firstCorner=point;status('已記錄第一個角落，請點第二個角落。');return;}
          const rectangle=[firstCorner.x,firstCorner.y,point.x,point.y];
          manualSelecting=false;firstCorner=null;updateSelectionMode();void extractAt(point,rectangle);return;
        }
        if(!selecting)return;
        selecting=false;updateSelectionMode();void extractAt(point);
      });
      canvas.on('after:render',({ctx})=>{
        canvas.backgroundColor='transparent';
        if(!contour?.length||ctx?.canvas!==canvas.lowerCanvasEl)return;
        ctx.save();ctx.transform(...canvas.viewportTransform);ctx.strokeStyle='#0671ba';ctx.fillStyle='#0671ba';
        ctx.beginPath();contour.forEach(([x,y],i)=>i?ctx.lineTo(x,y):ctx.moveTo(x,y));ctx.closePath();ctx.stroke();
        for(const [x,y] of contour)ctx.fillRect(x-2,y-2,4,4);ctx.restore();
      });
      window.BenfuwanEditorAccess?.fitCanvas?.();canvas.renderAll();status('正在編輯 V'+work.version+(recovered?' · 已復原此裝置的未儲存草稿。':''));

    }catch(e){navigate('page-editor');status(e.message);document.getElementById('pixel-save').disabled=true;}
  }
  window.addEventListener('pagehide',event=>{
    if(event.persisted)return;
    for(const [url] of localImages)URL.revokeObjectURL(url);
    localImages.clear();lastRemoved=backgroundState=null;
    if(canvas){
      canvas.backgroundImage=null;
      canvas.dispose();
      canvas=null;
    }
    if(previewBitmap)previewBitmap.width=previewBitmap.height=0;
    if(backdropBitmap)backdropBitmap.width=backdropBitmap.height=0;
    previewBitmap=previewBackground=originalPreview=originalBackground=null;
    backdropBitmap=null;
  });
  if(document.readyState==='loading')document.addEventListener('DOMContentLoaded',boot,{once:true});else boot();
})();
