// Queue the same per-bookmark work as Karakeep's admin reindexAllBookmarks operation.
// Run with tsx from apps/workers, using the target service's DATA_DIR and queue settings.
import Database from 'better-sqlite3';
import { prepareQueue, triggerSearchReindex } from '@karakeep/shared-server';
async function main() {
const db = new Database(`${process.env.DATA_DIR}/db.db`, { readonly: true });
await prepareQueue();
const rows = db.prepare('SELECT id FROM bookmarks').all() as { id: string }[];
for (const row of rows) await triggerSearchReindex(row.id);
db.close();
console.log(`Queued ${rows.length} migrated bookmarks for indexing`);
process.exit(0);
}
main().catch(error => { console.error(error); process.exit(1); });
