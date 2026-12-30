#include <openssl/evp.h>
#include <stddef.h>
#include <stdint.h>
#include <poll.h>
#include <signal.h>
#include <unistd.h>
#include <errno.h>
#include <stdatomic.h>
#include <sys/mman.h>
#include <sys/prctl.h>
#include <sys/wait.h>
#include <sys/socket.h>
#include <sys/time.h>
#include <sys/stat.h>
#include <sys/statvfs.h>
#include <openssl/rand.h>
#include <string.h>
#include <stdlib.h>
#include <time.h>
#include <stdio.h>

uint64_t ko_free(int fd) {
    struct statvfs s;
    if (fstatvfs(fd, &s)) return 0;
    return s.f_bavail * s.f_frsize;
}

int ko_version(unsigned char *out, size_t n) {
    return n == 16 && RAND_bytes(out, 16) == 1;
}

int ko_link(const char *src, size_t sn, const char *dst, size_t dn) {
    char *a = strndup(src, sn), *b = strndup(dst, dn);
    int ok = a && b && link(a, b) == 0;
    if (!ok && a && b && errno == EEXIST) {
        struct stat x, y;
        ok = !lstat(a,&x) && !lstat(b,&y) && x.st_dev == y.st_dev && x.st_ino == y.st_ino;
    }
    free(a); free(b);
    return ok;
}

void ko_private_files(void) { umask(0077); }

// One incremental ETag digest per synchronous worker.
static _Thread_local EVP_MD_CTX *md5;
void ko_md5_close(void) {
    EVP_MD_CTX_free(md5);
    md5 = NULL;
}
int ko_md5_begin(void) {
    if (md5) return 0;
    md5 = EVP_MD_CTX_new();
    if (md5 && EVP_DigestInit_ex(md5, EVP_md5(), NULL)) return 1;
    ko_md5_close();
    return 0;
}
int ko_md5_update(const unsigned char *data, size_t len) {
    return md5 && EVP_DigestUpdate(md5, data, len);
}
int ko_md5_finish(unsigned char *out, size_t len) {
    return md5 && len == 16 && EVP_DigestFinal_ex(md5, out, NULL);
}

static volatile sig_atomic_t stopping;
static _Atomic uint64_t *counters;
enum { DRAINING = 8 };
static void stop(int signal_number) { (void)signal_number; stopping = 1; }
void ko_signals(void) {
    signal(SIGTERM, stop);
    signal(SIGINT, stop);
}
int ko_stopping(void) { return stopping || (counters && atomic_load(&counters[DRAINING])); }
int ko_readable(int fd, int ms) {
    struct pollfd p = { .fd = fd, .events = POLLIN };
    return poll(&p, 1, ms);
}

// Start before any threads. The parent alone owns supervision; each child
// inherits the listening socket and the data-directory ownership lock.
int ko_workers(int count, int listener, int grace, int small_pages) {
    if (count < 1 || count > 128) return -1;
    // Inherited by this pool only. Keep the kernel default if unsupported.
    if (small_pages) (void)prctl(PR_SET_THP_DISABLE, 1L, 0L, 0L, 0L);
    counters = mmap(NULL, (DRAINING + 1) * sizeof *counters, PROT_READ | PROT_WRITE,
                    MAP_SHARED | MAP_ANONYMOUS, -1, 0);
    if (counters == MAP_FAILED) return -1;
    pid_t children[128] = {0}, parent = getpid();
    int failed = 0;
    for (int i = 0; i < count; i++) {
        pid_t pid = fork();
        if (pid < 0) { failed = 1; break; }
        if (!pid) {
            if (prctl(PR_SET_PDEATHSIG, SIGKILL) < 0) _exit(1);
            if (getppid() != parent) _exit(1);
            return i;
        }
        children[i] = pid;
    }
    while (!stopping && !failed) {
        pid_t dead = waitpid(-1, NULL, WNOHANG);
        if (dead > 0) {
            for (int i = 0; i < count; i++) if (children[i] == dead) children[i] = 0;
            failed = !stopping;
            break;
        }
        usleep(50000);
    }
    // Stop accepting across all inherited descriptors. Established sockets
    // remain usable until the drain deadline.
    // Signalling a busy worker would interrupt poll or TLS mid-request.
    atomic_store(&counters[DRAINING], 1);
    shutdown(listener, SHUT_RDWR);
    struct timespec start, now;
    if (clock_gettime(CLOCK_MONOTONIC, &start)) grace = 0;
    for (;;) {
        int active = 0;
        for (int i = 0; i < count; i++) if (children[i]) {
            int status;
            pid_t pid = waitpid(children[i], &status, WNOHANG);
            if (!pid || (pid < 0 && errno == EINTR)) { active++; continue; }
            if (pid < 0 || !WIFEXITED(status) || WEXITSTATUS(status)) failed = 1;
            children[i] = 0;
        }
        if (!active) return failed ? -1 : count;
        if (!grace || clock_gettime(CLOCK_MONOTONIC, &now) ||
            now.tv_sec > start.tv_sec + grace ||
            (now.tv_sec == start.tv_sec + grace && now.tv_nsec >= start.tv_nsec)) {
            fprintf(stderr, "Kooler: shutdown deadline reached, stopping %d workers\n", active);
            failed = 1;
            break;
        }
        usleep(10000);
    }
    for (int i = 0; i < count; i++) if (children[i]) kill(children[i], SIGKILL);
    for (int i = 0; i < count; i++) if (children[i])
        while (waitpid(children[i], NULL, 0) < 0 && errno == EINTR) {}
    return failed ? -1 : count;
}
void ko_timeouts(int fd) {
    struct timeval timeout = { .tv_sec = 15 };
    setsockopt(fd, SOL_SOCKET, SO_RCVTIMEO, &timeout, sizeof timeout);
    setsockopt(fd, SOL_SOCKET, SO_SNDTIMEO, &timeout, sizeof timeout);
}
uint64_t ko_count(uint64_t index, uint64_t add) {
    if (index >= DRAINING) return 0;
    return atomic_fetch_add_explicit(&counters[index], add, memory_order_relaxed);
}
