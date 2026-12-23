'use strict';

/**
 * Reusable Slideshow FX Engine (Size-Aware 3-State Ken Burns + Seamless Auto Cross-Fade).
 * Shared between Room 2D and MediaServe.
 *
 * Usage:
 *   const fx = window.createSlideshowFX({
 *     frameEl,                    // container element holding the active <img>
 *     storageKey: 'app.kenBurns.v1',
 *     xfadeClass: 'r2d-photo-xfade',
 *     getDurationSec: () => slideSec,
 *     isSlideshowActive: () => mode === 'slideshow',
 *     isZoomed: () => zoomScale > 1.001,
 *     getActiveImg: () => imgCur,
 *     onToast: (msg) => showToast(msg),
 *   });
 */
(function (global) {
  if (global.createSlideshowFX) return;

  function createSlideshowFX(options) {
    const cfg = Object.assign(
      {
        frameEl: null,
        storageKey: 'slideshow.kenBurns.v1',
        xfadeClass: 'slideshow-xfade',
        xfadeBg: '#0d0c0b',
        xfadeMs: 420,
        getDurationSec: () => 5,
        isSlideshowActive: () => false,
        isZoomed: () => false,
        getActiveImg: () => null,
        onToast: null,
      },
      options || {}
    );

    let kbMode = 'off'; // 'off' | 'kb' | 'kb+'
    try {
      const saved = localStorage.getItem(cfg.storageKey);
      if (saved === 'kb+' || saved === 'kb') kbMode = saved;
      else if (saved === '1') kbMode = 'kb';
    } catch {}

    function clearKenBurns(im) {
      if (!im) return;
      im._kbSeq = (im._kbSeq || 0) + 1;
      im.style.transition = '';
      im.style.transformOrigin = '';
      im.style.willChange = '';
      if (!cfg.isZoomed()) im.style.transform = '';
    }

    function startKenBurns(im, preloadedDims) {
      if (!im || kbMode === 'off' || !cfg.isSlideshowActive() || cfg.isZoomed()) {
        clearKenBurns(im);
        return;
      }
      const seq = (im._kbSeq || 0) + 1;
      im._kbSeq = seq;
      const run = () => {
        if (!im || im._kbSeq !== seq || kbMode === 'off' || !cfg.isSlideshowActive() || im !== cfg.getActiveImg() || cfg.isZoomed()) return;
        const nw = im.naturalWidth || (preloadedDims && preloadedDims.naturalWidth) || 800;
        const nh = im.naturalHeight || (preloadedDims && preloadedDims.naturalHeight) || 600;
        const fw = (cfg.frameEl && cfg.frameEl.clientWidth) || window.innerWidth || 1000;
        const fh = (cfg.frameEl && cfg.frameEl.clientHeight) || window.innerHeight || 700;
        const imgAspect = nw / Math.max(1, nh);
        const stageAspect = fw / Math.max(1, fh);
        const isSmall = nw < 440 && nh < 440;
        const isWide = kbMode === 'kb+';

        // Zoom range: gentle for KB, wide cinematic zoom + sweep for KB+
        const minZ = isWide ? (isSmall ? 1.06 : 1.12) : 1.02;
        const maxZ = isWide ? (isSmall ? 1.28 : 1.58) : (isSmall ? 1.08 : 1.18);
        const zoomIn = Math.random() < 0.6;
        const deltaZ = isWide
          ? (isSmall ? (0.12 + Math.random() * 0.08) : (0.22 + Math.random() * 0.16))
          : (isSmall ? (0.04 + Math.random() * 0.03) : (0.06 + Math.random() * 0.08));
        const s0 = zoomIn
          ? (minZ + Math.random() * (isWide ? 0.1 : 0.04))
          : Math.min(maxZ, minZ + deltaZ + Math.random() * (isWide ? 0.12 : 0.05));
        const s1 = zoomIn ? Math.min(maxZ, s0 + deltaZ) : Math.max(minZ, s0 - deltaZ);

        let rw, rh;
        if (imgAspect > stageAspect) { rw = fw; rh = fw / imgAspect; }
        else { rh = fh; rw = fh * imgAspect; }

        // Weight focal trajectory toward the top and upper-middle; KB+ sweeps wider
        const pickFocus = () => {
          const fx = isWide
            ? (0.16 + Math.random() * 0.68)
            : (imgAspect >= stageAspect ? (0.24 + Math.random() * 0.52) : (0.34 + Math.random() * 0.32));
          const rTop = (Math.random() + Math.random()) * 0.5;
          const fy = isWide ? (0.14 + rTop * 0.44) : (0.16 + rTop * 0.38);
          return {fx, fy};
        };
        const f0 = pickFocus();
        let f1 = pickFocus();
        if (isWide && Math.hypot(f1.fx - f0.fx, f1.fy - f0.fy) < 0.22) {
          f1 = {
            fx: f0.fx < 0.5 ? Math.min(0.84, f0.fx + 0.3 + Math.random() * 0.15) : Math.max(0.16, f0.fx - 0.3 - Math.random() * 0.15),
            fy: f0.fy < 0.34 ? Math.min(0.56, f0.fy + 0.16) : Math.max(0.14, f0.fy - 0.16),
          };
        }
        const panFactorX = isWide ? 0.72 : 0.48;
        const panFactorY = isWide ? 0.72 : 0.52;
        const maxPanX0 = Math.max(isWide ? 18 : 8, rw * (s0 - 1) * panFactorX);
        const maxPanY0 = Math.max(isWide ? 18 : 10, rh * (s0 - 1) * panFactorY);
        const maxPanX1 = Math.max(isWide ? 18 : 8, rw * (s1 - 1) * panFactorX);
        const maxPanY1 = Math.max(isWide ? 18 : 10, rh * (s1 - 1) * panFactorY);

        const dx0 = (0.5 - f0.fx) * 2 * maxPanX0;
        const dy0 = (0.5 - f0.fy) * 2 * maxPanY0;
        const dx1 = (0.5 - f1.fx) * 2 * maxPanX1;
        const dy1 = (0.5 - f1.fy) * 2 * maxPanY1;

        im.style.willChange = 'transform';
        im.style.transition = 'none';
        im.style.transformOrigin = 'center center';
        im.style.transform = `translate3d(${dx0.toFixed(1)}px, ${dy0.toFixed(1)}px, 0) scale(${s0.toFixed(4)})`;
        void im.offsetWidth;
        const dur = Math.max(2, (Number(cfg.getDurationSec()) || 5) + 1.8);
        im.style.transition = `transform ${dur.toFixed(2)}s linear`;
        im.style.transform = `translate3d(${dx1.toFixed(1)}px, ${dy1.toFixed(1)}px, 0) scale(${s1.toFixed(4)})`;
      };
      const hasDims = (im.complete && im.naturalWidth > 0)
        || (preloadedDims && preloadedDims.naturalWidth > 0 && preloadedDims.naturalHeight > 0);
      if (hasDims) run();
      else im.addEventListener('load', run, {once: true});
    }

    function syncButton(btn) {
      if (!btn) return;
      btn.setAttribute('aria-pressed', String(kbMode !== 'off'));
      btn.textContent = kbMode === 'kb+' ? 'KB+' : 'KB';
      btn.title =
        kbMode === 'kb+'
          ? 'Ken Burns+: Wide zoom & pan (K)'
          : kbMode === 'kb'
            ? 'Ken Burns: Gentle motion (K)'
            : 'Ken Burns: Off (K)';
    }

    function cycleMode(btn) {
      kbMode = kbMode === 'off' ? 'kb' : (kbMode === 'kb' ? 'kb+' : 'off');
      try { localStorage.setItem(cfg.storageKey, kbMode); } catch {}
      syncButton(btn);
      const im = cfg.getActiveImg();
      if (kbMode !== 'off' && cfg.isSlideshowActive()) startKenBurns(im);
      else clearKenBurns(im);
      if (typeof cfg.onToast === 'function') {
        cfg.onToast(kbMode === 'kb+' ? 'Ken Burns+ · Wide' : (kbMode === 'kb' ? 'Ken Burns · On' : 'Ken Burns · Off'));
      }
      return kbMode;
    }

    function crossfade(outgoingImg, onSwap) {
      const frame = cfg.frameEl;
      if (!frame) { onSwap(); return; }
      const oldLayer = frame.querySelector('.' + cfg.xfadeClass);
      if (oldLayer) oldLayer.remove();
      // On iOS/iPadOS/touch devices or very large images, avoid cloning a second full-res
      // GPU-composited <img> layer (which causes iOS WebKit Jetsam OOM crashes during
      // Ken Burns transitions); instead do a lightweight zero-extra-texture opacity fade-in.
      const isTouch = typeof window !== 'undefined' && (
        /iPad|iPhone|iPod/.test(navigator.userAgent || '')
        || (navigator.platform === 'MacIntel' && navigator.maxTouchPoints > 1)
        || (window.matchMedia && window.matchMedia('(pointer: coarse)').matches)
      );
      const pxCount = outgoingImg ? ((outgoingImg.naturalWidth || 0) * (outgoingImg.naturalHeight || 0)) : 0;
      if (isTouch || pxCount > 6000000) {
        const target = cfg.getActiveImg();
        if (target) {
          if (target._xfadeTimer) { clearTimeout(target._xfadeTimer); target._xfadeTimer = null; }
          target.style.transition = 'none';
          target.style.opacity = '0.15';
        }
        onSwap();
        const incoming = cfg.getActiveImg();
        if (incoming) {
          const prevTrans = incoming.style.transition;
          if (!prevTrans || prevTrans === 'none') {
            incoming.style.opacity = '0.15';
            void incoming.offsetWidth;
          }
          const fadeMs = Math.min(300, cfg.xfadeMs);
          incoming.style.transition = (prevTrans && prevTrans !== 'none' ? prevTrans + ', ' : '') + `opacity ${fadeMs}ms ease-out`;
          incoming.style.opacity = '1';
          incoming._xfadeTimer = setTimeout(() => {
            incoming._xfadeTimer = null;
            if (incoming) incoming.style.opacity = '';
          }, fadeMs + 60);
        }
        return;
      }
      if (outgoingImg && outgoingImg.src && !outgoingImg.hidden) {
        const layer = document.createElement('div');
        layer.className = cfg.xfadeClass;
        layer.style.cssText =
          `position:absolute;inset:0;z-index:2;display:flex;align-items:center;justify-content:center;pointer-events:none;background:${cfg.xfadeBg};opacity:1;transition:opacity ${cfg.xfadeMs}ms ease-in-out;`;
        const clone = document.createElement('img');
        clone.src = outgoingImg.currentSrc || outgoingImg.src;
        clone.alt = '';
        clone.style.cssText = 'max-width:100%;max-height:100%;object-fit:contain;transform-origin:center center;';
        clone.style.transform = window.getComputedStyle(outgoingImg).transform || '';
        layer.append(clone);
        frame.append(layer);
        onSwap();
        requestAnimationFrame(() => {
          requestAnimationFrame(() => { layer.style.opacity = '0'; });
        });
        setTimeout(() => {
          clone.removeAttribute('src');
          layer.remove();
        }, cfg.xfadeMs + 70);
      } else {
        onSwap();
      }
    }

    return {
      getMode: () => kbMode,
      isActive: () => kbMode !== 'off',
      labelSuffix: () => (kbMode === 'kb+' ? ' · KB+' : (kbMode === 'kb' ? ' · KB' : '')),
      syncButton,
      cycleMode,
      startKenBurns,
      clearKenBurns,
      crossfade,
    };
  }

  global.createSlideshowFX = createSlideshowFX;
})(window);
