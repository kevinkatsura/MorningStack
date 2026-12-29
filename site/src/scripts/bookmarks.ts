export const BOOKMARKS_STORAGE_KEY = 'morningstack:bookmarks:v1';

export interface BookmarkItem {
  edition_date: string;
  saved_at: string;
  read: boolean;
}

export interface BookmarkStorePayload {
  version: 1;
  updated_at: string;
  items: Record<string, BookmarkItem>;
}

function emptyStore(): BookmarkStorePayload {
  return {
    version: 1,
    updated_at: new Date().toISOString(),
    items: {},
  };
}

export function loadBookmarks(): BookmarkStorePayload {
  if (typeof window === 'undefined') {
    return emptyStore();
  }
  try {
    const raw = window.localStorage.getItem(BOOKMARKS_STORAGE_KEY);
    if (!raw) return emptyStore();
    return validateBookmarkPayload(JSON.parse(raw));
  } catch {
    return emptyStore();
  }
}

export function validateBookmarkPayload(raw: unknown): BookmarkStorePayload {
  if (!raw || typeof raw !== 'object') {
    throw new Error('Bookmarks payload must be a JSON object.');
  }
  const obj = raw as Record<string, unknown>;
  if (obj.version !== 1 || !obj.items || typeof obj.items !== 'object') {
    throw new Error('Unsupported bookmarks schema version.');
  }

  const cleanItems: Record<string, BookmarkItem> = {};
  for (const [id, entry] of Object.entries(obj.items as Record<string, unknown>)) {
    if (!/^[0-9a-f]{16}$/.test(id)) continue;
    if (!entry || typeof entry !== 'object') continue;
    const item = entry as Record<string, unknown>;
    if (typeof item.edition_date !== 'string' || !/^\d{4}-\d{2}-\d{2}$/.test(item.edition_date)) {
      continue;
    }
    cleanItems[id] = {
      edition_date: item.edition_date,
      saved_at: typeof item.saved_at === 'string' ? item.saved_at : new Date().toISOString(),
      read: Boolean(item.read),
    };
  }

  return {
    version: 1,
    updated_at: typeof obj.updated_at === 'string' ? obj.updated_at : new Date().toISOString(),
    items: cleanItems,
  };
}

export function saveBookmarks(store: BookmarkStorePayload): BookmarkStorePayload {
  const next: BookmarkStorePayload = {
    version: 1,
    updated_at: new Date().toISOString(),
    items: store.items,
  };
  if (typeof window !== 'undefined') {
    window.localStorage.setItem(BOOKMARKS_STORAGE_KEY, JSON.stringify(next));
    window.dispatchEvent(
      new CustomEvent('morningstack:bookmarks-changed', { detail: next })
    );
  }
  return next;
}

export function toggleSaved(id: string, editionDate: string): boolean {
  const store = loadBookmarks();
  if (store.items[id]) {
    delete store.items[id];
    saveBookmarks(store);
    return false;
  }
  store.items[id] = {
    edition_date: editionDate,
    saved_at: new Date().toISOString(),
    read: false,
  };
  saveBookmarks(store);
  return true;
}

export function setReadState(id: string, editionDate: string, read: boolean): void {
  const store = loadBookmarks();
  const existing = store.items[id];
  if (!existing) {
    store.items[id] = {
      edition_date: editionDate,
      saved_at: new Date().toISOString(),
      read,
    };
  } else {
    existing.read = read;
  }
  saveBookmarks(store);
}

export function mergeImportedBookmarks(rawJson: string): BookmarkStorePayload {
  const incoming = validateBookmarkPayload(JSON.parse(rawJson));
  const current = loadBookmarks();
  for (const [id, entry] of Object.entries(incoming.items)) {
    const existing = current.items[id];
    if (!existing) {
      current.items[id] = entry;
    } else {
      current.items[id] = {
        edition_date: existing.edition_date,
        saved_at: existing.saved_at,
        read: existing.read || entry.read,
      };
    }
  }
  return saveBookmarks(current);
}

export function syncBookmarkUI(): void {
  const store = loadBookmarks();
  const count = Object.keys(store.items).length;
  document.querySelectorAll<HTMLElement>('[data-bookmark-count]').forEach((badge) => {
    badge.textContent = String(count);
  });

  document.querySelectorAll<HTMLButtonElement>('[data-bookmark-toggle]').forEach((btn) => {
    const id = btn.dataset.cardId || '';
    const saved = Boolean(store.items[id]);
    btn.setAttribute('aria-pressed', String(saved));
    btn.textContent = saved ? 'Saved' : 'Save';
  });

  document.querySelectorAll<HTMLButtonElement>('[data-read-toggle]').forEach((btn) => {
    const id = btn.dataset.cardId || '';
    const entry = store.items[id];
    const isRead = Boolean(entry?.read);
    btn.setAttribute('aria-pressed', String(isRead));
    btn.textContent = isRead ? 'Read ✓' : 'Mark Read';
  });
}
