import { defineCollection } from 'astro:content';
import { glob } from 'astro/loaders';
import { z } from 'astro/zod';

const httpUrlSchema = z
  .string()
  .regex(/^https?:\/\/[^\s<>\"']+$/i, 'URL must use http:// or https://');

const CategorySchema = z.enum([
  'Backend',
  'Distributed Systems',
  'Cloud/Infra',
  'AI/ML',
  'Security',
  'Systems',
]);

const ArticleSchema = z.object({
  id: z.string().regex(/^[0-9a-f]{16}$/),
  url: httpUrlSchema,
  discussion_url: httpUrlSchema.nullable().optional(),
  source_name: z.string().min(1),
  source_type: z.enum(['rss', 'scraper']),
  category: CategorySchema,
  signal_score: z.number().int().min(1).max(10),
  worth_reading_full: z.boolean(),
  tags: z.array(z.string()),
  title: z.string().min(1),
  core_problem: z.string().min(1),
  architecture_mechanism: z.array(z.string().min(1)).min(1),
  tradeoffs_and_metrics: z.array(z.string().min(1)).min(1),
});

const editions = defineCollection({
  loader: glob({ pattern: '**/*.json', base: './src/content/editions' }),
  schema: z.object({
    schema_version: z.literal(1),
    edition_date: z.string().regex(/^\d{4}-\d{2}-\d{2}$/),
    generated_at_utc: z.string().min(1),
    timezone: z.string().min(1),
    stats: z.object({
      sources_polled: z.number().int().nonnegative(),
      sources_failed: z.number().int().nonnegative(),
      candidates_extracted: z.number().int().nonnegative(),
      passed_triage: z.number().int().nonnegative(),
      published_count: z.number().int().nonnegative(),
    }),
    articles: z.array(ArticleSchema),
  }),
});

export const collections = { editions };
