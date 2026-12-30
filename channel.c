// Linux process, socket and OpenSSL bindings for the Blood cluster service.
#define _GNU_SOURCE
#include <arpa/inet.h>
#include <errno.h>
#include <fcntl.h>
#include <netdb.h>
#include <netinet/tcp.h>
#include <openssl/err.h>
#include <openssl/ssl.h>
#include <poll.h>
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
// Slot zero accepts the command; each scoped outbound task owns one slot.
static SSL *channels[3];
static int sockets[3] = {-1, -1, -1};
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
static void timeout(int fd, int ms) {
    struct timeval tv = {ms / 1000, (ms % 1000) * 1000};
    setsockopt(fd, SOL_SOCKET, SO_RCVTIMEO, &tv, sizeof tv);
    setsockopt(fd, SOL_SOCKET, SO_SNDTIMEO, &tv, sizeof tv);
}
void ko_hangup(int slot) {
    if (channels[slot]) {
        SSL_shutdown(channels[slot]);
        SSL_free(channels[slot]);
        channels[slot] = NULL;
    }
    if (sockets[slot] >= 0)
        close(sockets[slot]);
    sockets[slot] = -1;
}
static int handshake(int fd, int outbound, int ms) {
    SSL_CTX *c = ko_peer_context();
    SSL *s = c ? SSL_new(c) : NULL;
    ERR_clear_error();
    setsockopt(fd, IPPROTO_TCP, TCP_NODELAY, &(int){1}, sizeof(int));
    timeout(fd, ms > 1500 ? 1500 : ms);
    if (!s || !SSL_set_fd(s, fd) || !SSL_set1_host(s, "kooler-peer") ||
        (outbound ? SSL_connect(s) : SSL_accept(s)) != 1 ||
        X509_cmp(SSL_get0_peer_certificate(s), SSL_CTX_get0_certificate(c))) {
        SSL_free(s);
        close(fd);
        return 0;
    }
    channels[outbound] = s;
    sockets[outbound] = fd;
    timeout(fd, ms);
    return 1;
}
int ko_incoming(int fd) {
    int copy = dup(fd);
    return copy >= 0 && handshake(copy, 0, 1500);
}
static int dial_tcp(const char *name, int port, int ms, int family) {
    struct addrinfo hints = {.ai_family = family, .ai_socktype = SOCK_STREAM}, *res;
    char service[16];
    snprintf(service, sizeof service, "%d", port);
    if (getaddrinfo(name, service, &hints, &res))
        return -1;
    int fd = -1;
    uint64_t end = ko_millis() + ms;
    for (struct addrinfo *a = res; a; a = a->ai_next) {
        uint64_t now = ko_millis();
        if (now >= end) break;
        fd = socket(a->ai_family, SOCK_STREAM | SOCK_CLOEXEC, 0);
        if (fd < 0) continue;
        timeout(fd, end - now);
        if (!connect(fd, a->ai_addr, a->ai_addrlen)) break;
        close(fd);
        fd = -1;
    }
    freeaddrinfo(res);
    return fd;
}
int ko_dial(const char *host, size_t len, int port, int ms, int slot) {
    if (slot < 1 || slot > 2 || channels[slot])
        return 0;
    char *name = strndup(host, len);
    if (!name) return 0;
    int fd = dial_tcp(name, port, ms > 400 ? 400 : ms, AF_INET);
    free(name);
    return fd >= 0 && handshake(fd, slot, ms);
}
static int exact(SSL *s, void *buf, size_t n, int writing) {
    while (n) {
        size_t amount = 0;
        ERR_clear_error();
        if (!(writing ? SSL_write_ex(s, buf, n, &amount) : SSL_read_ex(s, buf, n, &amount)) || !amount)
            return 0;
        n -= amount;
        buf = (char *)buf + amount;
    }
    return 1;
}
int ko_peer_write(int slot, const void *data, size_t n) {
    return slot >= 0 && slot < 3 && channels[slot] && exact(channels[slot], (void *)data, n, 1);
}
int ko_peer_read(int slot, void *data, size_t n) {
    return slot >= 0 && slot < 3 && channels[slot] && exact(channels[slot], data, n, 0);
}

