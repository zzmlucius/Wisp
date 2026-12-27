/* The preload probe records completion clocks while leaving the native benchmark work intact. */
/*
 * Timing probe for Wisp's own sysbench 1.0.20 CPU job (no warmup or checkpoints).
 * Each worker reads the monotonic timer at sb_event_stop immediately before
 * incrementing SB_CNT_EVENT. On its next timer read we can associate that
 * increment with the preceding timestamp. Never change the native clock value.
 * https://github.com/akopytov/sysbench/blob/1.0.20/src/sysbench.c#L697-L736
 */
#define _GNU_SOURCE
#include <dlfcn.h>
#include <inttypes.h>
#include <pthread.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <time.h>

#define NS 1000000000ULL
#define MAX_THREADS 14
#define MAX_SPANS 4096
#define SB_CNT_EVENT 3

/* Exported by the LuaJIT-enabled package. Read only the calling worker. */
extern __thread int sb_tls_thread_id;
extern void *sb_counters;
extern uint64_t sb_counter_val(int, int);

struct span {
    uint64_t first, last, events;
};
static struct worker {
    uint64_t previous, seen;
    int bad, used;
    struct span spans[MAX_SPANS];
} workers[MAX_THREADS];

static int (*native_clock)(clockid_t, struct timespec *);
static int threads;
static pthread_t main_thread;
static uint64_t origin;
static const char *path;

__attribute__((constructor))
static void setup(void)
{
    native_clock = dlsym(RTLD_NEXT, "clock_gettime");
    const char *count = getenv("WISP_BACK_THREADS");
    const char *stamp = getenv("WISP_BACK_EXEC_NS");
    path = getenv("WISP_BACK_TRACE");
    if (!native_clock || !count || !stamp || !path)
        abort();
    main_thread = pthread_self();
    origin = strtoull(stamp, NULL, 10);
    threads = atoi(count);
    if (!origin || threads < 1 || threads > MAX_THREADS)
        abort();
}

/* Keep individual events around both possible boundaries. Elsewhere compact
 * consecutive completions into spans. Python checks that no span straddles
 * either exact boundary before counting it. */
static int near_boundary(uint64_t dt)
{
    return dt < NS / 10 || (dt >= 60 * NS && dt < 60 * NS + NS / 10);
}

static void record(struct worker *w, uint64_t stamp)
{
    uint64_t dt = stamp - origin;
    if (w->used && !near_boundary(dt)) {
        struct span *last = &w->spans[w->used - 1];
        uint64_t prior = last->last - origin;
        if (prior / NS == dt / NS && !near_boundary(prior)) {
            last->last = stamp;
            ++last->events;
            return;
        }
    }
    if (w->used == MAX_SPANS || stamp < origin) {
        w->bad = 1;
        return;
    }
    w->spans[w->used++] = (struct span){stamp, stamp, 1};
}

int clock_gettime(clockid_t id, struct timespec *ts)
{
    if (!native_clock)
        native_clock = dlsym(RTLD_NEXT, "clock_gettime");
    int rc = native_clock(id, ts);
    if (rc || id != CLOCK_MONOTONIC || !threads || !sb_counters ||
        pthread_equal(main_thread, pthread_self()))
        return rc;
    int i = sb_tls_thread_id;
    if (i < 0 || i >= threads)
        return rc;
    struct worker *w = &workers[i];
    uint64_t n = sb_counter_val(i, SB_CNT_EVENT);
    if (n != w->seen) {
        if (n != w->seen + 1 || !w->previous)
            w->bad = 1;
        else
            record(w, w->previous);
        w->seen = n;
    }
    w->previous = ts->tv_sec * NS + ts->tv_nsec;
    return rc;
}

__attribute__((destructor))
static void finish(void)
{
    FILE *f = fopen(path, "wx");
    if (!f)
        return;
    for (int i = 0; i < threads; ++i) {
        struct worker *w = &workers[i];
        if (w->bad || !w->used) {
            fputs("invalid\n", f);
            break;
        }
        for (int j = 0; j < w->used; ++j) {
            struct span *s = &w->spans[j];
            fprintf(f, "%d,%" PRIu64 ",%" PRIu64 ",%" PRIu64 "\n",
                    i, s->first, s->last, s->events);
        }
    }
    fclose(f);
}
