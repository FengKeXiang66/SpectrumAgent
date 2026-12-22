import type { PreviewOptions, SpectrumRegion } from '../../datasets/types.ts';
import type { Pixel } from '../types.ts';
import { boxFromPoints } from '../canvas/viewport.ts';

export type DisplayMode = 'single' | 'rgb' | 'auto';
export type CanvasStretch = 'auto' | 'manual';
export type Rgb = [number, number, number];
export function wavelengthUnit(metadata: Record<string, unknown>): string {
  const fields = Object.entries(metadata).filter(([key]) => key.replace(/[\s_]/g, '').toLowerCase() === 'wavelengthunits');
  if (fields.length !== 1) return '';
  const unit = String(fields[0][1]).trim().toLowerCase();
  if (/^(nm|nanomet(er|re)s?)$/.test(unit)) return 'nm';
  if (/^([uμµ]m|micromet(er|re)s?|microns?)$/.test(unit)) return 'μm';
  return '';
}
export type InspectionMode = 'edit' | 'point' | 'box';
export function boxRegion(first: Pixel, last: Pixel): SpectrumRegion {
  const [l0, l1, s0, s1] = boxFromPoints(first, last);
  return { l0, l1, s0, s1 };
}
export function pointRegion([l, s]: Pixel): SpectrumRegion {
  return { l0: l, l1: l+1, s0: s, s1: s+1 };
}
export type LutParameters = { black: number; white: number; gamma: number };
export const DEFAULT_LUT: Readonly<LutParameters> = { black: 0, white: 255, gamma: 1 };

export function validLut(value: LutParameters): boolean {
  return Object.values(value).every(Number.isFinite) && value.black >= 0 && value.black <= 128
    && value.white >= 128 && value.white <= 255 && value.gamma >= .2 && value.gamma <= 5
    && value.white-value.black >= 16;
}
export function changeLut(previous: LutParameters, next: LutParameters): LutParameters {
  return validLut(next) && (next.black !== previous.black || next.white !== previous.white || next.gamma !== previous.gamma)
    ? next : previous;
}
export function makeLut(value: LutParameters): Uint8ClampedArray {
  if (!validLut(value)) throw new Error('拉伸参数非法：高光与阴影至少相差16。');
  return Uint8ClampedArray.from({ length: 256 }, (_, i) =>
    Math.round(Math.max(0, Math.min(1, (i-value.black)/(value.white-value.black))) ** (1/value.gamma)*255));
}
export function applyLut(source: Uint8ClampedArray, lut: Uint8ClampedArray): Uint8ClampedArray {
  if (lut.length !== 256 || source.length % 4) throw new Error('LUT或RGBA像素格式非法。');
  const result = source.slice();
  for (let i = 0; i < source.length; i += 4) {
    for (let channel = 0; channel < 3; channel++) result[i+channel] = lut[source[i+channel]];
  }
  return result;
}
export function validRgb(rgb: Rgb | undefined, bandCount: number): rgb is Rgb {
  return rgb?.length === 3 && new Set(rgb).size === 3 && rgb.every(i => Number.isInteger(i) && i >= 0 && i < bandCount);
}

export function displayRequest(mode: DisplayMode, band: number, rgb: Rgb | undefined,
  stretch: 'auto' | 'none', bandCount: number): PreviewOptions {
  if (mode === 'single' || bandCount < 3) {
    if (!Number.isInteger(band) || band < 0 || band >= bandCount) throw new Error('请选择有效波段。');
    return { band, stretch, size: 'full' };
  }
  if (mode === 'auto') return { bands: 'auto', stretch, size: 'full' };
  if (!rgb) throw new Error('请先等待本图自动伪彩预览完成。');
  if (!validRgb(rgb, bandCount)) throw new Error('R/G/B 须为三个不同的有效波段。');
  return { bands: rgb.join(','), stretch, size: 'full' };
}