// A worker can hold an incoming TLS session during a synchronous mirror
// write. Keep the outbound socket separate from it and the Raft channels.
static int outbound = -1;
static SSL *client;
void ko_out_close(void) {
    SSL_free(client);
    client = NULL;
    if (outbound >= 0) close(outbound);
    outbound = -1;
}
int ko_out_open(const char *host, size_t len, int port, int secure) {
    if (outbound >= 0 || !len || len > 255 || memchr(host, 0, len)) return 0;
    char name[256];
    memcpy(name, host, len);
    name[len] = 0;
    outbound = dial_tcp(name, port, 5000, AF_UNSPEC);
    if (outbound < 0) return 0;
    if (secure) {
        signal(SIGPIPE, SIG_IGN);
        ERR_clear_error();
        SSL_CTX *c = SSL_CTX_new(TLS_client_method());
        const char *ca = getenv("KOOLER_PEER_CA");
        if (!c) goto fail;
        SSL_CTX_set_verify(c, SSL_VERIFY_PEER, NULL);
        if (SSL_CTX_set_min_proto_version(c, TLS1_2_VERSION) &&
            (ca ? SSL_CTX_load_verify_locations(c, ca, NULL) : SSL_CTX_set_default_verify_paths(c)))
            client = SSL_new(c);
        SSL_CTX_free(c);
        if (!client || !SSL_set_fd(client, outbound)) goto fail;
        unsigned char ip[16];
        if (inet_pton(AF_INET, name, ip) || inet_pton(AF_INET6, name, ip)) {
            if (!X509_VERIFY_PARAM_set1_ip_asc(SSL_get0_param(client), name)) goto fail;
        } else if (!SSL_set_tlsext_host_name(client, name) || !SSL_set1_host(client, name)) goto fail;
        if (SSL_connect(client) != 1) goto fail;
    }
    timeout(outbound, 30000);
    return 1;
fail:
    ko_out_close();
    return 0;
}
int ko_out_write(const char *p, size_t n) {
    if (client) return exact(client, (void *)p, n, 1);
    while (n) {
        ssize_t m = send(outbound, p, n, MSG_NOSIGNAL);
        if (m < 0 && errno == EINTR) continue;
        if (m <= 0) return 0;
        p += m;
        n -= m;
    }
    return 1;
}
int ko_out_read(void *p, size_t n) {
    if (client) {
        ERR_clear_error();
        int got = SSL_read(client, p, (int)n);
        return got > 0 || SSL_get_error(client, got) == SSL_ERROR_ZERO_RETURN ? got : -1;
    }
    ssize_t got;
    do { got = recv(outbound, p, n, 0); } while (got < 0 && errno == EINTR);
    return got;
}

// Transparent TCP/TLS relay. Never parse or re-encode signed S3 requests.
void ko_relay(int client) {
    SSL *s = channels[1];
    unsigned char buf[65536];
    struct pollfd p[2] = {{client, POLLIN, 0}, {sockets[1], POLLIN, 0}};
    for (;;) {
        int pending = SSL_pending(s);
        int n = poll(p, 2, pending ? 0 : 120000);
        if (n < 0 && errno == EINTR)
            continue;
        if (n < 0 || (!n && !pending))
            return;
        if (pending || p[1].revents) {
            size_t got;
            if (!SSL_read_ex(s, buf, sizeof buf, &got))
                return;
            size_t sent = 0;
            while (sent < got) {
                ssize_t m = send(client, buf + sent, got - sent, MSG_NOSIGNAL);
                if (m <= 0)
                    return;
                sent += m;
            }
        }
        if (p[0].revents) {
            ssize_t got = read(client, buf, sizeof buf);
            if (got <= 0 || !exact(s, buf, got, 1))
                return;
        }
    }
}
