import type { APIRoute } from 'astro';
import { getSortedEditions } from '../../lib/editions';

export const GET: APIRoute = async () => {
  const editions = await getSortedEditions();
  const cards = editions.flatMap((edition) =>
    edition.data.articles.map((article) => ({
      ...article,
      edition_date: edition.data.edition_date,
    }))
  );

  return new Response(JSON.stringify(cards), {
    status: 200,
    headers: {
      'Content-Type': 'application/json; charset=utf-8',
    },
  });
};
