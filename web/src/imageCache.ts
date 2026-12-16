type ImageMeta = { digest: string; size: number; used: number; protectUntil?: number };
const META = 'image_usage';
const LIMIT = 128 * 1024 * 1024;

export function evictionList(images: ImageMeta[], pending: Set<string>, limit = LIMIT, now = Date.now()) {
  let size = images.reduce((sum, image) => sum + image.size, 0);
  const removed: string[] = [];
  if (size <= limit) return removed;
  for (const image of [...images].sort((first, second) => first.used - second.used)) {
    if (pending.has(image.digest) || (image.protectUntil || 0) > now) continue;
    size -= image.size;
    removed.push(image.digest);
    if (size <= limit) break;
  }
  return removed;
}

function trimImages(transaction: IDBTransaction, outbox: string) {
  const assets = transaction.objectStore('assets');
  const meta = transaction.objectStore(META);
  const photos = transaction.objectStore(outbox).getAll();
  const images = meta.getAll();
  images.onsuccess = () => {
    const protectedPhotos = new Set<string>(photos.result.map(item => item.payload?.photo_sha256).filter(Boolean));
    for (const key of evictionList(images.result, protectedPhotos)) {
      assets.delete(key);
      meta.delete(key);
    }
  };
}

export function upgradeImages(database: IDBDatabase, transaction: IDBTransaction) {
  if (database.objectStoreNames.contains(META)) return;
  const meta = database.createObjectStore(META, { keyPath: 'digest' });
  const cursor = transaction.objectStore('assets').openCursor();
  cursor.onsuccess = () => {
    if (!cursor.result) return;
    meta.put({ digest: cursor.result.key, size: cursor.result.value.size, used: 0 });
    cursor.result.continue();
  };
}

export function trimOnOpen(database: IDBDatabase, outbox: string) {
  trimImages(database.transaction(['assets', META, outbox], 'readwrite'), outbox);
}

export function cacheImage(database: IDBDatabase, outbox: string, digest: string, blob: Blob, pending: boolean): Promise<void> {
  return new Promise((resolve, reject) => {
    const transaction = database.transaction(['assets', META, outbox], 'readwrite');
    transaction.oncomplete = () => resolve();
    transaction.onabort = () => reject(transaction.error || new Error('图片缓存写入失败'));
    const assets = transaction.objectStore('assets');
    const meta = transaction.objectStore(META);
    const now = Date.now();
    assets.put(blob, digest);
    meta.put({ digest, size: blob.size, used: now, protectUntil: pending ? now + 300000 : 0 });
    trimImages(transaction, outbox);
  });
}

export function readImage(database: IDBDatabase, digest: string): Promise<Blob | undefined> {
  return new Promise((resolve, reject) => {
    const transaction = database.transaction(['assets', META], 'readwrite');
    const request = transaction.objectStore('assets').get(digest);
    const meta = transaction.objectStore(META);
    const record = meta.get(digest);
    record.onsuccess = () => {
      if (record.result) meta.put({ ...record.result, used: Date.now() });
    };
    transaction.oncomplete = () => resolve(request.result);
    transaction.onabort = () => reject(transaction.error);
  });
}
