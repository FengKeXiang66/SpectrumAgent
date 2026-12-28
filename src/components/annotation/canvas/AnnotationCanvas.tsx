import { Icon, Popup } from '../WorkbenchControls.tsx';
import { useEffect, useLayoutEffect, useMemo, useRef, useState } from 'react';
import type { Preview, SpectrumRegion } from '../../datasets/types.ts';
import { applyLut, boxRegion, makeLut, pointRegion, type InspectionMode, type LutParameters } from '../display/display.ts';
import type { EraseRun, Geometry, Label, Pixel, Png, ReviewPreview, Seed, SegmentsMap, Working } from '../types.ts';
import type { Tool } from '../shortcuts.ts';
import { candidateKey } from '../working.ts';
import { boxFromPoints, fitViewport, freehandGeometry, imagePoint, zoomAt, layoutViewport, type ViewLayout, type Viewport } from './viewport.ts';
import { blockAction, blockBadge, decodeSegments, hitTest, isBlockClick, overlayBounds, type DecodedSegments } from './segments.ts';
import type { PendingBlockEdit } from '../block-edits.ts';
import { polygonClick, polygonStartHit, POLYGON_VERTEX_RADIUS, type CanvasPosition } from './polygon.ts';
import { drawReviewFocus } from './reviewFocus.ts';
import { BrushStroke, paintSamples, type BandBrush } from './bandBrush.ts';
import { EraserStroke } from './eraser.ts';

export type PromptMode = 'point' | 'box' | 'doodle';
type Layer = 'base' | 'superpixels' | 'candidates' | 'confirmed';
type Frame = { layer: Layer; image: HTMLImageElement; png: Png; focusBounds?: ReviewPreview['focus_bounds'] };
type Props = {
  compact?:boolean; originalOnly?:boolean;
  shape: [number, number, number]; base: Preview | null; segmentation: Png | null; working: Working | null;
  segments: SegmentsMap | null; labels: Label[];
  manualStretch: boolean; lut: LutParameters;
  inspection: InspectionMode; onSpectrum(region: SpectrumRegion): void;
  selectedKey: string | null; tool: Tool; prompt: PromptMode; disabled: boolean; panHeld: boolean;
  brushPrompt: boolean;
  samMode?: boolean;
  onRegionClick?(point: [number, number], remove: boolean): void;
  candidatePick?: boolean; onCandidatePick?(point: [number, number]): void;
  candidateOverlay?: ReviewPreview | null;
  onBaseRendered?(base: Preview | null): void;
  onBandRendered?(overlay: Png | null): void;
  bandBrush?: BandBrush;
  onBandDrawing?(drawing: boolean): void;
  adjusting?: boolean; overview?: boolean; focusRef?: string; focusBounds?: ReviewPreview['focus_bounds'];
  blockClicksEnabled?: boolean; pendingClicks?: readonly PendingBlockEdit[];
  draft: Geometry | null;
  onSeed(seed: Seed, negative?: boolean, additive?: boolean): void; onGeometry(geometry: Geometry): void;
  eraseRadius: number; onErase(runs: EraseRun[]): Promise<boolean>;
  onBlockClick(id: number, uncertain: boolean): void; onBlockErase(id: number): void;
};

function blockOverlay(map: DecodedSegments, colors: Map<number, number[]>, hatch: boolean) {
  const bounds = overlayBounds(map, colors.keys());
  if (!bounds) return null;
  const { x, y, width, height } = bounds;
  const image = document.createElement('canvas');
  image.width = width; image.height = height;
  const context = image.getContext('2d');
  if (!context) return null;
  const pixels = context.createImageData(width, height);
  for (let row = 0; row < height; row++) {
    const start = (y + row) * map.shape[1] + x;
    for (let col = 0; col < width; col++) {
      const color = colors.get(map.ids[start + col]);
      if (!color) continue;
      const i = (row * width + col) * 4;
      pixels.data[i] = color[0]; pixels.data[i + 1] = color[1]; pixels.data[i + 2] = color[2];
      // Keep hatching aligned to absolute image pixels when the bounds change.
      pixels.data[i + 3] = hatch ? ((y + row + x + col) % 8 < 3 ? 190 : 65) : 110;
    }
  }
  context.putImageData(pixels, 0, 0);
  return { image, x, y };
}

