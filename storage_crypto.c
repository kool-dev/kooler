// Keep key material and the OpenSSL contexts inside the native boundary.
#include <fcntl.h>
#include <limits.h>
#include <openssl/evp.h>
#include <openssl/hmac.h>
#include <openssl/rand.h>
#include <stdlib.h>
#include <sys/stat.h>
#include <unistd.h>

static unsigned char master[32];
static int enabled;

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
int ko_salt(unsigned char *out, size_t len) {
    return enabled && len == 32 && RAND_bytes(out, 32) == 1;
}

// The tag follows the ciphertext. AAD-only mode produces just the tag.
int ko_gcm(const unsigned char *salt, size_t sn, const unsigned char *iv, size_t ivn,
           const unsigned char *input, size_t len, unsigned char *out, size_t cap,
           int aad, int encrypt) {
    if (!enabled || sn != 32 || ivn != 12 || len > INT_MAX || (!encrypt && len < 16))
        return 0;
    size_t n = encrypt ? len : len - 16;
    size_t written = aad ? 0 : n;
    if (cap != written + (encrypt ? 16 : 0)) return 0;
    unsigned char key[32], tail[16];
    EVP_CIPHER_CTX *ctx = EVP_CIPHER_CTX_new();
    int used, final;
    int ok = ctx && HMAC(EVP_sha256(), master, 32, salt, sn, key, NULL) &&
             EVP_CipherInit_ex(ctx, EVP_aes_256_gcm(), NULL, key, iv, encrypt) &&
             EVP_CipherUpdate(ctx, aad ? NULL : out, &used, input, (int)n) &&
             (aad || used == (int)n) &&
             (encrypt || EVP_CIPHER_CTX_ctrl(ctx, EVP_CTRL_GCM_SET_TAG, 16, (void *)(input + n))) &&
             EVP_CipherFinal_ex(ctx, tail, &final) > 0 && final == 0 &&
             (!encrypt || EVP_CIPHER_CTX_ctrl(ctx, EVP_CTRL_GCM_GET_TAG, 16, out + written));
    EVP_CIPHER_CTX_free(ctx);
    OPENSSL_cleanse(key, sizeof key);
    if (!ok && cap) OPENSSL_cleanse(out, cap);
    return ok;
}
