/* Use absolute deadlines to avoid accumulating sleep drift across sampling periods. */
#define _POSIX_C_SOURCE 200809L
#include "internal.h"
#include <errno.h>
#include <math.h>
#include <time.h>

int monitor_now(uint64_t *ns)
{
    struct timespec time;
    if (clock_gettime(CLOCK_MONOTONIC, &time) < 0)
        return -1;
    *ns = (uint64_t)time.tv_sec * 1000000000 + time.tv_nsec;
    return 0;
}

static int sleep_until(MonitorContext *ctx, uint64_t deadline)
{
    struct timespec target = { .tv_sec = deadline / 1000000000,
                               .tv_nsec = deadline % 1000000000 };
    int error;
    do {
        error = clock_nanosleep(CLOCK_MONOTONIC, TIMER_ABSTIME, &target, NULL);
        if (ctx->stop_flag && *ctx->stop_flag)
            return 1;
    } while (error == EINTR);
    if (error) {
        errno = error;
        return -1;
    }
    return 0;
}

// Main sampling loop.
// period   : collect interval(ns)
// ctx      : collected data context
// sink     : write function pointer, writing to userdata
int MonitorLoopNs(uint64_t period, MonitorContext *ctx, MonitorSink sink, void *userdata)
{
    uint64_t deadline;
    if (!period || period > (uint64_t)INT32_MAX * 1000000000 || !ctx || !sink ||
        (ctx->runnable_median && period != 1000000000)) {
        errno = EINVAL;
        return -1;
    }
    if (monitor_now(&deadline) < 0)
        return -1;
    
    Metric points[RUNNABLE_SAMPLES] = {0};
    bool baseline = true;
    for (;;) {
        if (ctx->stop_flag && *ctx->stop_flag)
            return 0;
        double vector[IND_COUNT];
        SampleMeta meta;
        
        // Collect workload data using linux API and eBPF
        uint64_t previous_ns = ctx->last_ns;
        if (snap(ctx, vector, &meta) < 0)
            return -1;
        if (ctx->runnable_median) {
            /* The first tick has no preceding four-sample interval to aggregate. */
            if (baseline) {
                meta.status[IND_RUNNABLE] = MON_BASELINE;
                vector[IND_RUNNABLE] = NAN;
            } else {
                points[RUNNABLE_SAMPLES-1] = (Metric){vector[IND_RUNNABLE],
                    meta.status[IND_RUNNABLE], meta.window[IND_RUNNABLE]};
                aggregate_runnable(&vector[IND_RUNNABLE], &meta, points, previous_ns);
            }
            baseline = false;
        }

        // replace sink with write_sample,
        // write the collected data to userdata
        MonitorDecision decision = sink(vector, &meta, userdata);
        if (decision == MON_STOP)
            return 0;
        if (decision != MON_CONTINUE) {
            errno = ECANCELED;
            return -1;
        }

        // read clock time and calculate the next collecting time
        uint64_t now;
        if (monitor_now(&now) < 0)
            return -1;
        /* Skip missed deadlines instead of emitting a burst of catch-up samples. */
        deadline += ((now - deadline) / period + 1) * period;
        if (ctx->runnable_median) {
            /* Three intermediate reads plus the next main tick form one median window. */
            for (int i = 0; i < RUNNABLE_SAMPLES-1; i++) {
                uint64_t slot = deadline - period + (i+1) * (period / RUNNABLE_SAMPLES);
                int rc = sleep_until(ctx, slot);
                if (rc)
                    return rc < 0 ? -1 : 0;
                points[i] = read_runnable(ctx);
                if (ctx->clock_error) {
                    errno = ctx->clock_error;
                    return -1;
                }
            }
        }
        int rc = sleep_until(ctx, deadline);
        if (rc)
            return rc < 0 ? -1 : 0;
    }
}

int MonitorLoop(int interval, MonitorContext *ctx, MonitorSink sink, void *userdata)
{
    if (interval < 0) {
        errno = EINVAL;
        return -1;
    }
    return MonitorLoopNs((uint64_t)(interval ? interval : 1) * 1000000000,
                         ctx, sink, userdata);
}
