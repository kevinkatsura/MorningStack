/**
 * Join an internal route path onto Astro's configured BASE_URL cleanly.
 */
export function withBase(path: string): string {
  const base = import.meta.env.BASE_URL || '/';
  const normalizedBase = base.endsWith('/') ? base : `${base}/`;
  const cleanedPath = path.replace(/^\/+/, '');
  return `${normalizedBase}${cleanedPath}`;
}
