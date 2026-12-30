#include <openssl/evp.h>
#include <stddef.h>
#include <stdint.h>
#include <signal.h>
#include <unistd.h>
#include <stdatomic.h>
#include <sys/mman.h>
#include <sys/prctl.h>
#include <sys/stat.h>
#include <sys/statvfs.h>

uint64_t ko_free(int fd) {
    struct statvfs s;
    if (fstatvfs(fd, &s)) return 0;
    return s.f_bavail * s.f_frsize;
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

int ko_shared_counters(void) {
    void *memory = mmap(NULL, (DRAINING + 1) * sizeof *counters, PROT_READ | PROT_WRITE,
                        MAP_SHARED | MAP_ANONYMOUS, -1, 0);
    if (memory == MAP_FAILED) return 0;
    counters = memory;
    return 1;
}
int ko_fork_worker(void) {
    pid_t parent = getpid(), pid = fork();
    if (!pid && (prctl(PR_SET_PDEATHSIG, SIGKILL) || getppid() != parent)) _exit(1);
    return pid;
}
void ko_drain(void) {
    atomic_store(&counters[DRAINING], 1);
}
uint64_t ko_count(uint64_t index, uint64_t add) {
    if (index >= DRAINING) return 0;
    return atomic_fetch_add_explicit(&counters[index], add, memory_order_relaxed);
}
