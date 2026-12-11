// C side of the async-task comparison in this directory.
//
// Same work as `benchmark.p` and `benchmark.rs`: N awaited calls of
// `leaf(x) = x * 3`, then N calls of a task that awaits twice, with the same
// checksums.
//
//   * `run_leaf`: a stackful coroutine -- `makecontext`/`swapcontext` into a
//     64 KiB stack that computes the value and switches back. This is the
//     shape of the stackful backend Protea used before the state machine, and
//     the shape of any C coroutine library.
//   * `thread_leaf`: `pthread_create` per task, which is what an OS-thread
//     runtime (`std::async::spawn`) costs.
//
// Build and run:
//   cc -O2 -o /tmp/async_tasks_c benchmarks/async_tasks/benchmark.c
//   taskset -c 0,2 /tmp/async_tasks_c

#define _GNU_SOURCE

#include <pthread.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>
#include <ucontext.h>

#define N 100000

static long long now_ns(void) {
    struct timespec ts;
    clock_gettime(CLOCK_MONOTONIC, &ts);
    return (long long)ts.tv_sec * 1000000000LL + (long long)ts.tv_nsec;
}

/* -- stackful coroutine: one context, reused for every task --------------- */

static long long task_arg;
static long long task_result;
static ucontext_t caller;
static ucontext_t coro;
static char coro_stack[65536];

static void coro_body(void) {
    task_result = task_arg * 3;
}

static long long run_leaf(long long x) {
    task_arg = x;
    if (getcontext(&coro) != 0) {
        perror("getcontext");
        exit(1);
    }
    coro.uc_stack.ss_sp = coro_stack;
    coro.uc_stack.ss_size = sizeof coro_stack;
    coro.uc_link = &caller;
    makecontext(&coro, coro_body, 0);
    if (swapcontext(&caller, &coro) != 0) {
        perror("swapcontext");
        exit(1);
    }
    return task_result;
}

/* -- OS thread per task --------------------------------------------------- */

static void *thread_body(void *arg) {
    long long *slot = arg;
    *slot = *slot * 3;
    return NULL;
}

static long long thread_leaf(long long x) {
    pthread_t thread;
    long long slot = x;
    if (pthread_create(&thread, NULL, thread_body, &slot) != 0) {
        perror("pthread_create");
        exit(1);
    }
    pthread_join(thread, NULL);
    return slot;
}

int main(void) {
    long long start, end;
    long long sum = 0;

    start = now_ns();
    for (long long i = 0; i < N; i++)
        sum += run_leaf(i);
    end = now_ns();
    printf("leaf_ns=%lld\n", (end - start) / N);
    printf("leaf_check=%lld\n", sum);

    /* Two awaits per task: leaf(x) then leaf(a), the same body as the other
     * two programs. Each await is one coroutine run. */
    start = now_ns();
    sum = 0;
    for (long long i = 0; i < N; i++) {
        long long a = run_leaf(i);
        long long b = run_leaf(a);
        sum += a + b;
    }
    end = now_ns();
    printf("two_awaits_ns=%lld\n", (end - start) / N);
    printf("two_awaits_check=%lld\n", sum);

    start = now_ns();
    sum = 0;
    for (long long i = 0; i < 2000; i++)
        sum += thread_leaf(1000);
    end = now_ns();
    printf("thread_ns=%lld\n", (end - start) / 2000);
    printf("thread_check=%lld\n", sum);
    return 0;
}
