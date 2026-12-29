// Process-local SQLite connection. Never carry an open handle across fork.
#include <sqlite3.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/statvfs.h>

static sqlite3 *db;
static sqlite3_stmt *cursor;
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
}
void ko_catalog_close(void) {
    ko_end_scan();
    sqlite3_close(db);
    db = NULL;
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
              "CREATE TABLE IF NOT EXISTS destinations(id TEXT PRIMARY KEY);"))
        return -1;
    sqlite3_stmt *s;
    if (!prepare(&s, "SELECT (SELECT user_version FROM pragma_user_version)=0 OR EXISTS(SELECT 1 FROM pending)")) return -1;
    int rebuild = sqlite3_step(s) == SQLITE_ROW ? sqlite3_column_int(s, 0) : -1;
    sqlite3_finalize(s);
    return rebuild;
}
int ko_rebuild(int start) {
    if (start)
        return exec("BEGIN IMMEDIATE; DELETE FROM objects; DELETE FROM usage;");
    // A crash can leave a published rename without a matching replication event.
    return exec("INSERT OR REPLACE INTO queue(bucket,key) SELECT bucket,key FROM pending;"
                "DELETE FROM pending; PRAGMA user_version=1; COMMIT;");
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
    if (!finish(s)) goto fail;
    if (!prepare(&s, "INSERT OR REPLACE INTO queue(bucket,key) VALUES(?1,?2)")) goto fail;
    text(s,1,b,bn); text(s,2,k,kn);
    if (!finish(s) || !exec("COMMIT")) goto fail;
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
    if (!prepare(&s, "DELETE FROM destinations WHERE id<>?1")) goto fail;
    text(s,1,id,n);
    if (!finish(s)) goto fail;
    if (!prepare(&s, "INSERT OR IGNORE INTO destinations VALUES(?1)")) goto fail;
    text(s,1,id,n);
    if (!finish(s)) goto fail;
    if ((sqlite3_changes(db) || getenv("KOOLER_RESYNC")) &&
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
    if (!prepare(&s, "DELETE FROM queue WHERE seq=?1")) return 0;
    sqlite3_bind_int64(s,1,seq);
    return finish(s);
}
int64_t ko_backlog(void) {
    sqlite3_stmt *s;
    if (!prepare(&s, "SELECT count(*) FROM queue")) return -1;
    sqlite3_int64 n = sqlite3_step(s) == SQLITE_ROW ? sqlite3_column_int64(s,0) : -1;
    sqlite3_finalize(s);
    return n;
}

int ko_ack_key(const char *b,size_t bn,const char *k,size_t kn) {
    sqlite3_stmt *s;
    if (!prepare(&s,"DELETE FROM queue WHERE bucket=?1 AND key=?2")) return 0;
    text(s,1,b,bn); text(s,2,k,kn);
    return finish(s);
}
