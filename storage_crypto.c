// One sequential staging writer per prefork worker. Published files are
// immutable. Each file gets a fresh salt and its own AES-256-GCM key.
#include <errno.h>
#include <fcntl.h>
#include <openssl/evp.h>
#include <openssl/hmac.h>
#include <openssl/rand.h>
#include <stdint.h>
#include <stdlib.h>
#include <string.h>
#include <sys/stat.h>
#include <unistd.h>

enum { HEADER = 16384, BLOCK = 65536, TAG = 16, SALT = 32, PREFIX = HEADER - SALT - TAG };
static unsigned char master[32];
static int enabled;
static struct {
    unsigned char key[32], plain[BLOCK];
    uint64_t index;
    size_t used;
    int fd;
} writer;

int ko_crypto_init(unsigned char *id, size_t cap) {
    const char *path = getenv("KOOLER_SSE_KEY_FILE");
    if (!path)
        return 0;
    int fd = open(path, O_RDONLY | O_CLOEXEC | O_NONBLOCK);
    if (fd < 0)
        return -1;
    struct stat st;
    int ok = cap == 32 && !fstat(fd, &st) && S_ISREG(st.st_mode) && st.st_size == 32 &&
             read(fd, master, 32) == 32;
    close(fd);
    if (!ok || !HMAC(EVP_sha256(), master, 32, (unsigned char *)"Kooler key ID", 13, id, NULL))
        return -1;
    enabled = 1;
    return 1;
}
int ko_encrypted(void) { return enabled; }

static int derive(const unsigned char *salt, unsigned char *key) {
    return enabled && HMAC(EVP_sha256(), master, 32, salt, SALT, key, NULL) != NULL;
}
static int exact(int fd, unsigned char *p, size_t n, off_t at, int writing) {
    while (n) {
        ssize_t got = writing ? pwrite(fd, p, n, at) : pread(fd, p, n, at);
        if (got < 0 && errno == EINTR)
            continue;
        if (got <= 0)
            return 0;
        p += got;
        at += got;
        n -= got;
    }
    return 1;
}

// Nonce 0xffffffffffffffff authenticates the metadata as associated data.
// All other nonces identify fixed-size records, starting at zero.
static int gcm(const unsigned char *key, uint64_t index, unsigned char *in, int len,
               unsigned char *out, unsigned char *tag, int encrypt) {
    unsigned char iv[12] = {0}, tail[16];
    for (int i = 0; i < 8; i++)
        iv[11 - i] = index >> (8 * i);
    EVP_CIPHER_CTX *ctx = EVP_CIPHER_CTX_new();
    int n;
    int ok = ctx && EVP_CipherInit_ex(ctx, EVP_aes_256_gcm(), NULL, key, iv, encrypt) &&
             EVP_CipherUpdate(ctx, out, &n, in, len) &&
             (encrypt || EVP_CIPHER_CTX_ctrl(ctx, EVP_CTRL_GCM_SET_TAG, TAG, tag)) &&
             EVP_CipherFinal_ex(ctx, tail, &n) > 0 &&
             (!encrypt || EVP_CIPHER_CTX_ctrl(ctx, EVP_CTRL_GCM_GET_TAG, TAG, tag));
    EVP_CIPHER_CTX_free(ctx);
    return ok;
}

int ko_stage_begin(int fd) {
    OPENSSL_cleanse(&writer, sizeof writer);
    writer.fd = fd;
    unsigned char salt[SALT], marker = '!';
    return RAND_bytes(salt, SALT) && derive(salt, writer.key) && exact(fd, &marker, 1, 0, 1) &&
           exact(fd, salt, SALT, PREFIX, 1);
}
int ko_stage_flush(int fd) {
    if (fd != writer.fd)
        return 0;
    if (!writer.used)
        return 1;
    unsigned char data[BLOCK + TAG];
    if (!gcm(writer.key, writer.index, writer.plain, writer.used, data, data + writer.used, 1) ||
        !exact(fd, data, writer.used + TAG, HEADER + writer.index * (BLOCK + TAG), 1))
        return 0;
    writer.index++;
    OPENSSL_cleanse(writer.plain, writer.used);
    writer.used = 0;
    return 1;
}
int ko_stage_write(int fd, const unsigned char *p, size_t len) {
    if (fd != writer.fd)
        return 0;
    while (len) {
        size_t n = BLOCK - writer.used;
        if (n > len)
            n = len;
        memcpy(writer.plain + writer.used, p, n);
        writer.used += n;
        p += n;
        len -= n;
        if (writer.used == BLOCK && !ko_stage_flush(fd))
            return 0;
    }
    return 1;
}

int ko_seal(int fd, const unsigned char *json, size_t len) {
    unsigned char header[HEADER] = {'!'}, key[32];
    if (len + 2 > PREFIX || !exact(fd, header + PREFIX, SALT, PREFIX, 0) ||
        !derive(header + PREFIX, key))
        return 0;
    memcpy(header + 1, json, len);
    header[1 + len] = '\n';
    int ok = gcm(key, UINT64_MAX, header, HEADER - TAG, NULL, header + HEADER - TAG, 1) &&
             exact(fd, header, HEADER, 0, 1);
    OPENSSL_cleanse(key, 32);
    return ok;
}
int ko_check_header(const unsigned char *header, size_t len) {
    unsigned char key[32];
    if (len != HEADER || !derive(header + PREFIX, key))
        return 0;
    int ok = gcm(key, UINT64_MAX, (unsigned char *)header, HEADER - TAG, NULL,
                 (unsigned char *)header + HEADER - TAG, 0);
    OPENSSL_cleanse(key, 32);
    return ok;
}

// Offsets are logical, including the original 16 KiB metadata area. Never
// return plaintext from a block until OpenSSL has verified its tag.
ssize_t ko_payload_read(int fd, uint64_t at, unsigned char *out, size_t len) {
    unsigned char marker;
    if (!exact(fd, &marker, 1, 0, 0))
        return -1;
    if (marker != '!')
        return pread(fd, out, len, at);
    unsigned char salt[SALT], key[32], data[BLOCK + TAG];
    struct stat st;
    if (at < HEADER || fstat(fd, &st) || !exact(fd, salt, SALT, PREFIX, 0) || !derive(salt, key))
        return -1;
    size_t done = 0;
    while (done < len) {
        uint64_t index = (at - HEADER) / BLOCK, skip = (at - HEADER) % BLOCK;
        uint64_t pos = HEADER + index * (BLOCK + TAG);
        if (pos + TAG >= (uint64_t)st.st_size)
            goto fail;
        size_t n = st.st_size - pos - TAG;
        if (n > BLOCK)
            n = BLOCK;
        if (skip >= n || !exact(fd, data, n + TAG, pos, 0) ||
            !gcm(key, index, data, n, data, data + n, 0))
            goto fail;
        n -= skip;
        if (n > len - done)
            n = len - done;
        memcpy(out + done, data + skip, n);
        done += n;
        at += n;
    }
    OPENSSL_cleanse(key, 32);
    OPENSSL_cleanse(data, sizeof data);
    return done;
fail:
    OPENSSL_cleanse(key, 32);
    OPENSSL_cleanse(data, sizeof data);
    errno = EIO;
    return -1;
}
