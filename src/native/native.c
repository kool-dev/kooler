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
#include <string.h>
#include <stdlib.h>
#include <time.h>
#include <stdio.h>

uint64_t ko_free(int fd) {
    struct statvfs s;
    if (fstatvfs(fd, &s)) return 0;
    return s.f_bavail * s.f_frsize;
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
void ko_small_pages(void) { (void)prctl(PR_SET_THP_DISABLE, 1L, 0L, 0L, 0L); }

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

int ko_shared_counters(void) {
    counters = mmap(NULL, (DRAINING + 1) * sizeof *counters, PROT_READ | PROT_WRITE,
                    MAP_SHARED | MAP_ANONYMOUS, -1, 0);
    return counters != MAP_FAILED;
}
int ko_fork_worker(void) {
    pid_t parent = getpid(), pid = fork();
    if (!pid && (prctl(PR_SET_PDEATHSIG, SIGKILL) || getppid() != parent)) _exit(1);
    return pid;
}
int ko_worker_status(int pid) {
    if (pid == -1) {
        siginfo_t si = {0};
        return waitid(P_ALL, 0, &si, WNOHANG | WEXITED | WNOWAIT) ? errno != EINTR : si.si_pid != 0;
    }
    int status;
    pid_t result = waitpid(pid, &status, WNOHANG);
    if (!result || (result < 0 && errno == EINTR)) return 0;
    return result > 0 && WIFEXITED(status) && !WEXITSTATUS(status) ? 1 : -1;
}
void ko_drain(int listener) {
    atomic_store(&counters[DRAINING], 1);
    shutdown(listener, SHUT_RDWR);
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
