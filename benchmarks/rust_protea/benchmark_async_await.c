/* C has no async/await; the closest equivalent in the standard toolchain is a
 * stackful coroutine built on ucontext. Each "task" is a fresh context that
 * runs to completion and returns to the caller through uc_link, which is the
 * same create/resume/await cycle the other two implementations measure. */
#define _GNU_SOURCE
#include <stdio.h>
#include <time.h>
#include <ucontext.h>

#define TASKS 1024

static long long now_ns(void) {
    struct timespec ts;
    clock_gettime(CLOCK_MONOTONIC, &ts);
    return (long long)ts.tv_sec * 1000000000LL + ts.tv_nsec;
}

static ucontext_t caller_ctx;
static ucontext_t task_ctx;
static char task_stack[64 * 1024];
static volatile int task_finished;

static void task_body(void) {
    task_finished = 1;
}

int main(void) {
    long long completed = 0;
    long long started = now_ns();
    for (long long i = 0; i < TASKS; i++) {
        getcontext(&task_ctx);
        task_ctx.uc_stack.ss_sp = task_stack;
        task_ctx.uc_stack.ss_size = sizeof task_stack;
        task_ctx.uc_link = &caller_ctx;
        makecontext(&task_ctx, task_body, 0);
        task_finished = 0;
        swapcontext(&caller_ctx, &task_ctx);
        if (task_finished) {
            completed += 1;
        }
    }
    long long finished = now_ns();
    printf("%lld\n", finished - started);
    printf("%lld\n", completed);
    return 0;
}