export default function AnnotationCanvas(props: Props) {
  const { shape: [lines, samples], base, segmentation, working, selectedKey, tool, prompt, disabled, panHeld } = props;
  const host = useRef<HTMLDivElement>(null), canvas = useRef<HTMLCanvasElement>(null);
  const [size, setSize] = useState({ width: 1, height: 1 });
  const [viewport, setViewport] = useState<Viewport>({ scale: 1, x: 0, y: 0 });
  const layout = useRef<ViewLayout | null>(null);
  const bounds = props.focusBounds ?? props.candidateOverlay?.focus_bounds;
  useLayoutEffect(() => {
    if (size.width <= 1 || size.height <= 1) return;
    const previous = layout.current;
    const adjusting = !!props.adjusting, overview = !!props.overview;
    // While switching tools the automatic panel (and its overlay) may be unmounted.
    const target = !adjusting || overview ? undefined : bounds && props.focusRef ? props.focusRef : previous?.target;
    const next = { ...size, lines, samples, adjusting, overview, target };
    layout.current = next;
    setViewport(current => layoutViewport(current, previous, next, bounds));
  }, [size, lines, samples, props.adjusting, props.overview, props.focusRef, bounds]);
  const [visible, setVisible] = useState<Record<Layer, boolean>>({ base: true, superpixels: true, candidates: true, confirmed: !!props.compact });
  const [frames, setFrames] = useState<Frame[]>([]), [error, setError] = useState('');
  const combined = !!props.candidateOverlay?.erase_key;
  const erasing = tool === 'erase' && props.inspection === 'edit' && !props.bandBrush;
  const [pendingErase, setPendingErase] = useState<{stroke: EraserStroke; frame?: Png | null} | null>(null);
  // Keep the cut visible while the updated overlay PNG is being decoded.
  useEffect(() => {
    if (pendingErase && (!erasing || !frames.some(frame => frame.png === pendingErase.frame))) {
      setPendingErase(null);
    }
  }, [frames, pendingErase, erasing]);
  useEffect(() => {
    if (tool === 'erase') setVisible(old => ({...old, candidates:true, confirmed:!combined}));
  }, [tool, combined]);
  const eraseVisible = combined ? visible.candidates && frames.some(frame => frame.png === props.candidateOverlay)
    : visible.confirmed && frames.some(frame => frame.png === working?.overlay);
  // The full-resolution overlay has transparent blank pixels. A one-pixel read
  // avoids running SAM on an existing annotation or deleting empty space.
  const regionHit = (point: Pixel) => {
    const frame = frames.find(item => item.png === props.candidateOverlay);
    if (!frame || frame.image.naturalWidth !== samples || frame.image.naturalHeight !== lines) return null;
    const probe = document.createElement('canvas');
    probe.width = probe.height = 1;
    const context = probe.getContext('2d');
    if (!context) return null;
    context.drawImage(frame.image, point[1], point[0], 1, 1, 0, 0, 1, 1);
    return context.getImageData(0, 0, 1, 1).data[3] !== 0;
  };
  const imageCache = useRef(new Map<string, HTMLImageElement>());
  const [points, setPoints] = useState<Pixel[]>([]);
  const drag = useRef<{ startX: number; startY: number; button: number; shiftKey: boolean;
    view: Viewport; points: Pixel[]; pan: boolean; click: boolean; stroke?: BrushStroke;
    eraser?: EraserStroke; eraseFrame?: Png | null } | null>(null);
  const [polygon, setPolygon] = useState<Pixel[]>([]);
  const [pointer, setPointer] = useState<Pixel | null>(null);
  const [cursorPosition, setCursorPosition] = useState<CanvasPosition | null>(null);
  const [decoded, setDecoded] = useState<DecodedSegments | null>(null), [segmentsError, setSegmentsError] = useState('');
  const polygonDrawing = tool === 'polygon' && props.inspection === 'edit';
  const closingPolygon = polygonDrawing && !disabled && !panHeld && !!cursorPosition
    && polygonStartHit(polygon, cursorPosition, viewport);

  useEffect(() => {
    let cancelled = false;
    setDecoded(null); setSegmentsError(''); setPointer(null);
    const map = props.segments;
    if (!map) return;
    const image = new Image();
    image.onload = () => {
      if (cancelled) return;
      try {
        if (map.shape[0] !== lines || map.shape[1] !== samples
            || image.naturalHeight !== lines || image.naturalWidth !== samples) throw new Error('超像素 id 图尺寸不一致。');
        const scratch = document.createElement('canvas');
        scratch.width = samples; scratch.height = lines;
        const context = scratch.getContext('2d');
        if (!context) throw new Error('超像素命中需要 Canvas 2D。');
        context.imageSmoothingEnabled = false;
        context.drawImage(image, 0, 0); // 1:1: never resize or interpolate id bytes.
        setDecoded(decodeSegments(context.getImageData(0, 0, samples, lines).data, map));
      } catch (failure) { setSegmentsError(failure instanceof Error ? failure.message : '超像素 id 图解码失败。'); }
    };
    image.onerror = () => { if (!cancelled) setSegmentsError('超像素 id 图加载失败。'); };
    image.src = `data:image/png;base64,${map.png}`;
    return () => { cancelled = true; };
  }, [props.segments, lines, samples]);

  const hoverId = tool === 'click' && props.inspection === 'edit' && pointer && decoded
    ? hitTest(decoded, pointer[0], pointer[1]) : null;
  const hoverFrame = useMemo(() => {
    if (hoverId === null || !decoded) return null;
    return blockOverlay(decoded, new Map([[hoverId, [255, 220, 0]]]), false);
  }, [decoded, hoverId]);
  const pendingFrame = useMemo(() => {
    if (!decoded || !props.pendingClicks?.length) return null;
    const colors = new Map(props.labels.map(label => [label.id, label.color_hex]));
    const edits = new Map(props.pendingClicks.map(edit => {
      const color = edit.action === 'confirm' ? colors.get(edit.labelId!) ?? '#38bdf8'
        : edit.action === 'erase' ? '#f87171' : '#facc15';
      return [edit.blockId, [1, 3, 5].map(at => Number.parseInt(color.slice(at, at + 2), 16))];
    }));
    return blockOverlay(decoded, edits, true);
  }, [decoded, props.pendingClicks, props.labels]);

  useEffect(() => {
    const node = host.current;
    if (!node) return;
    const observer = new ResizeObserver(entries => {
      const box = entries[0].contentRect;
      setSize({ width: box.width, height: box.height });
    });
    observer.observe(node);
    return () => observer.disconnect();
  }, []);
  useEffect(() => {
    setPolygon([]); setPoints([]); setCursorPosition(null); drag.current = null;
    return () => props.onBandDrawing?.(false);
  },
    [tool, props.inspection, props.onBandRendered, props.bandBrush?.mode, props.bandBrush?.radius, props.eraseRadius]);

  useEffect(() => {
    let cancelled = false;
    setError('');
    // Only working.queue supplies the candidate layer. Never diffuse.candidates.
    const selected = props.compact ? [] : working?.queue.filter(item => !selectedKey || candidateKey(item) === selectedKey) ?? [];
    const images: { layer: Layer; png: Png; focusBounds?: ReviewPreview['focus_bounds'] }[] = [
      ...(base ? [{ layer: 'base' as const, png: base }] : []),
      ...(segmentation ? [{ layer: 'superpixels' as const, png: segmentation }] : []),
      ...selected.map(item => ({ layer: 'candidates' as const, png: item.overlay })),
      ...(working?.overlay && !combined ? [{ layer: 'confirmed' as const, png: working.overlay }] : []),
      ...(props.candidateOverlay ? [{ layer: 'candidates' as const, png: props.candidateOverlay, focusBounds: props.candidateOverlay.focus_bounds }] : []),
    ];
    // onload/onerror instead of img.decode(): decode() can reject on a payload
    // that decodes fine elsewhere, and it never says which layer failed.
    const nextCache = new Map<string, HTMLImageElement>();
    const load = ({ layer, png, focusBounds }: typeof images[number]) => new Promise<Frame>((resolve, reject) => {
      const source = `data:image/png;base64,${png?.png_base64}`;
      const cached = imageCache.current.get(source);
      if (cached) { nextCache.set(source, cached); resolve({ layer, image: cached, png, focusBounds }); return; }
      const image = new Image();
      image.onload = () => { nextCache.set(source, image); resolve({ layer, image, png, focusBounds }); };
      image.onerror = () => reject(new Error(`${layer} 图层`));
      image.src = source;
    });
    void Promise.all(images.map(load)).then(next => { if (!cancelled) { imageCache.current = nextCache; setFrames(next); } })
      .catch((failure: unknown) => {
        if (!cancelled) {
          setFrames([]);
          setError(`后端 PNG 加载失败（${failure instanceof Error ? failure.message : '未知图层'}），请刷新工作态。`);
        }
      });
    return () => { cancelled = true; };
  }, [base, segmentation, working, selectedKey, props.candidateOverlay, combined, props.compact]);

  const baseImage = frames.find(item => item.layer === 'base' && item.png === base)?.image;
  const mappedBase = useMemo(() => {
    const frame = baseImage ? { image: baseImage } : null;
    if (!props.manualStretch || !frame) return { image: null, error: '' };
    const scratch = document.createElement('canvas');
    scratch.width = frame.image.naturalWidth; scratch.height = frame.image.naturalHeight;
    const context = scratch.getContext('2d');
    if (!context) return { image: null, error: '手动拉伸需要 Canvas 2D。' };
    context.drawImage(frame.image, 0, 0);
    const original = context.getImageData(0, 0, scratch.width, scratch.height);
    original.data.set(applyLut(original.data, makeLut(props.lut)));
    context.putImageData(original, 0, 0);
    return { image: scratch, error: '' };
  }, [baseImage, props.manualStretch, props.lut]);

  useEffect(() => {
    const node = canvas.current;
    if (!node) return;
    const ratio = window.devicePixelRatio || 1;
    const width = Math.round(size.width * ratio), height = Math.round(size.height * ratio);
    if (node.width !== width) node.width = width;
    if (node.height !== height) node.height = height;
    const ctx = node.getContext('2d');
    if (!ctx) { setError('Canvas 2D 不可用。'); props.onBaseRendered?.(null); props.onBandRendered?.(null); return; }
    const currentBand = !!baseImage;
    props.onBaseRendered?.(currentBand && !mappedBase.error ? base : null);
    ctx.setTransform(ratio, 0, 0, ratio, 0, 0);
    ctx.clearRect(0, 0, width / ratio, height / ratio);
    ctx.save(); ctx.translate(viewport.x, viewport.y); ctx.scale(viewport.scale, viewport.scale);
    ctx.beginPath(); ctx.rect(0, 0, samples, lines); ctx.clip(); ctx.imageSmoothingEnabled = false;
    const cut = erasing && (drag.current?.eraser ?? pendingErase?.stroke);
    for (const frame of frames) {
      if (!currentBand && (frame.layer === 'base' || props.samMode)) continue;
      if (!visible[frame.layer] || (props.originalOnly && frame.layer!=='base')) continue;
      if (props.bandBrush && frame.layer !== 'base') continue;
      if (props.onBandRendered && (!currentBand || (frame.layer === 'candidates' && frame.png !== props.candidateOverlay))) continue;
      // Render the authoritative PNGs, including their backend hatch styles.
      // Do not infer a pixel mask or a label from image colors.
      const clip = cut && (combined ? frame.layer === 'candidates' : frame.layer === 'confirmed');
      if (clip) { ctx.save(); cut.clip(ctx); }
      ctx.globalAlpha = frame.layer === 'confirmed' ? 0.55 : 1;
      if (frame.layer === 'base' && props.manualStretch) {
        if (mappedBase.image) ctx.drawImage(mappedBase.image, 0, 0, samples, lines);
      } else ctx.drawImage(frame.image, 0, 0, samples, lines);
      if (clip) ctx.restore();
    }
    ctx.globalAlpha = 1;
    if (props.bandBrush && currentBand && visible.base) {
      paintSamples(ctx, props.bandBrush, drag.current?.stroke, panHeld || drag.current?.pan ? null : pointer, viewport.scale);
    }
    // This separate hatched layer acknowledges queued intentions immediately.
    // Confirmed pixels and statistics always come from the backend PNG/snapshot.
    if (hoverFrame) ctx.drawImage(hoverFrame.image, hoverFrame.x, hoverFrame.y);
    if (pendingFrame) ctx.drawImage(pendingFrame.image, pendingFrame.x, pendingFrame.y);
    const stroke = [...(props.draft && 'polygon' in props.draft ? props.draft.polygon : []), ...points];
    if (stroke.length) {
      ctx.beginPath(); ctx.moveTo(stroke[0][1] + .5, stroke[0][0] + .5);
      for (const p of stroke.slice(1)) ctx.lineTo(p[1] + .5, p[0] + .5);
      if (props.draft && 'polygon' in props.draft && !points.length && !polygon.length) ctx.closePath();
      if (points.length && (props.inspection === 'box' || (!polygonDrawing && prompt === 'box'))) {
        const [l0, l1, s0, s1] = boxFromPoints(points[0], points[points.length - 1]);
        ctx.beginPath(); ctx.rect(s0, l0, s1 - s0, l1 - l0);
      }
      ctx.strokeStyle = 'white'; ctx.lineWidth = 1 / viewport.scale; ctx.stroke();
    }
    if (polygonDrawing) {
      if (polygon.length) {
        ctx.beginPath(); ctx.moveTo(polygon[0][1]+.5, polygon[0][0]+.5);
        for (const point of polygon.slice(1)) ctx.lineTo(point[1]+.5, point[0]+.5);
        ctx.strokeStyle = '#38bdf8'; ctx.lineWidth = 2 / viewport.scale; ctx.stroke();
        if (cursorPosition && !panHeld && !drag.current?.pan) {
          const last = polygon[polygon.length-1];
          ctx.beginPath(); ctx.moveTo(last[1]+.5, last[0]+.5);
          if (closingPolygon) ctx.lineTo(polygon[0][1]+.5, polygon[0][0]+.5);
          else ctx.lineTo((cursorPosition.x-viewport.x)/viewport.scale, (cursorPosition.y-viewport.y)/viewport.scale);
          ctx.setLineDash([5/viewport.scale, 4/viewport.scale]);
          ctx.strokeStyle = closingPolygon ? '#4ade80' : '#38bdf8'; ctx.stroke(); ctx.setLineDash([]);
        }
      }
    }
    if (erasing && pointer && !panHeld && !drag.current?.pan) {
      ctx.beginPath();
      ctx.arc(pointer[1]+.5, pointer[0]+.5, props.eraseRadius+.5, 0, 2*Math.PI);
      ctx.strokeStyle = '#132634'; ctx.lineWidth = 3/viewport.scale; ctx.stroke();
      ctx.strokeStyle = 'white'; ctx.lineWidth = 1.5/viewport.scale; ctx.stroke();
    }
    ctx.restore();
    props.onBandRendered?.(!props.bandBrush && currentBand && visible.base && visible.candidates && !mappedBase.error
      && frames.some(frame => frame.png === props.candidateOverlay) ? props.candidateOverlay ?? null : null);
    const focus = visible.candidates ? frames.find(frame => frame.focusBounds)?.focusBounds : null;
    if (focus) drawReviewFocus(ctx, bounds ?? focus, viewport, size);
    if (polygonDrawing) {
      // Draw handles in screen space, outside the image clip, including edge vertices.
      const vertices = polygon.length ? polygon : props.draft && 'polygon' in props.draft ? props.draft.polygon : [];
      vertices.forEach((point, index) => {
        ctx.beginPath();
        ctx.arc(viewport.x+(point[1]+.5)*viewport.scale, viewport.y+(point[0]+.5)*viewport.scale,
          index === 0 && closingPolygon ? 7 : POLYGON_VERTEX_RADIUS, 0, Math.PI*2);
        ctx.fillStyle = index === 0 ? closingPolygon ? '#4ade80' : '#fbbf24' : '#38bdf8'; ctx.fill();
        ctx.strokeStyle = '#17242c'; ctx.lineWidth = 1.5; ctx.stroke();
      });
    }
  }, [frames, props.originalOnly, visible, viewport, bounds, size, lines, samples, polygon, points, tool, prompt, props.draft, mappedBase, props.manualStretch, props.inspection, hoverFrame, pendingFrame, polygonDrawing, closingPolygon, cursorPosition, panHeld, base, props.candidateOverlay, props.onBandRendered, props.bandBrush, (props.bandBrush || erasing) && pointer, erasing, combined, props.eraseRadius, pendingErase]);

  const location = (event: { clientX: number; clientY: number }) => {
    const box = canvas.current!.getBoundingClientRect();
    return { x: event.clientX - box.left, y: event.clientY - box.top };
  };
  return <div className="annotation-canvas-panel">
    <div className="annotation-layers" aria-label="画布图层">
      {!props.compact && <Popup title="图层" icon="layers" className="aw-layers">
      {([['base', '底图'], ['superpixels', '超像素轮廓/编号'], ['candidates', combined ? '标注区域' : '候选高亮'], ['confirmed', '已确认/不确定/留白']] as const).map(([key, label]) =>
        combined && key==='confirmed' ? null :
        <label key={key}><input type="checkbox" checked={visible[key]} onChange={event => setVisible({ ...visible, [key]: event.target.checked })}/>{label}</label>)}
      </Popup>}
      <button type="button" aria-label="缩小" onClick={() => setViewport(zoomAt(viewport, size.width/2, size.height/2, .8))}><Icon name="minus"/></button>
      <span>{viewport.scale.toFixed(2)}×</span>
      <button type="button" aria-label="放大" onClick={() => setViewport(zoomAt(viewport, size.width/2, size.height/2, 1.25))}><Icon name="plus"/></button>
      <button type="button" title="适合窗口" aria-label="适合窗口" onClick={() => setViewport(fitViewport(size.width, size.height, lines, samples))}><Icon name="fit"/></button>
      {props.compact && polygonDrawing && !!polygon.length &&
        <button type="button" onClick={()=>setPolygon([])}>取消绘制</button>}
    </div>
    <div ref={host} className="annotation-canvas-host">
      <canvas ref={canvas} aria-label="标注画布：滚轮缩放，空格或中键平移" style={{ cursor: panHeld ? 'grab' : closingPolygon ? 'pointer' : 'crosshair' }}
        onContextMenu={event => event.preventDefault()}
        onWheel={event => {
          event.preventDefault(); const { x, y } = location(event);
          if (drag.current?.stroke || drag.current?.eraser) return;
          // Exponential wheel transform is a viewport operation, not a model parameter.
          setViewport(previous => zoomAt(previous, x, y, Math.exp(-event.deltaY / Math.max(size.height, 1))));
        }}
        onPointerDown={event => {
          if ((props.bandBrush || erasing || props.onRegionClick) && (!event.isPrimary || drag.current)) return;
          const { x, y } = location(event); const p = imagePoint(x, y, viewport, lines, samples);
          const pan = panHeld || event.button === 1;
          if (!pan && erasing) {
            if (!p || disabled || pendingErase || event.button !== 0 || !eraseVisible) return;
            const eraser = new EraserStroke(props.eraseRadius, samples, lines);
            event.currentTarget.setPointerCapture(event.pointerId);
            drag.current = {startX:x, startY:y, button:0, shiftKey:false, view:viewport, points:[],
              pan:false, click:false, eraser, eraseFrame:combined ? props.candidateOverlay : working?.overlay};
            eraser.extend(p);
            setPointer(p);
            return;
          }
          if (!pan && props.bandBrush) {
            if (!p || disabled || event.button !== 0 || !visible.base || mappedBase.error ||
                !frames.some(frame => frame.layer === 'base' && frame.png === base)) return;
            const stroke = new BrushStroke(props.bandBrush, samples, lines);
            event.currentTarget.setPointerCapture(event.pointerId);
            drag.current = { startX: x, startY: y, button: 0, shiftKey: false,
              view: viewport, points: [], pan: false, click: false, stroke };
            props.onBandDrawing?.(true);
            props.bandBrush.begin();
            stroke.extend(p); setPointer(p);
            return;
          }
          const click = (!!props.onRegionClick || props.candidatePick || tool === 'click') && props.inspection === 'edit';
          if (!pan && props.onRegionClick && click && (disabled || !eraseVisible)) return;
          const closing = polygonDrawing && polygonStartHit(polygon, { x, y }, viewport);
          if (!pan && ((props.inspection === 'edit' && disabled && !(click && props.blockClicksEnabled)) || (!p && !closing) || (event.button !== 0 && !((click || (props.samMode && tool === 'diffuse')) && event.button === 2)))) return;
          event.currentTarget.setPointerCapture(event.pointerId);
          drag.current = { startX: x, startY: y, button: event.button, shiftKey: event.shiftKey,
            view: viewport, points: p ? [p] : [], pan, click, eraseFrame:props.candidateOverlay };
          if (polygonDrawing) setCursorPosition({ x, y });
          if (!pan && !click && !polygonDrawing && p) setPoints([p]);
        }}
        onPointerMove={event => {
          if ((props.bandBrush || erasing || props.onRegionClick) && !event.isPrimary) return;
          const { x, y } = location(event); const p = imagePoint(x, y, viewport, lines, samples); setPointer(p);
          if (polygonDrawing) setCursorPosition({ x, y });
          const current = drag.current;
          if (!current) return;
          if (current.eraser) { current.eraser.extend(p); return; }
          if (current.stroke) { current.stroke.extend(p); return; }
          if (current.pan) { setViewport({ ...current.view, x: current.view.x + x - current.startX, y: current.view.y + y - current.startY }); return; }
          if (current.click) {
            const moved = !isBlockClick(current.startX, current.startY, x, y);
            setViewport(moved ? { ...current.view, x: current.view.x + x - current.startX, y: current.view.y + y - current.startY } : current.view);
            if (moved) setPointer(null);
            return;
          }
          if (polygonDrawing) return; // One vertex per click, never a freehand drag.
          if (p && (p[0] !== current.points.at(-1)?.[0] || p[1] !== current.points.at(-1)?.[1])) {
            current.points.push(p); setPoints([...current.points]);
          }
        }}
        onPointerUp={event => {
          if ((props.bandBrush || erasing || props.onRegionClick) && !event.isPrimary) return;
          const current = drag.current; drag.current = null; setPoints([]);
          if (current?.stroke) props.onBandDrawing?.(false);
          if (event.currentTarget.hasPointerCapture(event.pointerId)) event.currentTarget.releasePointerCapture(event.pointerId);
          if (!current || current.pan || (props.inspection === 'edit' && disabled && !(current.click && props.blockClicksEnabled))) return;
          if (current.eraser) {
            if (!eraseVisible || current.eraseFrame !== (combined ? props.candidateOverlay : working?.overlay)) {
              setError('标注已更新，请重新擦除。'); return;
            }
            const { x, y } = location(event);
            current.eraser.extend(imagePoint(x, y, viewport, lines, samples));
            const runs = current.eraser.runs();
            if (runs.length > 5000 || JSON.stringify(runs).length > 64000) {
              setError('这笔轨迹过长，未擦除。请分几笔操作。'); return;
            }
            setError('');
            const pending = {stroke:current.eraser, frame:current.eraseFrame};
            setPendingErase(pending);
            void props.onErase(runs).then(ok => {
              if (!ok) setPendingErase(previous => previous === pending ? null : previous);
            });
            return;
          }
          if (current.stroke) {
            const { x, y } = location(event);
            current.stroke.extend(imagePoint(x, y, viewport, lines, samples));
            props.bandBrush?.commit(current.stroke);
            return;
          }
          if (polygonDrawing) {
            const position = location(event);
            if (!isBlockClick(current.startX, current.startY, position.x, position.y)) return;
            const result = polygonClick(polygon, position, viewport, lines, samples);
            if (result.kind === 'close') { props.onGeometry({ polygon: result.vertices }); setPolygon([]); }
            else if (result.kind === 'append') setPolygon(result.vertices);
            return;
          }
          if (!current.points.length) return;
          const first = current.points[0], last = current.points[current.points.length - 1];
          if (props.inspection === 'point') { props.onSpectrum(pointRegion(last)); return; }
          if (props.inspection === 'box') { props.onSpectrum(boxRegion(first, last)); return; }
          if (current.click) {
            const { x, y } = location(event);
            if (!isBlockClick(current.startX, current.startY, x, y)) {
              setViewport({ ...current.view, x: current.view.x + x - current.startX, y: current.view.y + y - current.startY });
              return;
            }
            const point = imagePoint(x, y, current.view, lines, samples);
            if (props.onRegionClick) {
              if (!point || disabled || !eraseVisible || current.eraseFrame !== props.candidateOverlay) return;
              const remove = current.button === 2;
              const hit = regionHit(point);
              if (hit === null || hit === remove) props.onRegionClick(point, remove);
              return;
            }
            if (props.candidatePick) { if (point && current.button === 0) props.onCandidatePick?.(point); return; }
            const id = decoded && point ? hitTest(decoded, point[0], point[1]) : null;
            if (id !== null) {
              const action = blockAction(current.button, current.shiftKey);
              if (action === 'erase') props.onBlockErase(id);
              else if (action) props.onBlockClick(id, action === 'uncertain');
            }
            return;
          }
          if (tool === 'brush' && !props.brushPrompt) {
            const geometry = freehandGeometry(current.points);
            if (geometry) props.onGeometry(geometry); else setError('请手绘闭合轮廓，至少经过三个像素；或用单击选择一个像素。');
            return;
          }
          if (props.samMode && current.button === 2) { props.onSeed({ point: last }, true); return; }
          if (tool === 'brush' || prompt === 'doodle') { props.onSeed({ doodle: current.points }); return; }
          if (prompt === 'box') { props.onSeed({ box: boxFromPoints(first, last) }); return; }
          props.onSeed({ point: last }, props.samMode && current.button === 2, current.shiftKey);
        }}
        onLostPointerCapture={() => {
          if (drag.current?.stroke) props.onBandDrawing?.(false);
          if (drag.current?.stroke || drag.current?.eraser) { drag.current = null; setPoints([]); }
        }}
        onPointerCancel={() => { props.onBandDrawing?.(false); drag.current = null; setPoints([]); }}
        onPointerLeave={() => { setPointer(null); setCursorPosition(null); }} />
      {!base && <p className="annotation-canvas-empty">正在读取底图…</p>}
    </div>
    {!props.compact && <div className="annotation-canvas-foot">
      <span>{pointer ? `像素 [行 ${pointer[0]}, 列 ${pointer[1]}]` : '移入画布查看坐标'}</span>
      {hoverId !== null && props.segments && working && <span>{blockBadge(hoverId, props.segments.counts, working.blocks, props.labels)}</span>}
      <span>滚轮缩放 · 空格/中键平移</span>
      {props.onRegionClick && props.inspection === 'edit' && <span>{!visible.candidates ? '请打开标注区域图层' :
        !eraseVisible ? '正在同步标注…' : '左键补标 · 右键删除整块'}</span>}
      {props.bandBrush && <span>{!visible.base ? '请打开底图' :
        props.bandBrush.mode === 'erase' ? '擦除采样' : props.bandBrush.mode === 'target' ? '目标采样' : '背景采样'} · 掩码暂隐藏</span>}
      {props.onBandRendered && !props.bandBrush && (!visible.base || !visible.candidates) && <span>请打开底图和候选高亮后应用选区</span>}
      {props.inspection !== 'edit' && <span>{props.inspection === 'point' ? '单击只读光谱；不编辑标注' : '拖框读取左闭右开区域均值谱；不编辑标注'}</span>}
      {polygonDrawing && <><span>{closingPolygon ? '点击起点，闭合多边形' : '逐点单击，点击黄色起点闭合'}</span><button disabled={!polygon.length} onClick={() => setPolygon([])}>取消绘制</button></>}
      {props.inspection === 'edit' && tool === 'erase' && <span>{!eraseVisible ?
        (combined ? visible.candidates : visible.confirmed) ? '正在同步标注…' : '请先打开标注图层' : '橡皮 · 按住左键涂擦'}</span>}
      {props.inspection === 'edit' && tool === 'click' && <span>点选：左键标注 · 右键擦除 · Shift+左键不确定 · 拖拽平移</span>}
      {props.inspection === 'edit' && tool === 'brush' && <span className={props.brushPrompt?undefined:'aw-brush-help'}>{props.brushPrompt ? '画笔：涂鸦提示，仅生成候选；选标签后确认' : '画笔：手绘闭合轮廓选择区域，单击选一个像素；再确认标签'}</span>}
    </div>}
    {error && <p role="alert">{error}</p>}
    {segmentsError && <p role="alert">{segmentsError}</p>}
    {mappedBase.error && <p role="alert">{mappedBase.error}</p>}
  </div>;
}
