// Process-local SQLite connection. Never carry an open handle across fork.
#include <sqlite3.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/statvfs.h>

static sqlite3 *db;
static sqlite3_stmt *cursor;
static sqlite3 *inventory;
static sqlite3_int64 quota;

static int exec(const char *sql) {
    int rc = sqlite3_exec(db, sql, NULL, NULL, NULL);
    if (rc != SQLITE_OK) fprintf(stderr, "catalog: %s\n", sqlite3_errmsg(db));
    return rc == SQLITE_OK;
}
static int prepare(sqlite3_stmt **s, const char *sql) {
    return sqlite3_prepare_v2(db, sql, -1, s, NULL) == SQLITE_OK;
}
static int text(sqlite3_stmt *s, int pos, const char *value, size_t len) {
    return sqlite3_bind_text64(s, pos, value ? value : "", len, SQLITE_TRANSIENT, SQLITE_UTF8) == SQLITE_OK;
}
static int finish(sqlite3_stmt *s) {
    int ok = sqlite3_step(s) == SQLITE_DONE;
    sqlite3_finalize(s);
    return ok;
}
void ko_end_scan(void) {
    sqlite3_finalize(cursor);
    cursor = NULL;
    if (inventory) {
        sqlite3_close(inventory);
        inventory = NULL;
    }
}

// Verification and backup may run alongside the server or maintenance.
// Use a separate read-only snapshot and never create a missing catalog.
int ko_inventory(const char *filename, size_t n) {
    ko_end_scan();
    char *path = strndup(filename,n);
    if (!path) return 0;
    int rc = sqlite3_open_v2(path,&inventory,SQLITE_OPEN_READONLY,NULL);
    free(path);
    if (rc != SQLITE_OK) return 0;
    sqlite3_busy_timeout(inventory,30000);
    if (sqlite3_exec(inventory,"PRAGMA trusted_schema=OFF; BEGIN",NULL,NULL,NULL) != SQLITE_OK) return 0;
    sqlite3_stmt *s;
    if (sqlite3_prepare_v2(inventory,"SELECT NOT EXISTS(SELECT 1 FROM pending) AND "
                            "(SELECT quick_check FROM pragma_quick_check LIMIT 1)='ok'",-1,&s,NULL) != SQLITE_OK) return 0;
    int clean = sqlite3_step(s) == SQLITE_ROW && sqlite3_column_int(s,0);
    sqlite3_finalize(s);
    return clean && sqlite3_prepare_v2(inventory,
        "SELECT bucket||char(10)||meta FROM objects ORDER BY bucket,key",-1,&cursor,NULL) == SQLITE_OK;
}
void ko_catalog_close(void) {
    ko_end_scan();
    sqlite3_close(db);
    db = NULL;
}
// Install once in the shared catalog. SQLite refreshes the schema for every
// worker, including ones already serving requests when the first sender starts.
// Removing an intent commits a mutation, both normally and during recovery.
static int enable_replication(void) {
    return exec("CREATE TRIGGER IF NOT EXISTS queue_commit AFTER DELETE ON pending BEGIN "
                "DELETE FROM receipts WHERE bucket=OLD.bucket AND key=OLD.key;"
                "INSERT OR REPLACE INTO queue(bucket,key) VALUES(OLD.bucket,OLD.key); END;");
}
int ko_queue_enabled(void) {
    sqlite3_stmt *s;
    if (!prepare(&s,"SELECT EXISTS(SELECT 1 FROM sqlite_schema WHERE type='trigger' AND name='queue_commit')")) return -1;
    int enabled = sqlite3_step(s)==SQLITE_ROW ? sqlite3_column_int(s,0) : -1;
    sqlite3_finalize(s);
    return enabled;
}
int ko_catalog(const char *filename, size_t n, uint64_t max_bytes, int setup) {
    char *path = strndup(filename, n);
    if (!path) return -1;
    int rc = sqlite3_open_v2(path, &db, SQLITE_OPEN_READWRITE | SQLITE_OPEN_CREATE, NULL);
    free(path);
    if (rc != SQLITE_OK) return -1;
    sqlite3_busy_timeout(db, 30000);
    quota = max_bytes;
    if (!exec("PRAGMA synchronous=FULL; PRAGMA trusted_schema=OFF;")) return -1;
    if (!setup) return 0;
    if (!exec("PRAGMA journal_mode=WAL;"
              "CREATE TABLE IF NOT EXISTS objects(bucket TEXT,key TEXT,meta TEXT NOT NULL,size INTEGER NOT NULL,"
              "PRIMARY KEY(bucket,key)) WITHOUT ROWID;"
              "CREATE TABLE IF NOT EXISTS pending(bucket TEXT,key TEXT,growth INTEGER NOT NULL,PRIMARY KEY(bucket,key)) WITHOUT ROWID;"
              "CREATE TABLE IF NOT EXISTS usage(bucket TEXT PRIMARY KEY,bytes INTEGER NOT NULL);"
              "CREATE TABLE IF NOT EXISTS queue(seq INTEGER PRIMARY KEY AUTOINCREMENT,bucket TEXT,key TEXT,UNIQUE(bucket,key));"
              "CREATE TABLE IF NOT EXISTS receipts(bucket TEXT,key TEXT,peer TEXT,"
              "PRIMARY KEY(bucket,key,peer)) WITHOUT ROWID;"
              "CREATE TABLE IF NOT EXISTS destinations(id TEXT PRIMARY KEY);"))
        return -1;
    sqlite3_stmt *s;
    // Preserve tracking for upgraded stores with outstanding work, even if
    // this process was restarted without peer credentials.
    if (!prepare(&s, "SELECT EXISTS(SELECT 1 FROM destinations) OR EXISTS(SELECT 1 FROM queue) "
                     "OR EXISTS(SELECT 1 FROM receipts)")) return -1;
    int tracked = sqlite3_step(s)==SQLITE_ROW ? sqlite3_column_int(s,0) : -1;
    sqlite3_finalize(s);
    if (tracked < 0 || ((tracked || setup == 2) && !enable_replication())) return -1;
    if (!prepare(&s, "SELECT (SELECT user_version FROM pragma_user_version)=0 OR EXISTS(SELECT 1 FROM pending)")) return -1;
    int rebuild = sqlite3_step(s) == SQLITE_ROW ? sqlite3_column_int(s, 0) : -1;
    sqlite3_finalize(s);
    return rebuild;
}
int ko_rebuild(int start) {
    if (start)
        return exec("BEGIN IMMEDIATE; DELETE FROM objects; DELETE FROM usage;");
    // A crash can leave a published rename without a matching replication event.
    return exec("DELETE FROM pending; PRAGMA user_version=1; COMMIT;");
}

