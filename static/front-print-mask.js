/* 本福丸：共用打印蒙版、透明鏡頭孔及公制輸出。載入於其他前台修補程式之後。 */
(function () {
  'use strict';

  const PIXELS_PER_MM = 20; // 508 DPI；與 1:1 素材的 20 px/mm 相同。
  const states = new WeakMap();
  const overlayStates = new WeakMap();
  let previewBusy = false;

  function previewDpr() {
    return Math.max(1, Math.min(Number(window.devicePixelRatio) || 1, 3));
  }

  function backingSize(logicalSize, pixelRatio) {
    return Math.max(1, Math.round(Number(logicalSize) * pixelRatio));
  }

  function safeAssetUrl(url) {
    url = String(url || '').trim();
    if (!url || url.startsWith('data:') || url.startsWith('blob:') || url.startsWith('/')) return url;
    try {
      const u = new URL(url, location.href);
      if (u.origin === location.origin) return u.href;
    } catch (e) {}
    return '/api/public/asset_proxy?url=' + encodeURIComponent(url);
  }

  function loadImage(url, message) {
    return new Promise((resolve, reject) => {
      const img = new Image();
      const timer = setTimeout(() => finish(new Error(message)), 15000);
      function finish(error) {
        clearTimeout(timer);
        img.onload = img.onerror = null;
        if (error) reject(error);
        else resolve(img);
      }
      img.onload = () => finish(img.naturalWidth && img.naturalHeight ? null : new Error(message));
      img.onerror = () => finish(new Error(message));
      img.src = safeAssetUrl(url);
    });
  }

  function makeCanvas(width, height) {
    const el = document.createElement('canvas');
    el.width = width;
    el.height = height;
    return el;
  }

  function normalizeAlphaImage(img, requireTransparency, message) {
    const sourceWidth = img.naturalWidth || img.width;
    const sourceHeight = img.naturalHeight || img.height;
    if (!(sourceWidth > 0 && sourceHeight > 0)) throw new Error(message);
    const source = makeCanvas(sourceWidth, sourceHeight);
    const g = source.getContext('2d', { willReadFrequently: true });
    g.drawImage(img, 0, 0, sourceWidth, sourceHeight);
    const pixels = g.getImageData(0, 0, sourceWidth, sourceHeight).data;
    let left = sourceWidth, top = sourceHeight, right = -1, bottom = -1, transparent = false;
    for (let y = 0; y < sourceHeight; y++) {
      for (let x = 0; x < sourceWidth; x++) {
        const alpha = pixels[(y * sourceWidth + x) * 4 + 3];
        if (alpha > 0) {
          if (x < left) left = x;
          if (x > right) right = x;
          if (y < top) top = y;
          if (y > bottom) bottom = y;
        } else {
          transparent = true;
        }
      }
    }
    if (right < left || bottom < top || (requireTransparency && !transparent)) throw new Error(message);
    const width = right - left + 1, height = bottom - top + 1;
    const normalized = makeCanvas(width, height);
    const ng = normalized.getContext('2d');
    ng.drawImage(source, left, top, width, height, 0, 0, width, height);
    source.width = source.height = 1;
    return {
      canvas: normalized,
      bounds: { left, top, right, bottom, width, height },
      sourceWidth,
      sourceHeight
    };
  }

  function normalizeMaskImage(img) {
    return normalizeAlphaImage(img, true, '這個型號的可印範圍尚未設定完成，請聯絡店家。');
  }

  function resampleMask(mask, width, height) {
    const source = mask && mask.canvas ? mask.canvas : mask;
    if (!source || !(width > 0 && height > 0)) throw new Error('可印範圍尺寸無效。');
    const output = makeCanvas(width, height);
    const g = output.getContext('2d');
    g.imageSmoothingEnabled = true;
    g.imageSmoothingQuality = 'high';
    g.drawImage(source, 0, 0, source.width, source.height, 0, 0, width, height);
    return output;
  }

  async function renderProductionMask(url, width, height) {
    const source = await loadImage(url, '可印範圍讀取失敗');
    const mask = normalizeMaskImage(source);
    const output = resampleMask(mask, width, height);
    try { return output.toDataURL('image/png'); }
    finally { output.width = output.height = mask.canvas.width = mask.canvas.height = 1; }
  }

  const usesRegisteredFilm = frame => !!frame && frame.version !== 'physical-film-edge-v1';

  function ensureClip(target, url, retry = false, frame = null) {
    const key = [url, target.width, target.height, JSON.stringify(frame?.sources?.preview)].join('|');
    let state = states.get(target);
    if (state && state.key === key && !(retry && state.error)) {
      target.clipPath = state.clip;
      target.requestRenderAll();
      return state.ready;
    }
    const empty = new fabric.Rect({ width: 0, height: 0, strokeWidth: 0, excludeFromExport: true });
    state = { key, clip: empty, image: null, error: null };
    states.set(target, state);
    target.clipPath = empty;
    target.requestRenderAll();
    state.ready = (async () => {
      try {
        if (!url) throw new Error('這個型號尚未設定可印範圍，請選擇其他型號或聯絡店家。');
        const img = await loadImage(url, '可印範圍讀取失敗，請稍後重新預覽。');
        if (canvas !== target || states.get(target) !== state) throw new Error('型號已切換，請重新預覽。');
        state.image = img;
        if (usesRegisteredFilm(frame)) {
          state.guide = makeCanvas(1200, Math.round(1200 * frame.height / frame.width));
          drawRegisteredMask(state.guide.getContext('2d'), img, frame, true);
        } else {
          state.mask = normalizeMaskImage(img);
          state.guide = img;
        }
        // Print mask 與 preview overlay 各自以完整 source frame scale-to-fill
        // 到同一 editor canvas；兩張素材不必有相同的 raster resolution。
        // normalized mask 僅保留給既有 production PNG 輸出，不回頭改寫前台座標。
        state.clip = editorClip(target, state.guide);
        target.clipPath = state.clip;
        target.requestRenderAll();
        return state;
      } catch (error) {
        state.error = error;
        throw error;
      }
    })();
    return state.ready;
  }

  window.applyCaseBoundaryClip = function () {
    if (typeof canvas === 'undefined' || !canvas) return;
    const target = canvas, context = ctx;
    const overlayUrl = context.maskUrl || '';
    const maskUrl = usesRegisteredFilm(context.filmFrame) ? overlayUrl : context.printLineUrl || '';
    const overlay = document.getElementById('phone-mask');
    const editorGuide = document.getElementById('print-area-guide');
    if (editorGuide) editorGuide.style.display = 'none';
    queueMicrotask(() => {
      if (canvas === target && ctx === context && overlay) {
        overlay.removeAttribute('src');
        overlay.style.display = 'none';
      }
    });
    ensureClip(target, maskUrl, false, context.filmFrame).then(async state => {
      if (canvas !== target || ctx !== context) return;
      applyEditorGuide(target, state.guide);
      if (usesRegisteredFilm(context.filmFrame)) return;
      return [state, await ensurePreviewOverlay(target, overlayUrl)];
    }).then(result => {
      if (!result) return;
      const [, overlayState] = result;
      if (canvas !== target || ctx !== context || context.printLineUrl !== maskUrl || context.maskUrl !== overlayUrl) return;
      if (!overlay) return;
      showEditorOverlay(overlayState.dataUrl);
      refreshFilmDisplay(target);
    }).catch(error => {
      if (canvas === target && typeof toast === 'function') toast(/[\u3400-\u9fff]/.test(error.message) ? error.message : '可印範圍無法讀取，請聯絡店家。');
    });
  };

  function withMetricScale(dataUrl) {
    const binary = atob(dataUrl.split(',')[1]);
    const input = Uint8Array.from(binary, char => char.charCodeAt(0));
    const chunk = new Uint8Array(21);
    const view = new DataView(chunk.buffer);
    view.setUint32(0, 9);
    chunk.set([112, 72, 89, 115], 4);
    view.setUint32(8, PIXELS_PER_MM * 1000);
    view.setUint32(12, PIXELS_PER_MM * 1000);
    chunk[16] = 1;
    let crc = 0xffffffff;
    for (const byte of chunk.subarray(4, 17)) {
      crc ^= byte;
      for (let bit = 0; bit < 8; bit++) crc = (crc >>> 1) ^ (crc & 1 ? 0xedb88320 : 0);
    }
    view.setUint32(17, (crc ^ 0xffffffff) >>> 0);
    const parts = [input.subarray(0, 33), chunk];
    const sourceView = new DataView(input.buffer);
    for (let pos = 33; pos < input.length;) {
      const end = pos + sourceView.getUint32(pos) + 12;
      if (!(input[pos + 4] === 112 && input[pos + 5] === 72 && input[pos + 6] === 89 && input[pos + 7] === 115)) parts.push(input.subarray(pos, end));
      pos = end;
    }
    const out = new Uint8Array(parts.reduce((sum, part) => sum + part.length, 0));
    let offset = 0;
    for (const part of parts) { out.set(part, offset); offset += part.length; }
    const strings = [];
    for (let pos = 0; pos < out.length; pos += 32768) strings.push(String.fromCharCode(...out.subarray(pos, pos + 32768)));
    return 'data:image/png;base64,' + btoa(strings.join(''));
  }

  function renderPrint(target, mask, width, height) {
    const hidden = target.getObjects().filter(o => ['guide', 'slot-guide'].includes(o.role));
    const visibility = hidden.map(o => o.visible);
    const originalClip = target.clipPath;
    let source;
    try {
      hidden.forEach(o => { o.visible = false; });
      target.clipPath = null;
      source = target.toCanvasElement(Math.max(width / target.width, height / target.height));
    } finally {
      target.clipPath = originalClip;
      hidden.forEach((o, i) => { o.visible = visibility[i]; });
      target.renderAll();
    }
    const output = makeCanvas(width, height);
    const g = output.getContext('2d');
    g.imageSmoothingEnabled = true;
    g.imageSmoothingQuality = 'high';
    // normalized print mask 已依 alpha bounds 裁切；artwork 必須套用同一個
    // source-frame crop，兩者才能在最終生產畫布維持完全相同的座標系。
    const crop = productionCropForMask(mask, target.width, target.height);
    const sourceScaleX = source.width / target.width;
    const sourceScaleY = source.height / target.height;
    g.drawImage(
      source,
      crop.left * sourceScaleX,
      crop.top * sourceScaleY,
      crop.width * sourceScaleX,
      crop.height * sourceScaleY,
      0, 0, width, height
    );
    const maskLayer = resampleMask(mask, width, height);
    g.globalCompositeOperation = 'destination-in';
    g.drawImage(maskLayer, 0, 0);
    g.globalCompositeOperation = 'source-over';
    source.width = source.height = 1;
    maskLayer.width = maskLayer.height = 1;
    return output;
  }

  function edgeBleedPixels(art, shape, w, h, radius) {
    // 4-connected outside only. Enclosed transparent holes are not eligible.
    const outside = new Uint8Array(w * h), queue = new Int32Array(w * h);
    let head = 0, tail = 0;
    function enqueue(i) {
      if (!outside[i] && shape[4 * i + 3] < 128) {
        outside[i] = 1;
        queue[tail++] = i;
      }
    }
    for (let x=0;x<w;x++) { enqueue(x); enqueue((h-1)*w+x); }
    for (let y=1;y<h-1;y++) { enqueue(y*w); enqueue(y*w+w-1); }
    while (head<tail) {
      const i=queue[head++],x=i%w;
      if(x)enqueue(i-1);
      if(x+1<w)enqueue(i+1);
      if(i>=w)enqueue(i-w);
      if(i+w<w*h)enqueue(i+w);
    }
    // For each row, precompute the nearest solid exterior-edge pixel.
    const rows=new Int32Array(w*h).fill(-1);
    for(let y=0;y<h;y++){
      let near=-1;
      for(let x=0;x<w;x++){
        const i=y*w+x;
        if (shape[4*i+3]>=128 && ((x&&outside[i-1]) || (x+1<w&&outside[i+1]) ||
          (y&&outside[i-w]) || (y+1<h&&outside[i+w]))) near=x;
        rows[i]=near;
      }
      near=-1;
      for(let x=w-1;x>=0;x--){
        const i=y*w+x;
        if(rows[i]===x)near=x;
        if(near>=0&&(rows[i]<0 || near-x<x-rows[i]))rows[i]=near;
      }
    }
    // Round the physical offset up to the 720-DPI pixel grid (less than one
    // pixel of quantization); keep the task envelope at the exact mm value.
    const rasterRadius=Math.ceil(radius);
    const extent=rasterRadius, limit=(rasterRadius+.5)**2;
    for(let k=0;k<tail;k++){
      const i=queue[k], x=i%w, y=(i-x)/w, dst=i*4;
      if(art[dst+3])continue; // Never modify an original rendered pixel.
      let best=limit, source=-1;
      for(let j=Math.max(0,y-extent);j<=Math.min(h-1,y+extent);j++){
        const dy=(j-y)**2;
        if(dy>=best)continue;
        const nearest=rows[j*w+x];
        if(nearest<0)continue;
        const distance=dy+(nearest-x)**2;
        if(distance<best){best=distance;source=4*(j*w+nearest);}
      }
      if(source<0 || !art[source+3])continue; // Intentional transparency is not filled.
      art[dst]=art[source];art[dst+1]=art[source+1];art[dst+2]=art[source+2];
      art[dst+3]=Math.round(art[source+3]*Math.min(1,rasterRadius+.5-Math.sqrt(best)));
    }
  }

  function renderEdgeBleed(target, mask, width, height, frame) {
    const pxPerMm=720/25.4;
    const w=Math.round(frame.width*pxPerMm),h=Math.round(frame.height*pxPerMm);
    const radius=frame.bleed*pxPerMm;
    // Align the already rendered artwork without scaling it for the larger task.
    const left=Math.ceil((width-w)/2), top=Math.ceil((height-h)/2);
    if(!(radius>0&&radius<=pxPerMm&&left>=0&&top>=0&&width*height<=4000000))
      throw new Error('底膜出血範圍無效');
    const nominal=renderPrint(target,mask,w,h), output=makeCanvas(width,height);
    let silhouette, contour;
    try {
      silhouette=resampleMask(mask,w,h);contour=makeCanvas(width,height);
      const g=output.getContext('2d',{willReadFrequently:true}), cg=contour.getContext('2d',{willReadFrequently:true});
      g.drawImage(nominal,left,top);
      cg.drawImage(silhouette,left,top);
      const art=g.getImageData(0,0,width,height);
      edgeBleedPixels(art.data,cg.getImageData(0,0,width,height).data,width,height,radius);
      g.putImageData(art,0,0);
      return output;
    }catch(error){output.width=output.height=1;throw error;}
    finally{
      nominal.width=nominal.height=1;
      if(silhouette)silhouette.width=silhouette.height=1;
      if(contour)contour.width=contour.height=1;
    }
  }

  function drawRegisteredMask(g, mask, frame, preview) {
    const page = frame.sources?.[preview ? 'preview' : 'production'];
    if (!page || page.pixels[0] !== mask.naturalWidth || page.pixels[1] !== mask.naturalHeight)
      throw new Error('底膜來源頁面尺寸已變更，請重新核對來源定位。');
    const bleed = preview ? 0 : frame.bleed;
    const xScale = g.canvas.width / (frame.width + 2 * bleed);
    const yScale = g.canvas.height / (frame.height + 2 * bleed);
    g.imageSmoothingEnabled = true;
    g.imageSmoothingQuality = 'high';
    g.drawImage(mask, (bleed - page.x) * xScale, (bleed - page.y) * yScale, page.width * xScale, page.height * yScale);
  }

  function renderPhysicalFilm(target, mask, width, height, frame, preview = false) {
    const bleed = preview ? 0 : frame.bleed;
    const pxPerMmX = width / (frame.width + 2 * bleed);
    const pxPerMmY = height / (frame.height + 2 * bleed);
    // The designer's origin is the top-left of the nominal substrate.
    // Adding an envelope only translates that origin into the padded raster.
    const transform = [
      pxPerMmX * frame.width / target.width, 0, 0,
      pxPerMmY * frame.height / target.height, pxPerMmX * bleed, pxPerMmY * bleed
    ];
    const output = makeCanvas(width, height);
    const g = output.getContext('2d');
    const previous = {
      width: target.width, height: target.height, viewportTransform: target.viewportTransform,
      clipPath: target.clipPath, interactive: target.interactive, enableRetinaScaling: target.enableRetinaScaling,
      contextTop: target.contextTop
    };
    try {
      Object.assign(target, {
        width, height, viewportTransform: transform, clipPath: null, interactive: false,
        enableRetinaScaling: false, contextTop: null
      });
      target.renderCanvas(g, target.getObjects().filter(o => !['guide', 'slot-guide'].includes(o.role)));
    } finally {
      Object.assign(target, previous);
      target.calcViewportBoundaries();
      target.requestRenderAll();
    }
    if (preview) {
      g.globalCompositeOperation = 'destination-over';
      g.fillStyle = '#f8f8f8';
      g.fillRect(0, 0, width, height);
    }
    try {
      g.globalCompositeOperation = 'destination-in';
      drawRegisteredMask(g, mask, frame, preview);
      g.globalCompositeOperation = 'source-over';
    } catch (error) {
      output.width = output.height = 1;
      throw error;
    }
    return output;
  }

  function productionCropForMask(mask, editorWidth, editorHeight) {
    const bounds = mask && mask.bounds;
    const sourceWidth = Number(mask && mask.sourceWidth);
    const sourceHeight = Number(mask && mask.sourceHeight);
    const targetWidth = Number(editorWidth);
    const targetHeight = Number(editorHeight);
    if (!bounds || !(sourceWidth > 0 && sourceHeight > 0 && targetWidth > 0 && targetHeight > 0)) {
      throw new Error('可印範圍裁切資料無效。');
    }
    const left = Number(bounds.left), top = Number(bounds.top);
    const width = Number(bounds.width), height = Number(bounds.height);
    if (!(left >= 0 && top >= 0 && width > 0 && height > 0) || left + width > sourceWidth || top + height > sourceHeight) {
      throw new Error('可印範圍裁切資料無效。');
    }
    return {
      left: left / sourceWidth * targetWidth,
      top: top / sourceHeight * targetHeight,
      width: width / sourceWidth * targetWidth,
      height: height / sourceHeight * targetHeight
    };
  }

  function mapOverlayToPrintFrame(img, targetWidth, targetHeight, pixelRatio = previewDpr()) {
    const sourceWidth = img.naturalWidth || img.width;
    const sourceHeight = img.naturalHeight || img.height;
    const width = Math.round(Number(targetWidth));
    const height = Math.round(Number(targetHeight));
    if (!(sourceWidth > 0 && sourceHeight > 0 && width > 0 && height > 0)) return null;
    const dpr = Math.max(1, Math.min(Number(pixelRatio) || 1, 3));
    const mapped = makeCanvas(backingSize(width, dpr), backingSize(height, dpr));
    const g = mapped.getContext('2d', { willReadFrequently: true });
    g.imageSmoothingEnabled = true;
    g.imageSmoothingQuality = 'high';
    g.drawImage(img, 0, 0, mapped.width, mapped.height);
    const pixels = g.getImageData(0, 0, mapped.width, mapped.height).data;
    let visible = false;
    for (let i = 3; i < pixels.length; i += 4) {
      if (pixels[i] > 0) { visible = true; break; }
    }
    if (!visible) return null;
    return { canvas: mapped, frame: { left: 0, top: 0, width, height }, sourceWidth, sourceHeight, pixelRatio: dpr };
  }

  function renderEditorGuide(mask, width, height, pixelRatio = previewDpr(), displayScale = 1) {
    const logicalWidth = displayScale === 1 ? Math.round(Number(width)) : Number(width);
    const logicalHeight = displayScale === 1 ? Math.round(Number(height)) : Number(height);
    const dpr = Math.max(1, Math.min(Number(pixelRatio) || 1, 3)) * displayScale;
    const backingWidth = backingSize(logicalWidth, dpr), backingHeight = backingSize(logicalHeight, dpr);
    const layer = resampleMask(mask, backingWidth, backingHeight);
    const g = layer.getContext('2d', { willReadFrequently: true });
    g.imageSmoothingEnabled = true;
    g.imageSmoothingQuality = 'high';
    const source = g.getImageData(0, 0, backingWidth, backingHeight);
    const output = g.createImageData(backingWidth, backingHeight);
    const edgeRadius = Math.max(1, Math.round(dpr)), dashSize = Math.max(1, Math.round(5 * dpr));
    const inside = (x, y) => x >= 0 && y >= 0 && x < backingWidth && y < backingHeight && source.data[(y * backingWidth + x) * 4 + 3] > 24;
    for (let y = 0; y < backingHeight; y++) {
      for (let x = 0; x < backingWidth; x++) {
        if (!inside(x, y)) continue;
        const offset = (y * backingWidth + x) * 4;
        const edge = !inside(x - edgeRadius, y) || !inside(x + edgeRadius, y) || !inside(x, y - edgeRadius) || !inside(x, y + edgeRadius);
        if (edge && (Math.floor((x + y) / dashSize) % 2 === 0)) {
          output.data.set([255, 111, 154, 220], offset);
        } else {
          output.data.set([255, 255, 255, 190], offset);
        }
      }
    }
    g.putImageData(output, 0, 0);
    return layer;
  }

  function productFrameStyle(frame) {
    return frame ? {left:`${-frame.left/frame.width*100}%`,top:`${-frame.top/frame.height*100}%`,
      right:'auto',bottom:'auto',width:`${100/frame.width}%`,height:`${100/frame.height}%`}
      : {left:'0',top:'0',right:'0',bottom:'0',width:'100%',height:'100%'};
  }

  function editorClip(target, mask, frame) {
    const width = target.width / (frame?.width || 1), height = target.height / (frame?.height || 1);
    return new fabric.Image(mask, {
      left: -(frame?.left || 0)*width, top: -(frame?.top || 0)*height,
      originX:'left', originY:'top', scaleX:width/(mask.naturalWidth || mask.width), scaleY:height/(mask.naturalHeight || mask.height),
      absolutePositioned:true, selectable:false, evented:false, excludeFromExport:true
    });
  }

  function showEditorOverlay(src, frame, alt) {
    const overlay = document.getElementById('phone-mask');
    if (!overlay) return;
    if (overlay.getAttribute('src') !== src) overlay.src = src;
    overlay.alt = alt || '';
    Object.assign(overlay.style, productFrameStyle(frame), {display:src?'block':'none'});
  }

  function applyEditorGuide(target, mask, frame) {
    const shell = document.getElementById('canvas-shell');
    if (!shell) return;
    let guide = document.getElementById('print-area-guide');
    if (!guide) {
      guide = document.createElement('img');
      guide.id = 'print-area-guide';
      guide.alt = '';
      guide.setAttribute('aria-hidden', 'true');
      guide.style.cssText = 'position:absolute;inset:0;width:100%;height:100%;object-fit:fill;pointer-events:none;z-index:0';
      shell.prepend(guide);
    }
    const width = frame?.editorWidth || target.width, height = frame?.editorHeight || target.height;
    const scale = target.__bfFilmDisplayScale || 1;
    const key = [width, height, scale, previewDpr()].join('|');
    if (!target.__bfFilmRetina || guide.__bfMask !== mask || guide.__bfResolution !== key) {
      const bitmap = renderEditorGuide(mask, width, height, previewDpr(), scale);
      guide.src = bitmap.toDataURL('image/png');
      bitmap.width = bitmap.height = 1;
      guide.__bfMask = mask;
      guide.__bfResolution = key;
    }
    Object.assign(guide.style, productFrameStyle(frame));
    guide.style.display = 'block';
    target.wrapperEl.style.zIndex = '1';
    const oldGuide = document.getElementById('safe-guide');
    if (oldGuide) oldGuide.style.display = 'none';
  }

  function mountCroppedEditorFrame(target, mask, preview, frame, alt) {
    const shell=document.getElementById('canvas-shell');
    let backdrop=shell.querySelector('.bf-product-frame-background');
    if(!backdrop){
      backdrop=document.createElement('div');
      backdrop.className='canvas-shell bf-product-frame-background';
      backdrop.setAttribute('aria-hidden','true');
      shell.prepend(backdrop);
    }
    Object.assign(backdrop.style,productFrameStyle(frame),{position:'absolute',pointerEvents:'none'});
    shell.classList.add('bf-pixel-product-frame');
    target.__bfProductFrame=frame;
    const clip=editorClip(target,mask,frame);
    target.clipPath=clip;
    applyEditorGuide(target,mask,frame);
    showEditorOverlay(preview.src,frame,alt);
    return clip;
  }

  function refreshFilmDisplay(target) {
    if (!target.__bfFilmRetina || typeof canvas === 'undefined' || canvas !== target) return;
    const clip = states.get(target), preview = overlayStates.get(target);
    if (clip?.guide && !clip.error) applyEditorGuide(target, clip.guide);
    const overlay = document.getElementById('phone-mask');
    // The validated original full-frame PNG already has sufficient resolution.
    // Avoid enlarging its logical-canvas raster; preview/export keep their cache.
    if (overlay && preview?.overlay && preview.image && !preview.error) {
      showEditorOverlay(preview.image.src);
    }
  }

  function renderPreviewFallback(mask, width, height) {
    const fill = makeCanvas(width, height);
    const fg = fill.getContext('2d');
    fg.fillStyle = '#f8f8f8';
    fg.fillRect(0, 0, width, height);
    fg.globalCompositeOperation = 'destination-in';
    const maskLayer = resampleMask(mask, width, height);
    fg.drawImage(maskLayer, 0, 0);
    fg.globalCompositeOperation = 'source-over';
    maskLayer.width = maskLayer.height = 1;
    return fill;
  }

  function renderSourceFramePreview(target, mask, width, height) {
    const hidden = target.getObjects().filter(o => ['guide', 'slot-guide'].includes(o.role));
    const visibility = hidden.map(o => o.visible);
    const originalClip = target.clipPath;
    let source;
    try {
      hidden.forEach(o => { o.visible = false; });
      target.clipPath = null;
      source = target.toCanvasElement(Math.max(width / target.width, height / target.height));
    } finally {
      target.clipPath = originalClip;
      hidden.forEach((o, i) => { o.visible = visibility[i]; });
      target.renderAll();
    }
    const output = renderPreviewFallback(mask, width, height);
    const g = output.getContext('2d');
    g.drawImage(source, 0, 0, width, height);
    g.globalCompositeOperation = 'destination-in';
    const maskLayer = resampleMask(mask, width, height);
    g.drawImage(maskLayer, 0, 0);
    g.globalCompositeOperation = 'source-over';
    source.width = source.height = 1;
    maskLayer.width = maskLayer.height = 1;
    return output;
  }

  function renderProductPreview(target, mask, preview, overlay = null) {
    const scale = 1200 / Math.max(target.width, target.height);
    const width = Math.max(1, Math.round(target.width * scale));
    const height = Math.max(1, Math.round(target.height * scale));
    const mockup = renderSourceFramePreview(target, mask, width, height);
    const ownOverlay = !overlay && preview ? mapOverlayToPrintFrame(preview, width, height, 1) : null;
    const image = overlay?.canvas || ownOverlay?.canvas;
    if (image) mockup.getContext('2d').drawImage(image, 0, 0, width, height);
    if (ownOverlay) ownOverlay.canvas.width = ownOverlay.canvas.height = 1;
    return mockup;
  }

  function ensurePreviewOverlay(target, url, retry = false) {
    const dpr = previewDpr();
    const key = [url, target.width, target.height, dpr].join('|');
    let state = overlayStates.get(target);
    if (state && state.key === key && !(retry && state.error)) return state.ready;
    state = { key, image: null, overlay: null, dataUrl: '', error: null };
    overlayStates.set(target, state);
    state.ready = (async () => {
      try {
        if (!url) return state;
        const img = await loadImage(url, '手機殼預覽讀取失敗，請再試一次。');
        const overlay = mapOverlayToPrintFrame(img, target.width, target.height, dpr);
        if (canvas !== target || overlayStates.get(target) !== state) throw new Error('型號已切換，請重新預覽。');
        state.image = img;
        state.overlay = overlay;
        state.dataUrl = overlay ? overlay.canvas.toDataURL('image/png') : '';
        state.hiddenReason = overlay ? '' : '手機殼預覽圖片無效，已隱藏外框。';
        return state;
      } catch (error) {
        state.error = error;
        state.hiddenReason = '手機殼預覽無法可靠對齊，已隱藏外框。';
        if (canvas !== target || overlayStates.get(target) !== state) throw error;
        return state;
      }
    })();
    return state.ready;
  }

  window.BenfuwanPrintMask = Object.freeze({
    PIXELS_PER_MM,
    previewDpr,
    refreshFilmDisplay,
    loadImage,
    normalizeMaskImage,
    resampleMask,
    productionCropForMask,
    mapOverlayToPrintFrame,
    renderEditorGuide,
    renderPreviewFallback,
    renderSourceFramePreview,
    renderProductPreview,
    ensureClip,
    ensurePreviewOverlay,
    renderPrint,
    renderPhysicalFilm,
    renderEdgeBleed,
    usesRegisteredFilm,
    renderProductionMask,
    mountCroppedEditorFrame,
    pixelsForMm: mm => Math.round(Number(mm) * PIXELS_PER_MM)
  });

  window.openPreview = async function () {
    if (typeof canvas === 'undefined' || !canvas || previewBusy) return;
    previewBusy = true;
    const target = canvas, context = ctx;
    const maskUrl = context.printLineUrl || '', overlayUrl = context.maskUrl || '';
    context.printBase64 = context.mockupBase64 = null;
    setBusy(true, '正在產生高畫質預覽...');
    try {
      const state = await ensureClip(target, maskUrl, true);
      const overlayState = await ensurePreviewOverlay(target, overlayUrl, true);
      if (canvas !== target || ctx !== context || context.printLineUrl !== maskUrl || context.maskUrl !== overlayUrl) throw new Error('型號已切換，請重新預覽。');
      const width = Math.round(Number(context.printW) * PIXELS_PER_MM);
      const height = Math.round(Number(context.printH) * PIXELS_PER_MM);
      if (!(width > 0 && height > 0) || width * height > 16000000) throw new Error('手機殼尺寸設定有誤，請聯絡店家。');
      target.discardActiveObject();
      document.getElementById('object-bar')?.classList.remove('show');
      const print = renderPrint(target, state.mask, width, height);
      const printData = withMetricScale(print.toDataURL('image/png'));
      const mockup = renderProductPreview(target, state.image, null, overlayState.overlay);
      const mockupData = mockup.toDataURL('image/png');
      print.width = print.height = 1;
      mockup.width = mockup.height = 1;
      context.printBase64 = printData;
      context.mockupBase64 = mockupData;
      const oldOverlay = document.getElementById('preview-phone-mask');
      if (oldOverlay) oldOverlay.style.display = 'none';
      const checker = document.querySelector('.design-checker');
      if (checker) checker.style.aspectRatio = target.width + ' / ' + target.height;
      document.getElementById('preview-image').src = mockupData;
      document.getElementById('preview-title').textContent = [context.modelName, context.styleName, context.colorName].filter(Boolean).join('・');
      const info = document.querySelector('.preview-info p');
      if (info) info.textContent = overlayState.overlay
        ? '請確認照片、文字與貼紙的位置。鏡頭孔及不可印刷的位置不會印上圖案；手機殼外框供預覽參考。'
        : '請確認照片、文字與貼紙的位置。此型號暫時隱藏無法可靠對齊的手機殼外框；白色區域代表可印範圍，鏡頭孔不會印上圖案。';
      navigate('page-preview');
    } catch (error) {
      console.error('[PREVIEW]', error);
      const msg = error && error.name === 'SecurityError' ? '圖片安全載入失敗，請重新整理後再按一次完成。' : (/[\u3400-\u9fff]/.test(error.message||'') ? error.message : '預覽產生失敗，請再試一次。');
      toast(msg);
    } finally {
      previewBusy = false;
      setBusy(false);
    }
  };

  if (typeof canvas !== 'undefined' && canvas) window.applyCaseBoundaryClip();
})();
