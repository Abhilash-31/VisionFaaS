// Read-mostly view of the registered functions for the gateway, cached for a moment so a
// burst of uploads doesn't turn into a burst of database queries.
export function createRegistry(db, { cacheMs = 2000 } = {}) {
  let cached = null;
  let at = 0;
  async function all() {
    if (!cached || Date.now() - at > cacheMs) {
      try {
        cached = await db.list();
      } catch (e) {
        if (!cached) throw e; // keep serving the last good copy if the database blips
      }
      at = Date.now();
    }
    return cached;
  }
  return {
    all,
    invalidate() {
      cached = null;
    },
    async get(name) {
      return (await all()).find((f) => f.name === name) || null;
    },
    /** Ready functions whose storage trigger matches this object. */
    async matching(bucket, key) {
      return (await all()).filter(
        (f) =>
          f.status === 'ready' &&
          f.trigger.type === 'storage' &&
          f.trigger.bucket === bucket &&
          key.startsWith(f.trigger.prefix || '') &&
          key.endsWith(f.trigger.suffix || ''),
      );
    },
  };
}
