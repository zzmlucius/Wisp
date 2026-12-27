/* Record requests in worker-private pages; defer file writes until the workers have joined. */
/* Included only by the diagnostic copy of the pinned schbench. Each worker
 * writes private pages. File I/O happens in main after all threads joined. */
#include <time.h>

struct wisp_page {
    struct wisp_page *previous;
    unsigned used;
    struct {
        unsigned long long ns;
        unsigned usec;
    } entries[2048];
};

static void wisp_request(struct thread_data *td, unsigned usec)
{
    struct timespec now;
    if (clock_gettime(CLOCK_MONOTONIC, &now))
        exit(1);
    struct wisp_page *p = td->wisp_trace;
    if (!p || p->used == sizeof(p->entries) / sizeof(p->entries[0])) {
        p = calloc(1, sizeof(*p));
        if (!p)
            exit(1);
        p->previous = td->wisp_trace;
        td->wisp_trace = p;
    }
    p->entries[p->used].ns = (unsigned long long)now.tv_sec * 1000000000ULL + now.tv_nsec;
    p->entries[p->used++].usec = usec;
}

static void wisp_flush(struct thread_data *threads)
{
    const char *path = getenv("WISP_REQUEST_TRACE");
    FILE *out = path ? fopen(path, "wx") : NULL;
    if (!out)
        exit(1);
    for (int i = 0; i < message_threads * (worker_threads + 1); ++i) {
        struct wisp_page *page = threads[i].wisp_trace;
        while (page) {
            for (unsigned j = 0; j < page->used; ++j) {
                unsigned us = page->entries[j].usec;
                if (fprintf(out, "%llu,%u\n", page->entries[j].ns,
                            plat_idx_to_val(plat_val_to_idx(us))) < 0)
                    exit(1);
            }
            struct wisp_page *previous = page->previous;
            free(page);
            page = previous;
        }
    }
    if (fclose(out))
        exit(1);
}
