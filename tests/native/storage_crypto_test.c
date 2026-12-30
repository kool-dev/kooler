// Exercise the storage encryption primitive under AddressSanitizer and UBSan.
// Build and run with `make native-test`. The file format built on it is
// covered by the Blood tests and tests/storage_tamper_test.py.
#include <fcntl.h>
#include <openssl/rand.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>

int ko_crypto_init(unsigned char *id, size_t cap);
int ko_salt(unsigned char *out, size_t len);
int ko_gcm(const unsigned char *salt, size_t sn, const unsigned char *iv, size_t ivn,
           const unsigned char *input, size_t len, unsigned char *out, size_t cap,
           int aad, int encrypt);

enum { BLOCK = 65536, TAG = 16 };
#define CHECK(x) do { if (!(x)) { fprintf(stderr, "line %d: %s\n", __LINE__, #x); exit(1); } } while (0)

static void write_key(const char *path, size_t n) {
    unsigned char key[32];
    int fd = open(path, O_CREAT | O_TRUNC | O_WRONLY, 0600);
    CHECK(fd >= 0 && RAND_bytes(key, 32) == 1 && write(fd, key, n) == (ssize_t)n && !close(fd));
}
static int load_key(const char *path, unsigned char *id) {
    setenv("KOOLER_SSE_KEY_FILE", path, 1);
    return ko_crypto_init(id, 32);
}

int main(void) {
    unsigned char id[32], id2[32], salt[32], salt2[32], iv[12] = {0}, iv2[12] = {0};
    iv2[11] = 1;
    // Nothing works before a key is loaded.
    CHECK(!ko_salt(salt, 32));
    write_key("key-a", 32);
    write_key("key-b", 32);
    write_key("short", 31);
    CHECK(load_key("key-a", id) == 1);
    CHECK(ko_salt(salt, 32) && ko_salt(salt2, 32) && memcmp(salt, salt2, 32));

    const size_t sizes[] = {0, 1, 15, 16, 17, BLOCK - 1, BLOCK};
    for (size_t i = 0; i < sizeof sizes / sizeof *sizes; i++) {
        // Exact heap sizes let the sanitizer see any access past the end.
        size_t n = sizes[i];
        unsigned char *plain = malloc(n + 1), *sealed = malloc(n + TAG), *out = malloc(n + 1);
        CHECK(plain && sealed && out && RAND_bytes(plain, (int)n + 1) == 1);
        CHECK(ko_gcm(salt, 32, iv, 12, plain, n, sealed, n + TAG, 0, 1));
        CHECK(n < 16 || memcmp(plain, sealed, n));
        CHECK(ko_gcm(salt, 32, iv, 12, sealed, n + TAG, out, n, 0, 0) && !memcmp(plain, out, n));

        // Another position, file or key, or any changed bit, opens nothing.
        CHECK(!ko_gcm(salt, 32, iv2, 12, sealed, n + TAG, out, n, 0, 0));
        for (size_t k = 0; k < n; k++) CHECK(!out[k]);
        CHECK(!ko_gcm(salt2, 32, iv, 12, sealed, n + TAG, out, n, 0, 0));
        const size_t at[] = {0, n / 2, n, n + TAG - 1};
        for (size_t k = 0; k < sizeof at / sizeof *at; k++) {
            sealed[at[k]] ^= 1;
            CHECK(!ko_gcm(salt, 32, iv, 12, sealed, n + TAG, out, n, 0, 0));
            sealed[at[k]] ^= 1;
        }
        CHECK(load_key("key-b", id2) == 1 && memcmp(id, id2, 32));
        CHECK(!ko_gcm(salt, 32, iv, 12, sealed, n + TAG, out, n, 0, 0));
        CHECK(load_key("key-a", id2) == 1 && !memcmp(id, id2, 32));

        // Wrong buffer sizes are refused before anything is written.
        CHECK(!ko_gcm(salt, 32, iv, 12, plain, n, sealed, n + TAG - 1, 0, 1));
        CHECK(!ko_gcm(salt, 32, iv, 12, sealed, n + TAG, out, n + 1, 0, 0));
        CHECK(!ko_gcm(salt, 31, iv, 12, plain, n, sealed, n + TAG, 0, 1));
        CHECK(!ko_gcm(salt, 32, iv, 11, plain, n, sealed, n + TAG, 0, 1));
        free(plain);
        free(sealed);
        free(out);
    }

    // Header mode authenticates the bytes without encrypting them.
    unsigned char header[1024 + TAG];
    CHECK(RAND_bytes(header, 1024) == 1);
    CHECK(ko_gcm(salt, 32, iv, 12, header, 1024, header + 1024, TAG, 1, 1));
    CHECK(ko_gcm(salt, 32, iv, 12, header, sizeof header, id2, 0, 1, 0));
    header[512] ^= 1;
    CHECK(!ko_gcm(salt, 32, iv, 12, header, sizeof header, id2, 0, 1, 0));
    CHECK(!ko_gcm(salt, 32, iv, 12, header, TAG - 1, id2, 0, 1, 0));

    CHECK(load_key("short", id) == -1 && load_key("missing", id) == -1);
    puts("storage crypto: ok");
}
