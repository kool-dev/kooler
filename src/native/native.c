#include <openssl/evp.h>
#include <stddef.h>
#include <stdint.h>
#include <signal.h>
#include <unistd.h>
#include <stdatomic.h>
#include <sys/mman.h>
#ifdef __linux__
#include <sys/prctl.h>
#else
#include <errno.h>
#include <pthread.h>
#endif
#include <sys/stat.h>
#include <sys/statvfs.h>

uint64_t ko_free(int fd) {
    struct statvfs s;
    if (fstatvfs(fd, &s)) return 0;
    return s.f_bavail * s.f_frsize;
}

void ko_private_files(void) { umask(0077); }
void ko_small_pages(void) {
#ifdef __linux__
    (void)prctl(PR_SET_THP_DISABLE, 1L, 0L, 0L, 0L);
#endif
}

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

#ifdef __APPLE__
// Darwin has no PR_SET_PDEATHSIG. Only the supervisor keeps the write
// end. EOF also stops a worker blocked inside a client or TLS read.
static int lifetime[2], drain[2], worker_listener;
static void wait_for_close(int fd) {
    char byte;
    while (read(fd, &byte, 1) < 0 && errno == EINTR) {}
}
// Darwin rejects shutdown on a listening socket. Replace each copy
// atomically so a later close of the owned Blood fd cannot hit a new file.
static void retire_listener(int fd) {
    if (dup2(drain[0], fd) < 0) _exit(1);
}
static void *watch_supervisor(void *unused) {
    (void)unused;
    wait_for_close(drain[0]);
    retire_listener(worker_listener);
    wait_for_close(lifetime[0]);
    _exit(1);
}
#endif

int ko_shared_counters(void) {
#ifdef __APPLE__
    if (pipe(lifetime) || pipe(drain)) return 0;
#endif
    void *memory = mmap(NULL, (DRAINING + 1) * sizeof *counters, PROT_READ | PROT_WRITE,
                        MAP_SHARED | MAP_ANONYMOUS, -1, 0);
    if (memory == MAP_FAILED) return 0;
    counters = memory;
    return 1;
}
int ko_fork_worker(int listener) {
    pid_t parent = getpid(), pid = fork();
    if (!pid) {
#ifdef __APPLE__
        pthread_t watcher;
        worker_listener = listener;
        if (close(lifetime[1]) || close(drain[1]) || getppid() != parent ||
            pthread_create(&watcher, NULL, watch_supervisor, NULL)) _exit(1);
        pthread_detach(watcher);
#else
        (void)listener;
        if (prctl(PR_SET_PDEATHSIG, SIGKILL) || getppid() != parent) _exit(1);
#endif
    }
    return pid;
}
void ko_drain(int listener) {
    atomic_store(&counters[DRAINING], 1);
#ifdef __APPLE__
    retire_listener(listener);
    close(drain[1]);
#else
    (void)listener;
#endif
}
uint64_t ko_count(uint64_t index, uint64_t add) {
    if (index >= DRAINING) return 0;
    return atomic_fetch_add_explicit(&counters[index], add, memory_order_relaxed);
}
