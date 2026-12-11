export type EdgeTrimPreferences = { enabled: boolean; radius: number };
export const EDGE_TRIM_KEY = 'spectrum.annotation.sam-edge-trim.v1';
export const DEFAULT_EDGE_TRIM: EdgeTrimPreferences = { enabled: true, radius: 1 };

export function edgeTrimPreferences(value: unknown): EdgeTrimPreferences {
  if (typeof value === 'object' && value !== null && 'enabled' in value && 'radius' in value
    && typeof value.enabled === 'boolean' && typeof value.radius === 'number'
    && Number.isInteger(value.radius) && value.radius >= 1 && value.radius <= 10) {
    return { enabled: value.enabled, radius: value.radius };
  }
  return { ...DEFAULT_EDGE_TRIM };
}

export function edgeTrimRadius(value: EdgeTrimPreferences): number {
  return value.enabled ? value.radius : 0;
}