// Durably record intent before changing an inode. Competing reservations count
// against the same bucket quota, including when replacing an existing key.
int ko_reserve(const char *b, size_t bn, const char *k, size_t kn, uint64_t bytes) {
    if (!exec("BEGIN IMMEDIATE")) return -1;
    sqlite3_stmt *s = NULL;
    const char *sql =
        "INSERT OR REPLACE INTO pending(bucket,key,growth) VALUES(?1,?2,"
        "max(0,?3-coalesce((SELECT size FROM objects WHERE bucket=?1 AND key=?2),0)))";
    if (!prepare(&s, sql)) goto fail;
    text(s,1,b,bn); text(s,2,k,kn); sqlite3_bind_int64(s,3,bytes);
    if (!finish(s)) goto fail;
    if (quota && bytes) {
        if (!prepare(&s, "SELECT coalesce((SELECT bytes FROM usage WHERE bucket=?1),0)+"
                         "coalesce(sum(growth),0) FROM pending WHERE bucket=?1")) goto fail;
        text(s,1,b,bn);
        int rc = sqlite3_step(s);
        sqlite3_int64 used = sqlite3_column_int64(s,0);
        sqlite3_finalize(s);
        if (rc != SQLITE_ROW) goto fail;
        if (used > quota) { exec("ROLLBACK"); return 0; }
    }
    if (exec("COMMIT")) return 1;
fail:
    exec("ROLLBACK");
    return -1;
}

