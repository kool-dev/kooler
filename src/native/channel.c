// Linux process, socket and OpenSSL bindings for the Blood cluster service.
#define _GNU_SOURCE
#include <arpa/inet.h>
#include <errno.h>
#include <limits.h>
#include <netinet/tcp.h>
#include <openssl/err.h>
#include <openssl/ssl.h>
#include <signal.h>
#include <stdint.h>
#include <stdlib.h>
#include <string.h>
#include <sys/prctl.h>
#include <sys/wait.h>
#include <time.h>
#include <unistd.h>

uint64_t ko_millis(void) {
    struct timespec ts;
    if (clock_gettime(CLOCK_MONOTONIC, &ts))
        abort();
    return (uint64_t)ts.tv_sec * 1000 + ts.tv_nsec / 1000000;
}

int ko_child(const char *arg, size_t n, const char *dir, size_t dn, uint64_t epoch) {
    // The coordinator can have idle task-pool threads. Build argv and envp
    // before fork so the child never needs allocator or environment locks.
    char *cmd = strndup(arg, n), *path = NULL;
    char id[64];
    snprintf(id, sizeof id, "KOOLER_EPOCH=%llu", (unsigned long long)epoch);
    size_t count = 0;
    while (environ[count])
        count++;
    char **env = calloc(count + 3, sizeof *env);
    if (!cmd || !env || asprintf(&path, "KOOLER_DATA=%.*s", (int)dn, dir) < 0) {
        free(cmd);
        free(env);
        return -1;
    }
    size_t used = 0;
    for (size_t i = 0; i < count; i++)
        if (strncmp(environ[i], "KOOLER_DATA=", 12) && strncmp(environ[i], "KOOLER_EPOCH=", 13))
            env[used++] = environ[i];
    env[used++] = path;
    env[used] = id;
    char *argv[] = {"kooler", cmd, NULL};
    pid_t parent = getpid(), pid = fork();
    if (pid) {
        free(path);
        free(cmd);
        free(env);
        return pid;
    }
    if (prctl(PR_SET_PDEATHSIG, SIGKILL) || getppid() != parent)
        _exit(1);
    if (close_range(3, ~0U, 0))
        _exit(1);
    execve("/proc/self/exe", argv, env);
    _exit(1);
}
int ko_alive(int pid) {
    siginfo_t si = {0};
    return pid > 0 && waitid(P_PID, pid, &si, WNOHANG | WEXITED | WNOWAIT) == 0 && !si.si_pid;
}
void ko_reap(int pid) {
    if (pid <= 0)
        return;
    siginfo_t si = {0};
    if (waitid(P_PID, pid, &si, WNOHANG | WEXITED | WNOWAIT))
        return;
    if (!si.si_pid)
        kill(pid, SIGKILL);
    while (waitpid(pid, NULL, 0) < 0 && errno == EINTR) {
    }
}

