// Exercise the at-rest format directly, under AddressSanitizer and UBSan.
// Build and run with `make native-test`.
#include <fcntl.h>
#include <openssl/rand.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/stat.h>
#include <unistd.h>

int ko_crypto_init(unsigned char *id, size_t cap);
int ko_stage_begin(int fd);
int ko_stage_write(int fd, const unsigned char *p, size_t len);
int ko_stage_flush(int fd);
int ko_seal(int fd, const unsigned char *json, size_t len);
int ko_check_header(const unsigned char *header, size_t len);
ssize_t ko_payload_read(int fd, uint64_t at, unsigned char *out, size_t len);

enum { HEADER = 16384, BLOCK = 65536, TAG = 16, SALT_AT = HEADER - 48 };
#define CHECK(x) do { if (!(x)) { fprintf(stderr, "line %d: %s\n", __LINE__, #x); exit(1); } } while (0)

static void use_key(const char *path, int fresh, unsigned char *id) {
    unsigned char key[32];
    if (fresh) {
        int fd = open(path, O_CREAT | O_TRUNC | O_WRONLY, 0600);
        CHECK(fd >= 0 && RAND_bytes(key, 32) == 1 && write(fd, key, 32) == 32);
        close(fd);
    }
    setenv("KOOLER_SSE_KEY_FILE", path, 1);
    CHECK(ko_crypto_init(id, 32) == 1);
}

static int store(const char *path, const unsigned char *data, size_t n) {
    static const char json[] = "{\"key\":\"a\"}";
    int fd = open(path, O_CREAT | O_TRUNC | O_RDWR, 0600);
    CHECK(fd >= 0 && ko_stage_begin(fd));
    // Uneven writes cross block boundaries at different offsets.
    for (size_t at = 0, step = 1; at < n; step = step * 7 + 1) {
        size_t len = step < n - at ? step : n - at;
        CHECK(ko_stage_write(fd, data + at, len));
        at += len;
    }
    CHECK(ko_stage_flush(fd) && ko_seal(fd, (const unsigned char *)json, strlen(json)));
    return fd;
}

static int header_ok(int fd) {
    unsigned char header[HEADER];
    CHECK(pread(fd, header, HEADER, 0) == HEADER);
    return ko_check_header(header, HEADER);
}

static void flip(int fd, off_t at) {
    unsigned char b;
    CHECK(pread(fd, &b, 1, at) == 1);
    b ^= 1;
    CHECK(pwrite(fd, &b, 1, at) == 1);
}

int main(void) {
    enum { MAX = 3 * BLOCK + 7 };
    static unsigned char data[MAX], out[MAX], raw[HEADER + MAX + 4 * TAG], other[sizeof raw];
    static unsigned char first[BLOCK + TAG], second[BLOCK + TAG];
    unsigned char id[32], id2[32];
    CHECK(RAND_bytes(data, MAX) == 1);
    use_key("key-a", 1, id);

    const size_t sizes[] = {0, 1, BLOCK - 1, BLOCK, BLOCK + 1, 2 * BLOCK, MAX};
    for (size_t i = 0; i < sizeof sizes / sizeof *sizes; i++) {
        size_t n = sizes[i];
        int fd = store("object", data, n);
        struct stat st;
        CHECK(!fstat(fd, &st) && (size_t)st.st_size == HEADER + n + (n + BLOCK - 1) / BLOCK * TAG);
        CHECK(header_ok(fd));
        CHECK(!n || (ko_payload_read(fd, HEADER, out, n) == (ssize_t)n && !memcmp(out, data, n)));
        CHECK(ko_payload_read(fd, HEADER + n, out, 1) == -1);
        close(fd);
    }

    int fd = store("object", data, MAX);
    const size_t ranges[][2] = {{0, 1}, {BLOCK - 1, 2}, {BLOCK, BLOCK}, {BLOCK + 5, BLOCK * 2}, {MAX - 1, 1}};
    for (size_t i = 0; i < sizeof ranges / sizeof *ranges; i++) {
        size_t at = ranges[i][0], n = ranges[i][1];
        CHECK(ko_payload_read(fd, HEADER + at, out, n) == (ssize_t)n && !memcmp(out, data + at, n));
    }

    // Two files with identical contents share neither a key nor ciphertext.
    int twin = store("twin", data, MAX);
    CHECK(pread(fd, raw, sizeof raw, 0) == (ssize_t)sizeof raw);
    CHECK(pread(twin, other, sizeof other, 0) == (ssize_t)sizeof other);
    CHECK(memcmp(raw + SALT_AT, other + SALT_AT, 32));
    CHECK(memcmp(raw + HEADER, other + HEADER, 64));
    CHECK(!memmem(raw, sizeof raw, data, 32));

    // A changed bit anywhere in the header, salt, tags or payload is refused.
    const off_t header_bytes[] = {1, 100, SALT_AT, HEADER - 1};
    for (size_t i = 0; i < sizeof header_bytes / sizeof *header_bytes; i++) {
        flip(fd, header_bytes[i]);
        CHECK(!header_ok(fd));
        flip(fd, header_bytes[i]);
    }
    const off_t payload_bytes[] = {SALT_AT, HEADER, HEADER + BLOCK - 1, HEADER + BLOCK};
    for (size_t i = 0; i < sizeof payload_bytes / sizeof *payload_bytes; i++) {
        flip(fd, payload_bytes[i]);
        CHECK(ko_payload_read(fd, HEADER, out, 1) == -1);
        flip(fd, payload_bytes[i]);
    }
    CHECK(header_ok(fd) && ko_payload_read(fd, HEADER, out, 1) == 1);

    // Blocks cannot be reordered, moved between files or cut short.
    CHECK(pread(fd, first, sizeof first, HEADER) == (ssize_t)sizeof first);
    CHECK(pread(fd, second, sizeof second, HEADER + BLOCK + TAG) == (ssize_t)sizeof second);
    CHECK(pwrite(fd, second, sizeof second, HEADER) == (ssize_t)sizeof second);
    CHECK(ko_payload_read(fd, HEADER, out, 1) == -1);
    CHECK(pwrite(fd, other + HEADER, sizeof first, HEADER) == (ssize_t)sizeof first);
    CHECK(ko_payload_read(fd, HEADER, out, 1) == -1);
    CHECK(pwrite(fd, first, sizeof first, HEADER) == (ssize_t)sizeof first);
    CHECK(!ftruncate(fd, sizeof raw - 1) && ko_payload_read(fd, HEADER + MAX - 1, out, 1) == -1);
    close(fd);

    // The wrong key opens nothing; the right key still does.
    use_key("key-b", 1, id2);
    CHECK(memcmp(id, id2, 32) && !header_ok(twin) && ko_payload_read(twin, HEADER, out, 1) == -1);
    use_key("key-a", 0, id2);
    CHECK(!memcmp(id, id2, 32) && header_ok(twin) && ko_payload_read(twin, HEADER, out, MAX) == MAX);
    close(twin);

    // A key file of any other size is refused.
    int bad = open("short", O_CREAT | O_TRUNC | O_WRONLY, 0600);
    CHECK(bad >= 0 && write(bad, data, 31) == 31 && !close(bad));
    setenv("KOOLER_SSE_KEY_FILE", "short", 1);
    CHECK(ko_crypto_init(id, 32) == -1);
    puts("storage crypto: ok");
}