int ko_record(const char *b, size_t bn, const char *k, size_t kn,
              const char *meta, size_t mn, uint64_t bytes, int rebuilding) {
    sqlite3_stmt *s;
    if (!rebuilding && !exec("BEGIN IMMEDIATE")) return 0;
    if (!prepare(&s, "INSERT INTO usage(bucket,bytes) VALUES(?1,?3-coalesce("
                     "(SELECT size FROM objects WHERE bucket=?1 AND key=?2),0)) "
                     "ON CONFLICT(bucket) DO UPDATE SET bytes=bytes+excluded.bytes")) goto fail;
    text(s,1,b,bn); text(s,2,k,kn); sqlite3_bind_int64(s,3,bytes);
    if (!finish(s)) goto fail;
    if (!prepare(&s, mn ? "INSERT OR REPLACE INTO objects VALUES(?1,?2,?3,?4)" :
                           "DELETE FROM objects WHERE bucket=?1 AND key=?2")) goto fail;
    text(s,1,b,bn); text(s,2,k,kn);
    if (mn) { text(s,3,meta,mn); sqlite3_bind_int64(s,4,bytes); }
    if (!finish(s)) goto fail;
    if (rebuilding) return 1;
    if (!prepare(&s, "DELETE FROM pending WHERE bucket=?1 AND key=?2")) goto fail;
    text(s,1,b,bn); text(s,2,k,kn);
    if (!finish(s) || sqlite3_changes(db) != 1 || !exec("COMMIT")) goto fail;
    return 1;
fail:
    exec("ROLLBACK");
    return 0;
}

// Seek by the composite primary key. The Blood caller stops after one page
// and skips whole common-prefix subtrees with a new lower bound.
int ko_scan(const char *bucket, size_t bn, const char *prefix, size_t pn,
            const char *after, size_t an) {
    ko_end_scan();
    if (!prepare(&cursor, "SELECT meta FROM objects WHERE bucket=?1 AND key>=?2 AND key>?3 ORDER BY key")) return 0;
    return text(cursor,1,bucket,bn) && text(cursor,2,prefix,pn) && text(cursor,3,after,an);
}
int ko_skip(const char *bucket, size_t bn, const char *prefix, size_t pn) {
    // The byte 0xff sorts above every possible UTF-8 continuation or lead byte.
    ko_end_scan();
    if (!prepare(&cursor, "SELECT meta FROM objects WHERE bucket=?1 AND key>?2||x'ff' ORDER BY key")) return 0;
    return text(cursor,1,bucket,bn) && text(cursor,2,prefix,pn);
}
int ko_next(char *out, size_t cap) {
    int rc = sqlite3_step(cursor);
    if (rc == SQLITE_DONE) return 0;
    if (rc != SQLITE_ROW) return -1;
    int n = sqlite3_column_bytes(cursor,0);
    if (n <= 0 || (size_t)n > cap) return -1;
    memcpy(out, sqlite3_column_text(cursor,0), n);
    return n;
}
uint64_t ko_free(int fd) {
    struct statvfs s;
    if (fstatvfs(fd, &s)) return 0;
    return s.f_bavail * s.f_frsize;
}

// A changed peer set gets a one-time backfill. Subsequent runs seek by
// sequence number. ACKs identify a specific change, never a later overwrite.
int ko_seed(const char *id, size_t n) {
    sqlite3_stmt *s;
    if (!exec("BEGIN IMMEDIATE")) return 0;
    if (!enable_replication()) goto fail;
    if (!prepare(&s, "DELETE FROM destinations WHERE id NOT IN (SELECT value FROM json_each(?1))")) goto fail;
    text(s,1,id,n);
    if (!finish(s)) goto fail;
    if (sqlite3_changes(db)) {
        if (!prepare(&s, "DELETE FROM receipts WHERE peer NOT IN (SELECT value FROM json_each(?1))")) goto fail;
        text(s,1,id,n);
        if (!finish(s)) goto fail;
    }
    if (!prepare(&s, "INSERT OR IGNORE INTO destinations SELECT value FROM json_each(?1)")) goto fail;
    text(s,1,id,n);
    if (!finish(s)) goto fail;
    int added = sqlite3_changes(db);
    const char *reset = getenv("KOOLER_RESYNC");
    int resync = reset && !strcmp(reset,"1");
    if (resync && !exec("DELETE FROM receipts")) goto fail;
    if ((added || resync) &&
        !exec("INSERT OR IGNORE INTO queue(bucket,key) SELECT bucket,key FROM objects")) goto fail;
    if (exec("COMMIT")) return 1;
fail:
    exec("ROLLBACK");
    return 0;
}
int ko_changes(uint64_t after, char *out, size_t cap) {
    if (!prepare(&cursor, "SELECT json_object('seq',seq,'bucket',bucket,'key',key) "
                          "FROM queue WHERE seq>?1 ORDER BY seq LIMIT 1")) return -1;
    sqlite3_bind_int64(cursor,1,after);
    int n = ko_next(out,cap);
    ko_end_scan();
    return n;
}
int ko_ack(uint64_t seq) {
    sqlite3_stmt *s;
    if (!exec("BEGIN IMMEDIATE")) return 0;
    if (!prepare(&s, "DELETE FROM receipts WHERE (bucket,key) IN "
                     "(SELECT bucket,key FROM queue q WHERE seq=?1 AND NOT EXISTS "
                     "(SELECT 1 FROM objects o WHERE o.bucket=q.bucket AND o.key=q.key))")) goto fail;
    sqlite3_bind_int64(s,1,seq);
    if (!finish(s)) goto fail;
    if (!prepare(&s, "DELETE FROM queue WHERE seq=?1")) goto fail;
    sqlite3_bind_int64(s,1,seq);
    if (finish(s) && exec("COMMIT")) return 1;
fail:
    exec("ROLLBACK");
    return 0;
}
int64_t ko_backlog(void) {
    sqlite3_stmt *s;
    if (!prepare(&s, "SELECT count(*) FROM queue")) return -1;
    sqlite3_int64 n = sqlite3_step(s) == SQLITE_ROW ? sqlite3_column_int64(s,0) : -1;
    sqlite3_finalize(s);
    return n;
}