static SSL_CTX *ctx;
// Incoming Raft, two outbound peer tasks, and a separate HTTPS mirror.
enum { MIRROR = 3 };
static SSL *channels[MIRROR + 1];
int ko_member(void) { return getenv("KOOLER_EPOCH") != NULL; }
SSL_CTX *ko_peer_context(void) {
    if (ctx)
        return ctx;
    signal(SIGPIPE, SIG_IGN);
    SSL_CTX *c = SSL_CTX_new(TLS_method());
    if (!c || !SSL_CTX_set_min_proto_version(c, TLS1_3_VERSION) ||
        !SSL_CTX_use_certificate_chain_file(c, "/peer/tls.crt") ||
        !SSL_CTX_use_PrivateKey_file(c, "/peer/tls.key", SSL_FILETYPE_PEM) ||
        !SSL_CTX_check_private_key(c) || !SSL_CTX_load_verify_locations(c, "/peer/tls.crt", NULL)) {
        SSL_CTX_free(c);
        return NULL;
    }
    SSL_CTX_set_verify(c, SSL_VERIFY_PEER | SSL_VERIFY_FAIL_IF_NO_PEER_CERT, NULL);
    SSL_CTX_set_num_tickets(c, 0);
    ctx = c;
    return c;
}
int ko_timeout(int fd, int ms) {
    struct timeval tv = {ms / 1000, (ms % 1000) * 1000};
    return !setsockopt(fd, SOL_SOCKET, SO_RCVTIMEO, &tv, sizeof tv) &&
           !setsockopt(fd, SOL_SOCKET, SO_SNDTIMEO, &tv, sizeof tv);
}
void ko_hangup(int slot) {
    if (slot < 0 || slot > MIRROR) return;
    if (channels[slot]) {
        if (slot != MIRROR) SSL_shutdown(channels[slot]);
        SSL_free(channels[slot]);
        channels[slot] = NULL;
    }
}
// SSL_set_fd borrows the descriptor; the Blood caller owns it throughout.
int ko_handshake(int fd, int outbound) {
    if (outbound < 0 || outbound > 2 || channels[outbound]) return 0;
    SSL_CTX *c = ko_peer_context();
    SSL *s = c ? SSL_new(c) : NULL;
    ERR_clear_error();
    setsockopt(fd, IPPROTO_TCP, TCP_NODELAY, &(int){1}, sizeof(int));
    if (!s || !SSL_set_fd(s, fd) || !SSL_set1_host(s, "kooler-peer") ||
        (outbound ? SSL_connect(s) : SSL_accept(s)) != 1 ||
        X509_cmp(SSL_get0_peer_certificate(s), SSL_CTX_get0_certificate(c))) {
        SSL_free(s);
        return 0;
    }
    channels[outbound] = s;
    return 1;
}
int ko_mirror_tls(const char *host, size_t len, int fd) {
    if (channels[MIRROR] || !len || len > 255 || memchr(host, 0, len)) return 0;
    char name[256];
    memcpy(name, host, len);
    name[len] = 0;
    signal(SIGPIPE, SIG_IGN);
    ERR_clear_error();
    SSL_CTX *c = SSL_CTX_new(TLS_client_method());
    if (!c) return 0;
    const char *ca = getenv("KOOLER_PEER_CA");
    SSL_CTX_set_verify(c, SSL_VERIFY_PEER, NULL);
    SSL *s = NULL;
    if (SSL_CTX_set_min_proto_version(c, TLS1_2_VERSION) &&
        (ca ? SSL_CTX_load_verify_locations(c, ca, NULL) : SSL_CTX_set_default_verify_paths(c)))
        s = SSL_new(c);
    SSL_CTX_free(c);
    if (!s || !SSL_set_fd(s, fd)) goto fail;
    unsigned char ip[16];
    if (inet_pton(AF_INET, name, ip) || inet_pton(AF_INET6, name, ip)) {
        if (!X509_VERIFY_PARAM_set1_ip_asc(SSL_get0_param(s), name)) goto fail;
    } else if (!SSL_set_tlsext_host_name(s, name) || !SSL_set1_host(s, name)) goto fail;
    if (SSL_connect(s) != 1) goto fail;
    channels[MIRROR] = s;
    return 1;
fail:
    SSL_free(s);
    return 0;
}

int ko_peer_pending(void) { return SSL_pending(channels[1]); }
int ko_channel_write(int slot, const void *data, size_t n) {
    if (slot < 0 || slot > MIRROR || !channels[slot] || n > INT_MAX) return -1;
    ERR_clear_error();
    return SSL_write(channels[slot], data, (int)n);
}
int ko_channel_read(int slot, void *data, size_t n) {
    if (slot < 0 || slot > MIRROR || !channels[slot] || n > INT_MAX) return -1;
    ERR_clear_error();
    int got = SSL_read(channels[slot], data, (int)n);
    if (got > 0) return got;
    return SSL_get_error(channels[slot], got) == SSL_ERROR_ZERO_RETURN ? 0 : -1;
}
