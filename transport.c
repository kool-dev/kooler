#include <curl/curl.h>
#include <errno.h>
#include <stdint.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>

// The replication worker owns its request and reads only the pinned inode.
struct source { int fd; uint64_t offset, remaining; };
ssize_t ko_payload_read(int, uint64_t, unsigned char *, size_t);
int ko_encrypted(void);
int ko_stage_write(int, const unsigned char *, size_t);

static size_t receive_repair(char *ptr, size_t size, size_t nmemb, void *ctx) {
    struct source *dst = ctx;
    size_t n = size * nmemb;
    if (n > dst->remaining) return 0;
    if (ko_encrypted()) {
        if (!ko_stage_write(dst->fd, (unsigned char *)ptr, n)) return 0;
    } else {
        size_t done = 0;
        while (done < n) {
            ssize_t written = write(dst->fd, ptr+done, n-done);
            if (written < 0 && errno == EINTR) continue;
            if (written <= 0) return 0;
            done += written;
        }
    }
    dst->remaining -= n;
    return n;
}
static size_t pull(char *ptr, size_t size, size_t nmemb, void *ctx) {
    struct source *src = ctx;
    size_t n = size * nmemb;
    if (!src->remaining) return 0;
    if (n > src->remaining) n = src->remaining;
    ssize_t got;
    do { got = ko_payload_read(src->fd, src->offset, (unsigned char *)ptr,n); } while (got < 0 && errno == EINTR);
    if (got <= 0) return CURL_READFUNC_ABORT;
    src->offset += got;
    src->remaining -= got;
    return got;
}
static size_t discard_reply(char *p, size_t size, size_t n, void *ctx) {
    (void)p; (void)ctx;
    return size*n;
}
int ko_transfer(const char *method, size_t mn, const char *url, size_t un,
                const char *credentials, size_t cn, const char *headers, size_t hn,
                int fd, uint64_t start, uint64_t length) {
    char *verb = strndup(method, mn), *address = strndup(url, un);
    char *auth = strndup(credentials, cn), *lines = strndup(headers, hn);
    struct source src = {fd,start,length};
    struct curl_slist *list = NULL;
    CURL *c = curl_easy_init();
    long status = 0;
    char error[CURL_ERROR_SIZE] = {0};
    if (!verb || !address || !auth || !lines || !c) goto done;
    char *save = NULL;
    for (char *line = strtok_r(lines, "\n", &save); line; line = strtok_r(NULL,"\n",&save)) {
        struct curl_slist *next = curl_slist_append(list,line);
        if (!next) goto done;
        list = next;
    }
#define SET(opt, val) if (curl_easy_setopt(c,CURLOPT_##opt,val) != CURLE_OK) goto done
    SET(URL,address);
    SET(ERRORBUFFER,error);
    SET(PROTOCOLS_STR,"http,https");
    SET(USERPWD,auth);
    SET(AWS_SIGV4,"aws:amz:us-east-1:s3");
    SET(CUSTOMREQUEST,verb);
    SET(HTTPHEADER,list);
    SET(CONNECTTIMEOUT,5L);
    SET(LOW_SPEED_TIME,30L);
    SET(LOW_SPEED_LIMIT,1L);
    SET(WRITEFUNCTION,discard_reply);
    SET(NOSIGNAL,1L);
    if (getenv("KOOLER_PEER_CA")) { SET(CAINFO,getenv("KOOLER_PEER_CA")); }
    if (!strcmp(verb,"GET")) {
        SET(WRITEFUNCTION,receive_repair);
        SET(WRITEDATA,&src);
        SET(FAILONERROR,1L);
    }
    if (!strcmp(verb,"PUT")) {
        SET(UPLOAD,1L);
        SET(INFILESIZE_LARGE,(curl_off_t)length);
        SET(READFUNCTION,pull);
        SET(READDATA,&src);
    }
    CURLcode result = curl_easy_perform(c);
    if (result==CURLE_OK && (strcmp(verb,"GET") || !src.remaining))
        curl_easy_getinfo(c,CURLINFO_RESPONSE_CODE,&status);
    else fprintf(stderr, "replica transport: %s\n", error[0] ? error : curl_easy_strerror(result));
done:
    curl_slist_free_all(list);
    curl_easy_cleanup(c);
    free(verb); free(address); free(auth); free(lines);
    return (int)status;
}
