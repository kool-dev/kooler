#include <openssl/ssl.h>
#include <openssl/err.h>
#include <signal.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>

// HA workers inherit only the configured context, never a session.
static SSL_CTX *context;
static SSL *session;
SSL_CTX *ko_peer_context(void);
int ko_tls_init(void) {
    if (getenv("KOOLER_EPOCH")) {
        context=ko_peer_context();
        return context ? 1 : -1;
    }
    const char *cert = getenv("KOOLER_TLS_CERT");
    const char *key = getenv("KOOLER_TLS_KEY");
    if (!cert && !key) return 0;
    if (!cert || !key) return -1;
    signal(SIGPIPE, SIG_IGN);
    context = SSL_CTX_new(TLS_server_method());
    if (!context || !SSL_CTX_set_min_proto_version(context, TLS1_2_VERSION)
        || SSL_CTX_use_certificate_chain_file(context, cert) != 1
        || SSL_CTX_use_PrivateKey_file(context, key, SSL_FILETYPE_PEM) != 1
        || SSL_CTX_check_private_key(context) != 1) {
        ERR_print_errors_fp(stderr);
        return -1;
    }
    SSL_CTX_set_options(context, SSL_OP_NO_RENEGOTIATION);
    return 1;
}
int ko_tls_accept(int fd) {
    if (!context) return 1;
    ERR_clear_error();
    session = SSL_new(context);
    return session && SSL_set_fd(session, fd) && SSL_accept(session) == 1;
}
int ko_tls_active(void) { return session != NULL; }
void ko_tls_close(void) {
    if (!session) return;
    SSL_shutdown(session);
    SSL_free(session);
    session = NULL;
}
int ko_tls_recv(unsigned char *buf, size_t size) {
    size_t bytes;
    return SSL_read_ex(session, buf, size, &bytes) ? (int)bytes : -1;
}
int ko_tls_pending(void) { return session && SSL_pending(session); }
int ko_tls_send(const unsigned char *buf, size_t n) {
    size_t sent;
    return !n || (SSL_write_ex(session, buf, n, &sent) && sent == n);
}

// Probe the local process using the configured leaf certificate as a pin.
int ko_tls_probe(int fd) {
    const char *cert = getenv("KOOLER_TLS_CERT");
    if (!cert) return 0;
    signal(SIGPIPE, SIG_IGN);
    SSL_CTX *ctx = SSL_CTX_new(TLS_client_method());
    if (!ctx) return -1;
    session = SSL_new(ctx);
    SSL_CTX_free(ctx);
    if (!session || !SSL_set_fd(session, fd) || SSL_connect(session) != 1) return -1;
    BIO *file = BIO_new_file(cert, "r");
    X509 *expected = file ? PEM_read_bio_X509(file, NULL, NULL, NULL) : NULL;
    X509 *actual = SSL_get0_peer_certificate(session);
    int ok = actual && expected && X509_cmp(actual, expected) == 0;
    X509_free(expected);
    BIO_free(file);
    return ok ? 1 : -1;
}