// A missing file is not proof of deletion. Only replicate a catalog state
// with no in-flight write and, for queued work, the expected sequence.
int ko_replica_state(const char *b,size_t bn,const char *k,size_t kn,uint64_t seq,
                     char *out,size_t cap) {
    sqlite3_stmt *s;
    if (!prepare(&s, "SELECT (SELECT meta FROM objects WHERE bucket=?1 AND key=?2) "
                     "WHERE (SELECT user_version FROM pragma_user_version)=1 "
                     "AND NOT EXISTS(SELECT 1 FROM pending WHERE bucket=?1 AND key=?2) "
                     "AND coalesce((SELECT seq FROM queue WHERE bucket=?1 AND key=?2),0)=?3")) return -1;
    int n = -1;
    if (text(s,1,b,bn) && text(s,2,k,kn) && sqlite3_bind_int64(s,3,seq)==SQLITE_OK &&
        sqlite3_step(s)==SQLITE_ROW) {
        if (sqlite3_column_type(s,0)==SQLITE_NULL) n = 0;
        else {
            const unsigned char *meta = sqlite3_column_text(s,0);
            int len = sqlite3_column_bytes(s,0);
            if (meta && len > 0 && (size_t)len <= cap) {
                memcpy(out,meta,len);
                n = len;
            }
        }
    }
    sqlite3_finalize(s);
    return n;
}

int64_t ko_sequence(const char *b,size_t bn,const char *k,size_t kn) {
    sqlite3_stmt *s;
    if (!prepare(&s,"SELECT seq FROM queue WHERE bucket=?1 AND key=?2")) return -1;
    text(s,1,b,bn); text(s,2,k,kn);
    int rc = sqlite3_step(s);
    int64_t seq = rc == SQLITE_ROW ? sqlite3_column_int64(s,0) : (rc == SQLITE_DONE ? 0 : -1);
    sqlite3_finalize(s);
    return seq;
}

// A newer write may replace the queue entry during network I/O. A receipt
// must only be attached to the exact generation sent to this destination.
int ko_receipt(uint64_t seq,const char *id,size_t n,int store) {
    sqlite3_stmt *s;
    if (!prepare(&s,store ?
        "INSERT OR IGNORE INTO receipts SELECT bucket,key,?2 FROM queue WHERE seq=?1" :
        "SELECT EXISTS(SELECT 1 FROM queue JOIN receipts USING(bucket,key) WHERE seq=?1 AND peer=?2)"))
        return -1;
    sqlite3_bind_int64(s,1,seq);
    text(s,2,id,n);
    if (!store) {
        int found = sqlite3_step(s)==SQLITE_ROW ? sqlite3_column_int(s,0) : -1;
        sqlite3_finalize(s);
        return found;
    }
    return finish(s);
}
