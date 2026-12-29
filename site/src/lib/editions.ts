import { getCollection, type CollectionEntry } from 'astro:content';

export const CATEGORIES = [
  'Backend',
  'Distributed Systems',
  'Cloud/Infra',
  'AI/ML',
  'Security',
  'Systems',
] as const;

export type EditionEntry = CollectionEntry<'editions'>;
export type EditionData = EditionEntry['data'];
export type DigestArticleData = EditionData['articles'][number];

export async function getSortedEditions(): Promise<EditionEntry[]> {
  const entries = await getCollection('editions');
  return entries.sort((a, b) =>
    b.data.edition_date.localeCompare(a.data.edition_date)
  );
}

export function groupEditionsByMonth(
  editions: EditionEntry[]
): Array<{ month: string; editions: EditionEntry[] }> {
  const groups = new Map<string, EditionEntry[]>();
  for (const edition of editions) {
    const month = edition.data.edition_date.slice(0, 7);
    const list = groups.get(month) ?? [];
    list.push(edition);
    groups.set(month, list);
  }
  return Array.from(groups.entries()).map(([month, list]) => ({
    month,
    editions: list,
  }));
}
