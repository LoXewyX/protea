; Linux x86-64 thread runtime for Protea.
;
; This is a deliberately small 1:1 OS-thread layer: each spawn creates one
; Linux task with CLONE_VM/CLONE_THREAD and a dedicated stack. In the default
; heap-free profile the stack comes from a static pool of 32 stacks, and join
; returns it for reuse. With --heap each spawn instead maps one 4 KiB context
; page followed by the child stack and join unmaps the pair.
;
; thread_spawn(task: fn(i64)->void, arg: i64) -> context* (or null)
; thread_join(context*) -> bool
; runtime_cpu_count() -> online CPUs in the calling process affinity mask
; runtime_parallelism()/runtime_set_parallelism() -> scheduler worker limit
;
; A caller must join each successful handle exactly once. Do not free or reuse
; an argument's storage before the child has completed.

; protea-no-heap: supported
bits 64
default rel

%define SYS_MMAP             9
%define SYS_MUNMAP           11
%define SYS_SCHED_YIELD      24
%define SYS_NANOSLEEP        35
%define SYS_CLONE            56
%define SYS_EXIT             60
%define SYS_SCHED_GETAFFINITY 204
%define SYS_SCHED_SETAFFINITY 203
%define SYS_GETTID           186
%define SYS_SCHED_GETCPU     309
%define SYS_FUTEX             202
%define FUTEX_WAIT            0
%define FUTEX_WAKE            1
%define FUTEX_WAKE_ALL        2147483647
%define TASK_POOL_WORKER_BATCH 8

%define PROT_READ_WRITE      3
%define MAP_PRIVATE_ANON     0x22
%define THREAD_STACK_SIZE    1048576
%define THREAD_CONTEXT_PAGE   4096
; Payload page: thread_spawn_bytes copies the caller's value here so the child
; never reads the (possibly dead) caller stack frame.
%define THREAD_PAYLOAD_PAGE   4096
%define THREAD_MAP_SIZE       (THREAD_STACK_SIZE + THREAD_CONTEXT_PAGE + THREAD_PAYLOAD_PAGE)

%define CLONE_VM             0x00000100
%define CLONE_FS             0x00000200
%define CLONE_FILES          0x00000400
%define CLONE_SIGHAND        0x00000800
%define CLONE_THREAD         0x00010000
%define CLONE_SYSVSEM        0x00040000
%define CLONE_PARENT_SETTID  0x00100000
%define CLONE_CHILD_SETTID   0x01000000
%define CLONE_CHILD_CLEARTID 0x00200000

; Heap-free profile: every thread stack, thread-scope handle, and task-pool
; control block comes from these static pools.
%define THREAD_STATIC_COUNT   32
%define THREAD_SCOPE_COUNT    8
%define TASK_POOL_STATIC_SIZE (4 * 1024 * 1024)

%ifdef PROTEA_NO_HEAP
section .bss
alignb 16
protea_thread_contexts: resb THREAD_STATIC_COUNT * 64
protea_thread_stacks:   resb THREAD_STATIC_COUNT * THREAD_STACK_SIZE
protea_thread_payloads: resb THREAD_STATIC_COUNT * THREAD_PAYLOAD_PAGE
protea_thread_scopes:   resb THREAD_SCOPE_COUNT * 4096
protea_task_pool_area:  resb TASK_POOL_STATIC_SIZE
%endif

%ifndef PROTEA_NO_HEAP
section .bss
alignb 64
protea_thread_map_cache_head:  resq 1
protea_thread_map_cache_count: resq 1
protea_thread_map_cache_lock:  resd 1
%endif

section .data
align 8
protea_thread_active:      dq 0
protea_runtime_max_threads: dq 0
%ifdef PROTEA_NO_HEAP
protea_thread_static_mask: dq (1 << THREAD_STATIC_COUNT) - 1
protea_thread_scope_mask:  dq (1 << THREAD_SCOPE_COUNT) - 1
protea_thread_static_lock: dd 0
protea_thread_scope_lock:  dd 0
protea_task_pool_used:     dq 0
protea_task_pool_lock:     dd 0
%endif

section .text

global protea_thread_spawn
global protea_thread_spawn_bytes
global protea_thread_join
global protea_thread_yield
global protea_thread_spin_loop
global protea_thread_sleep_ms
global protea_runtime_cpu_count
global protea_runtime_parallelism
global protea_runtime_set_parallelism
global protea_runtime_maxprocs
global protea_thread_current_id
global protea_thread_pin_cpu
global protea_runtime_current_cpu
global protea_task_pool_new
global protea_task_pool_submit
global protea_task_pool_submit_ptr
global protea_task_pool_submit_batch
global protea_task_pool_submit_ptr_batch
global protea_task_pool_wait
global protea_task_pool_free
%ifdef PROTEA_NO_HEAP
; Consumed weakly by the array/string runtime to map a running thread to its
; per-thread pool shard without linking the thread runtime into every program.
global protea_thread_stacks
%endif

%ifdef PROTEA_NO_HEAP
; Static stack-pool helpers. The mask marks free stack slots; join returns the
; slot, so repeated spawn/join cycles reuse the same 32 stacks.
protea_thread_static_alloc:
    xor eax, eax
.static_alloc_scan:
    lock btr qword [rel protea_thread_static_mask], rax
    jc .static_alloc_ok
    inc rax
    cmp rax, THREAD_STATIC_COUNT
    jb .static_alloc_scan
    mov rax, -1
    ret
.static_alloc_ok:
    ret

; RDI=slot index returned by protea_thread_static_alloc.
protea_thread_static_free:
    test rdi, rdi
    js .static_free_done
    cmp rdi, THREAD_STATIC_COUNT
    jae .static_free_done
    lock bts qword [rel protea_thread_static_mask], rdi
.static_free_done:
    ret

protea_thread_scope_alloc:
    push rbx
.scope_alloc_lock:
    mov eax, 1
    xchg eax, [rel protea_thread_scope_lock]
    test eax, eax
    jz .scope_alloc_locked
    pause
    jmp .scope_alloc_lock
.scope_alloc_locked:
    mov rbx, [rel protea_thread_scope_mask]
    test rbx, rbx
    jz .scope_alloc_full
    bsf rcx, rbx
    btr rbx, rcx
    mov [rel protea_thread_scope_mask], rbx
    mov dword [rel protea_thread_scope_lock], 0
    mov rax, rcx
    shl rax, 12
    lea rdx, [rel protea_thread_scopes]
    add rax, rdx
    pop rbx
    ret
.scope_alloc_full:
    mov dword [rel protea_thread_scope_lock], 0
    xor eax, eax
    pop rbx
    ret

protea_thread_scope_release:
    test rdi, rdi
    jz .scope_release_done
    lea rax, [rel protea_thread_scopes]
    mov rcx, rdi
    sub rcx, rax
    shr rcx, 12
    cmp rcx, THREAD_SCOPE_COUNT
    jae .scope_release_done
.scope_release_lock:
    mov eax, 1
    xchg eax, [rel protea_thread_scope_lock]
    test eax, eax
    jz .scope_release_locked
    pause
    jmp .scope_release_lock
.scope_release_locked:
    mov rax, 1
    shl rax, cl
    or [rel protea_thread_scope_mask], rax
    mov dword [rel protea_thread_scope_lock], 0
.scope_release_done:
    ret

; RDI=byte count. Bump-allocates from the static task-pool region. Freed pools
; are reclaimed at process exit, so an exhausted region makes pool_new fail.
protea_task_pool_static_alloc:
    push rbx
.task_pool_lock:
    mov eax, 1
    xchg eax, [rel protea_task_pool_lock]
    test eax, eax
    jz .task_pool_locked
    pause
    jmp .task_pool_lock
.task_pool_locked:
    mov rbx, [rel protea_task_pool_used]
    mov rax, rbx
    add rax, rdi
    jc .task_pool_full
    cmp rax, TASK_POOL_STATIC_SIZE
    ja .task_pool_full
    mov [rel protea_task_pool_used], rax
    mov dword [rel protea_task_pool_lock], 0
    lea rax, [rel protea_task_pool_area]
    add rax, rbx
    pop rbx
    ret
.task_pool_full:
    mov dword [rel protea_task_pool_lock], 0
    xor eax, eax
    pop rbx
    ret
%endif

; RDI=function pointer RSI=argument. Returns opaque context pointer in RAX.
%ifndef PROTEA_NO_HEAP
; Reuse the combined context/payload/stack mappings of joined threads. Thread
; startup is dominated by clone plus the mmap/munmap pair; keeping a small LIFO
; cache removes the mapping syscalls for steady spawn/join cycles. The cache
; stores its links in the context page itself, which is overwritten on reuse.
%define THREAD_MAP_CACHE_MAX 8

; Returns a mapping in RAX, or a negative errno.
protea_thread_map_acquire:
    xor eax, eax
    mov edx, 1
    lock cmpxchg dword [rel protea_thread_map_cache_lock], edx
    jne .map_acquire_mmap
    mov rax, qword [rel protea_thread_map_cache_head]
    test rax, rax
    jz .map_acquire_unlock
    mov rcx, qword [rax]
    mov qword [rel protea_thread_map_cache_head], rcx
    dec qword [rel protea_thread_map_cache_count]
    mov dword [rel protea_thread_map_cache_lock], 0
    ret
.map_acquire_unlock:
    mov dword [rel protea_thread_map_cache_lock], 0
.map_acquire_mmap:
    mov eax, SYS_MMAP
    xor edi, edi
    mov esi, THREAD_MAP_SIZE
    mov edx, PROT_READ_WRITE
    mov r10d, MAP_PRIVATE_ANON
    mov r8, -1
    xor r9d, r9d
    syscall
    ret

; RDI=mapping. Push it onto the cache, or unmap it when the cache is full or
; the lock is contended (an uncontended fast path is the common case).
protea_thread_map_release:
    cmp qword [rel protea_thread_map_cache_count], THREAD_MAP_CACHE_MAX
    jae .map_release_unmap
    xor eax, eax
    mov edx, 1
    lock cmpxchg dword [rel protea_thread_map_cache_lock], edx
    jne .map_release_unmap
    cmp qword [rel protea_thread_map_cache_count], THREAD_MAP_CACHE_MAX
    jae .map_release_unlock
    mov rax, qword [rel protea_thread_map_cache_head]
    mov qword [rdi], rax
    mov qword [rel protea_thread_map_cache_head], rdi
    inc qword [rel protea_thread_map_cache_count]
    mov dword [rel protea_thread_map_cache_lock], 0
    ret
.map_release_unlock:
    mov dword [rel protea_thread_map_cache_lock], 0
.map_release_unmap:
    mov rsi, THREAD_MAP_SIZE
    mov eax, SYS_MUNMAP
    syscall
    ret
%endif

protea_thread_spawn:
    xor edx, edx                   ; no payload copy: the argument is in RSI
    jmp protea_thread_spawn_common

; thread_spawn_bytes(task: fn(*u8)->void, data: *u8, size: i64) -> context*
; Copies `size` bytes of `data` into the child's own mapping, so the caller may
; reuse or discard the value as soon as this returns. The child receives a
; pointer to the copy. Sizes above one page are rejected (returns null).
protea_thread_spawn_bytes:
protea_thread_spawn_common:
    push rbx
    push r12
    push r13
    push r14
    push r15
    sub rsp, 16                    ; align before the runtime_cpu_count call
    mov r12, rdi                   ; task function pointer
    mov r13, rsi                   ; task argument (or payload source)
    mov rbx, rdx                   ; payload byte count (0 = pass RSI as-is)
    test r12, r12
    jz .spawn_fail_no_reservation
    test rbx, rbx
    jle .spawn_payload_ok
    cmp rbx, THREAD_PAYLOAD_PAGE
    jg .spawn_fail_no_reservation
.spawn_payload_ok:

    ; Initialize the default parallelism from the process affinity mask.
    mov rcx, qword [rel protea_runtime_max_threads]
    test rcx, rcx
    jnz .reserve_slot
    call protea_runtime_cpu_count
    test rax, rax
    jnz .have_cpu_count
    mov eax, 1
.have_cpu_count:
    mov rcx, rax
    xor eax, eax
    lock cmpxchg qword [rel protea_runtime_max_threads], rcx
    mov rcx, qword [rel protea_runtime_max_threads]

.reserve_slot:
    ; Reserve a slot atomically. At most parallelism() child threads run at
    ; once; callers can join a completed task and retry after a null result.
    mov rax, qword [rel protea_thread_active]
.reserve_retry:
    cmp rax, rcx
    jae .spawn_fail_no_reservation
    lea rdx, [rax + 1]
    lock cmpxchg qword [rel protea_thread_active], rdx
    je .reserved
    jmp .reserve_retry

.reserved:
%ifdef PROTEA_NO_HEAP
    ; Heap-free profile: take a stack slot from the static pool. The context
    ; handle lives in its own static array; join returns the slot for reuse.
    call protea_thread_static_alloc
    cmp rax, -1
    je .spawn_release_slot
    mov r15, rax
    mov rax, r15
    shl rax, 6                       ; 64-byte context stride
    lea r14, [rel protea_thread_contexts]
    add r14, rax
    mov rax, r15
    imul rax, THREAD_STACK_SIZE
    lea rdx, [rel protea_thread_stacks]
    add rdx, rax
    lea rax, [rdx + THREAD_STACK_SIZE]
    and rax, -16
    mov qword [r14], r12
    mov qword [r14 + 8], r13
    mov qword [r14 + 16], rax        ; stack top
    mov qword [r14 + 24], THREAD_STACK_SIZE
    mov qword [r14 + 32], 0          ; kernel child_tid word
    mov qword [r14 + 40], r15        ; static pool index
    test rbx, rbx
    jle .spawn_payload_ready
    ; Payload area for this slot, copied byte-wise before the clone.
    mov rax, r15
    shl rax, 12                      ; THREAD_PAYLOAD_PAGE stride
    lea rdi, [rel protea_thread_payloads]
    add rdi, rax
    mov qword [r14 + 8], rdi         ; child argument: pointer to the copy
    mov rsi, r13
    mov rcx, rbx
    cld
    rep movsb
.spawn_payload_ready:
    mov rsi, qword [r14 + 16]        ; clone stack = this slot's stack top
%else
    ; Reuse a joined mapping when one is cached; otherwise map a private
    ; context page, a payload page, and the child stack in one syscall.
    call protea_thread_map_acquire
    test rax, rax
    js .spawn_release_slot
    mov r14, rax
    mov qword [r14], r12
    mov qword [r14 + 8], r13
    mov qword [r14 + 16], 0
    mov qword [r14 + 24], THREAD_MAP_SIZE
    mov qword [r14 + 32], 0          ; kernel child_tid word
    mov qword [r14 + 40], 0          ; reserved

    ; Keep the first page for the context, the second for the payload copy,
    ; and use the remaining mapping as a private 1 MiB stack.
    lea r15, [r14 + THREAD_CONTEXT_PAGE + THREAD_PAYLOAD_PAGE]
    mov qword [r14 + 16], r15
    test rbx, rbx
    jle .spawn_heap_payload_ready
    lea rdi, [r14 + THREAD_CONTEXT_PAGE]
    mov qword [r14 + 8], rdi         ; child argument: pointer to the copy
    mov rsi, r13
    mov rcx, rbx
    cld
    rep movsb
.spawn_heap_payload_ready:

    ; Linux clone's child resumes after syscall with RSP set to child_stack.
    ; R12 is callee-saved and carries the context address into the child.
    lea rsi, [r15 + THREAD_STACK_SIZE]
    and rsi, -16
%endif
    mov rdi, (CLONE_VM | CLONE_FS | CLONE_FILES | CLONE_SIGHAND | CLONE_THREAD | CLONE_SYSVSEM | CLONE_PARENT_SETTID | CLONE_CHILD_SETTID | CLONE_CHILD_CLEARTID)
    lea rdx, [r14 + 32]            ; initialize handle TID before parent returns
    lea r10, [r14 + 32]            ; kernel clears and futex-wakes this on exit
    xor r8d, r8d
    mov r12, r14
    mov eax, SYS_CLONE
    syscall
    test rax, rax
    jz .thread_child
    test rax, rax
    js .spawn_free_stack

    ; Parent returns the context handle. The child_tid word is initialized by
    ; the kernel because CLONE_CHILD_SETTID was requested.
    mov rax, r14
    add rsp, 16
    pop r15
    pop r14
    pop r13
    pop r12
    pop rbx
    ret

.thread_child:
    ; Entry is on a fresh stack, so do not run the parent's epilogue.
    mov rdi, qword [r12 + 8]
    call qword [r12]
    lock dec qword [rel protea_thread_active]
    mov eax, SYS_EXIT
    xor edi, edi
    syscall
    ud2

.spawn_free_stack:
%ifdef PROTEA_NO_HEAP
    mov rdi, qword [r14 + 40]
    call protea_thread_static_free
%else
    mov rdi, r14
    mov esi, THREAD_MAP_SIZE
    mov eax, SYS_MUNMAP
    syscall
%endif
.spawn_release_slot:
    lock dec qword [rel protea_thread_active]
.spawn_fail_no_reservation:
    xor eax, eax
    add rsp, 16
    pop r15
    pop r14
    pop r13
    pop r12
    pop rbx
    ret

; RDI=context. Waits for kernel to clear child_tid and wakes on futex. Handles
; exactly one joiner; success frees the combined context/stack mapping.
protea_thread_join:
    test rdi, rdi
    jz .join_fail
    push r12
    mov r12, rdi
.join_wait:
    mov eax, dword [r12 + 32]
    test eax, eax
    jz .join_done
    lea rdi, [r12 + 32]
    xor esi, esi                   ; FUTEX_WAIT (shared)
    mov edx, eax                   ; expected TID
    xor r10d, r10d                 ; timeout = NULL
    xor r8d, r8d
    xor r9d, r9d
    mov eax, SYS_FUTEX
    syscall
    jmp .join_wait                 ; EAGAIN/EINTR and spurious wake are safe
.join_done:
%ifdef PROTEA_NO_HEAP
    mov rdi, qword [r12 + 40]
    call protea_thread_static_free
%else
    mov rdi, r12
    call protea_thread_map_release
%endif
    mov eax, 1
    pop r12
    ret
.join_fail:
    xor eax, eax
    ret

protea_thread_yield:
    mov eax, SYS_SCHED_YIELD
    syscall
    xor eax, eax
    ret

; CPU spin-loop hint for nonblocking algorithms. Does not yield the OS thread.
protea_thread_spin_loop:
    pause
    ret

; RDI=milliseconds. Returns true if nanosleep completed, false on invalid
; duration or interruption. Negative durations are rejected.
protea_thread_sleep_ms:
    test rdi, rdi
    js .sleep_fail
    push r12
    sub rsp, 16
    mov rax, rdi
    xor edx, edx
    mov ecx, 1000
    div rcx
    mov qword [rsp], rax            ; seconds
    imul rdx, rdx, 1000000
    mov qword [rsp + 8], rdx        ; nanoseconds
    mov rdi, rsp
    xor esi, esi
    mov eax, SYS_NANOSLEEP
    syscall
    test rax, rax
    setns al
    movzx eax, al
    add rsp, 16
    pop r12
    ret
.sleep_fail:
    xor eax, eax
    ret

; Count CPUs in the process affinity mask (sched_getaffinity), not the host's
; total online CPUs. Baseline x86-64 instructions only.
protea_runtime_cpu_count:
    sub rsp, 128
    xor edi, edi                   ; pid=0 (calling thread)
    mov esi, 128                   ; cpusetsize
    mov rdx, rsp                   ; cpu_set_t buffer
    mov eax, SYS_SCHED_GETAFFINITY
    syscall
    test rax, rax
    js .cpu_count_fallback
    xor eax, eax                   ; count
    mov rsi, rsp
    mov ecx, 16
.cpu_word:
    mov rdx, qword [rsi]
.cpu_bit:
    test rdx, rdx
    jz .cpu_next_word
    lea r8, [rdx - 1]
    and rdx, r8                    ; clear lowest set bit
    inc rax
    jmp .cpu_bit
.cpu_next_word:
    add rsi, 8
    dec ecx
    jnz .cpu_word
    test rax, rax
    jnz .cpu_count_done
.cpu_count_fallback:
    mov eax, 1
.cpu_count_done:
    add rsp, 128
    ret

; Current effective max number of concurrent Protea child threads. Lazy default
; is the CPU affinity count. A positive set_parallelism(n) overrides it.
protea_runtime_parallelism:
    mov rax, qword [rel protea_runtime_max_threads]
    test rax, rax
    jnz .parallelism_done
    sub rsp, 8
    call protea_runtime_cpu_count
    add rsp, 8
.parallelism_done:
    ret

; RDI=new positive limit. Returns previous configured/effective limit; zero or
; negative values are rejected and return zero without changing the setting.
protea_runtime_set_parallelism:
    test rdi, rdi
    jle .set_parallelism_fail
    mov rax, qword [rel protea_runtime_max_threads]
    test rax, rax
    jnz .set_parallelism_store
    push rdi
    call protea_runtime_cpu_count
    pop rdi
.set_parallelism_store:
    mov qword [rel protea_runtime_max_threads], rdi
    ret
.set_parallelism_fail:
    xor eax, eax
    ret


; Query the effective child-thread limit with zero, or set a positive limit.
; Returns the previous effective limit when setting it.
protea_runtime_maxprocs:
    test rdi, rdi
    jg protea_runtime_set_parallelism
    sub rsp, 8
    call protea_runtime_parallelism
    add rsp, 8
    ret

; Return the Linux thread ID for the calling Protea thread.
protea_thread_current_id:
    mov eax, SYS_GETTID
    syscall
    ret

; Pin the calling OS thread to one logical CPU ID (0..1023). Returns bool.
; The CPU must already be permitted by the process/container affinity mask.
protea_thread_pin_cpu:
    test rdi, rdi
    js .pin_cpu_fail
    cmp rdi, 1023
    ja .pin_cpu_fail
    push r12
    sub rsp, 128
    mov r12, rdi
    ; Zero the 1024-CPU affinity mask.
    mov rdi, rsp
    xor eax, eax
    mov ecx, 16
    rep stosq
    ; Set exactly one bit in the requested CPU's 64-bit word.
    mov rax, r12
    mov ecx, r12d
    and ecx, 63
    mov edx, 1
    shl rdx, cl
    shr rax, 6
    mov qword [rsp + rax * 8], rdx
    xor edi, edi                   ; pid=0 means calling thread
    mov esi, 128
    mov rdx, rsp
    mov eax, SYS_SCHED_SETAFFINITY
    syscall
    test rax, rax
    setns al
    movzx eax, al
    add rsp, 128
    pop r12
    ret
.pin_cpu_fail:
    xor eax, eax
    ret

; Return the CPU on which this OS thread is currently running, or -1.
protea_runtime_current_cpu:
    mov eax, SYS_SCHED_GETCPU
    syscall
    ret


; ---------------------------------------------------------------------------
; Reusable task pool.
;
; Pool layout (all offsets relative to the mmap base):
;   0 workers, 8 capacity, 16 head, 24 tail, 32 queued, 40 outstanding,
;   48 stopping, 56 spin lock (dword), 60 work sequence (dword),
;   64 idle sequence (dword), 72 mapping size, 80 handles*, 88 queue*.
; Queue entries are { function pointer, argument } pairs.
; Submission is non-blocking and returns false when the bounded queue is full.
; pool_free stops accepting work, drains queued work, joins workers and unmaps.
; Do not race submit/wait/free against pool destruction.
; ---------------------------------------------------------------------------

; RDI=worker count, RSI=queue capacity. Returns pool* or null.
protea_task_pool_new:
    test rdi, rdi
    jle .pool_new_fail
    cmp rdi, 1024
    ja .pool_new_fail
    test rsi, rsi
    jle .pool_new_fail
    cmp rsi, 1048576
    ja .pool_new_fail
    push r12
    push r13
    push r14
    push r15
    sub rsp, 8
    mov r13, rdi                    ; worker count
    mov r14, rsi                    ; queue capacity

    ; map_size = page_align(96 + workers*8 + capacity*16)
    mov rax, r13
    shl rax, 3
    mov rdx, r14
    shl rdx, 4
    add rax, rdx
    add rax, 96 + 4095
    and rax, -4096
    mov r15, rax

%ifdef PROTEA_NO_HEAP
    mov rdi, r15
    call protea_task_pool_static_alloc
    test rax, rax
    jz .pool_new_fail_stack
%else
    mov eax, SYS_MMAP
    xor edi, edi
    mov rsi, r15
    mov edx, PROT_READ_WRITE
    mov r10d, MAP_PRIVATE_ANON
    mov r8, -1
    xor r9d, r9d
    syscall
    test rax, rax
    js .pool_new_fail_stack
%endif
    mov r12, rax

    mov qword [r12], r13
    mov qword [r12 + 8], r14
    mov qword [r12 + 72], r15
    lea rax, [r12 + 96]
    mov qword [r12 + 80], rax
    lea rdx, [rax + r13 * 8]
    mov qword [r12 + 88], rdx

    xor r15d, r15d                 ; workers created
.pool_new_spawn_loop:
    cmp r15, r13
    jae .pool_new_success
    lea rdi, [rel protea_task_pool_worker]
    mov rsi, r12
    call protea_thread_spawn
    test rax, rax
    jz .pool_new_rollback
    mov rdx, qword [r12 + 80]
    mov qword [rdx + r15 * 8], rax
    inc r15
    jmp .pool_new_spawn_loop

.pool_new_success:
    mov rax, r12
    add rsp, 8
    pop r15
    pop r14
    pop r13
    pop r12
    ret

.pool_new_rollback:
    mov dword [r12 + 48], 1
    lock inc dword [r12 + 60]
    lea rdi, [r12 + 60]
    mov esi, FUTEX_WAKE
    mov edx, FUTEX_WAKE_ALL
    xor r10d, r10d
    xor r8d, r8d
    xor r9d, r9d
    mov eax, SYS_FUTEX
    syscall
    xor r14d, r14d
.pool_new_join_created:
    cmp r14, r15
    jae .pool_new_unmap
    mov rdx, qword [r12 + 80]
    mov rdi, qword [rdx + r14 * 8]
    call protea_thread_join
    inc r14
    jmp .pool_new_join_created
.pool_new_unmap:
%ifndef PROTEA_NO_HEAP
    mov rdi, r12
    mov rsi, qword [r12 + 72]
    mov eax, SYS_MUNMAP
    syscall
%endif
.pool_new_fail_stack:
    add rsp, 8
    pop r15
    pop r14
    pop r13
    pop r12
.pool_new_fail:
    xor eax, eax
    ret

; RDI=pool, RSI=fn(i64)->void, RDX=argument. Returns bool.
protea_task_pool_submit:
    test rdi, rdi
    jz .pool_submit_fail
    test rsi, rsi
    jz .pool_submit_fail
    push r12
    push r13
    push r14
    push r15
    mov r12, rdi
    mov r13, rsi
    mov r14, rdx
.pool_submit_lock:
    mov eax, 1
    xchg eax, dword [r12 + 56]
    test eax, eax
    jz .pool_submit_locked
    pause
    jmp .pool_submit_lock
.pool_submit_locked:
    cmp dword [r12 + 48], 0
    jne .pool_submit_unlock_fail
    mov rax, qword [r12 + 32]
    cmp rax, qword [r12 + 8]
    jae .pool_submit_unlock_fail
    ; Only the empty->non-empty transition needs to notify sleeping workers.
    ; Keep the decision while holding the queue lock to avoid lost wakeups.
    test rax, rax
    setz r11b
    mov r15, qword [r12 + 88]
    mov rax, qword [r12 + 24]
    shl rax, 4
    add r15, rax
    mov qword [r15], r13
    mov qword [r15 + 8], r14
    inc qword [r12 + 24]
    mov rax, qword [r12 + 24]
    cmp rax, qword [r12 + 8]
    jb .pool_submit_tail_ok
    mov qword [r12 + 24], 0
.pool_submit_tail_ok:
    inc qword [r12 + 32]
    lock inc qword [r12 + 40]
    lock inc dword [r12 + 60]
    mov dword [r12 + 56], 0
    test r11b, r11b
    jz .pool_submit_accepted
    ; A single broadcast per empty->non-empty transition lets the whole
    ; worker set participate in a newly arrived batch without waking them
    ; once per individual task.
    lea rdi, [r12 + 60]
    mov esi, FUTEX_WAKE
    mov edx, FUTEX_WAKE_ALL
    xor r10d, r10d
    xor r8d, r8d
    xor r9d, r9d
    mov eax, SYS_FUTEX
    syscall
.pool_submit_accepted:
    mov eax, 1
    jmp .pool_submit_return
.pool_submit_unlock_fail:
    mov dword [r12 + 56], 0
    xor eax, eax
.pool_submit_return:
    pop r15
    pop r14
    pop r13
    pop r12
    ret
.pool_submit_fail:
    xor eax, eax
    ret

; Pointer-signature alias; ABI is identical to pool_submit.
protea_task_pool_submit_ptr:
    jmp protea_task_pool_submit

; RDI=pool, RSI=fn, RDX=shared argument, RCX=count. Atomically enqueue
; count copies of the same task. The batch is all-or-nothing and non-blocking.
; Returns false if count is zero, exceeds capacity, the pool is stopping, or
; the entire batch does not fit in the currently available queue slots.
protea_task_pool_submit_batch:
    test rdi, rdi
    jz .pool_batch_fail_no_stack
    test rsi, rsi
    jz .pool_batch_fail_no_stack
    test rcx, rcx
    jz .pool_batch_fail_no_stack
    push rbx
    push r12
    push r13
    push r14
    push r15
    mov r12, rdi
    mov r13, rsi
    mov r14, rdx
    mov r15, rcx
.pool_batch_lock:
    mov eax, 1
    xchg eax, dword [r12 + 56]
    test eax, eax
    jz .pool_batch_locked
    pause
    jmp .pool_batch_lock
.pool_batch_locked:
    cmp dword [r12 + 48], 0
    jne .pool_batch_unlock_fail
    ; Reject atomically if the complete batch cannot fit.
    mov rax, qword [r12 + 8]
    cmp r15, rax
    ja .pool_batch_unlock_fail
    sub rax, r15
    mov rdx, qword [r12 + 32]
    cmp rdx, rax
    ja .pool_batch_unlock_fail

    ; Remember whether workers may be asleep before publishing the batch.
    test rdx, rdx
    setz r11b
    mov rbx, qword [r12 + 24]
    mov rdx, r15
.pool_batch_insert_loop:
    mov rax, qword [r12 + 88]
    mov rcx, rbx
    shl rcx, 4
    add rax, rcx
    mov qword [rax], r13
    mov qword [rax + 8], r14
    inc rbx
    cmp rbx, qword [r12 + 8]
    jb .pool_batch_tail_ok
    xor ebx, ebx
.pool_batch_tail_ok:
    dec rdx
    jnz .pool_batch_insert_loop

    mov qword [r12 + 24], rbx
    add qword [r12 + 32], r15
    lock add qword [r12 + 40], r15
    lock inc dword [r12 + 60]
    mov dword [r12 + 56], 0
    test r11b, r11b
    jz .pool_batch_accepted
    ; One broadcast wakes the worker set for the newly published batch.
    lea rdi, [r12 + 60]
    mov esi, FUTEX_WAKE
    mov edx, FUTEX_WAKE_ALL
    xor r10d, r10d
    xor r8d, r8d
    xor r9d, r9d
    mov eax, SYS_FUTEX
    syscall
.pool_batch_accepted:
    mov eax, 1
    jmp .pool_batch_return
.pool_batch_unlock_fail:
    mov dword [r12 + 56], 0
    xor eax, eax
.pool_batch_return:
    pop r15
    pop r14
    pop r13
    pop r12
    pop rbx
    ret
.pool_batch_fail_no_stack:
    xor eax, eax
    ret

; Pointer-signature alias; task and shared argument are pointer-typed in the
; manifest, while the machine-level ABI is identical to the integer variant.
protea_task_pool_submit_ptr_batch:
    jmp protea_task_pool_submit_batch

; RDI=pool. Wait until all accepted tasks have completed. Returns bool.
protea_task_pool_wait:
    test rdi, rdi
    jz .pool_wait_fail
    push r12
    push r13
    mov r12, rdi
.pool_wait_loop:
.pool_wait_lock:
    mov eax, 1
    xchg eax, dword [r12 + 56]
    test eax, eax
    jz .pool_wait_locked
    pause
    jmp .pool_wait_lock
.pool_wait_locked:
    cmp qword [r12 + 40], 0
    je .pool_wait_done_locked
    mov r13d, dword [r12 + 64]
    mov dword [r12 + 56], 0
    lea rdi, [r12 + 64]
    mov esi, FUTEX_WAIT
    mov edx, r13d
    xor r10d, r10d
    xor r8d, r8d
    xor r9d, r9d
    mov eax, SYS_FUTEX
    syscall
    jmp .pool_wait_loop
.pool_wait_done_locked:
    mov dword [r12 + 56], 0
    mov eax, 1
    pop r13
    pop r12
    ret
.pool_wait_fail:
    xor eax, eax
    ret

; RDI=pool. Stop, drain, join all workers and release the mapping.
protea_task_pool_free:
    test rdi, rdi
    jz .pool_free_fail
    push r12
    push r13
    push r14
    mov r12, rdi
.pool_free_lock:
    mov eax, 1
    xchg eax, dword [r12 + 56]
    test eax, eax
    jz .pool_free_locked
    pause
    jmp .pool_free_lock
.pool_free_locked:
    mov dword [r12 + 48], 1
    lock inc dword [r12 + 60]
    mov dword [r12 + 56], 0
    lea rdi, [r12 + 60]
    mov esi, FUTEX_WAKE
    mov edx, FUTEX_WAKE_ALL
    xor r10d, r10d
    xor r8d, r8d
    xor r9d, r9d
    mov eax, SYS_FUTEX
    syscall

    xor r14d, r14d
    mov r13, qword [r12]
.pool_free_join_loop:
    cmp r14, r13
    jae .pool_free_unmap
    mov rdx, qword [r12 + 80]
    mov rdi, qword [rdx + r14 * 8]
    call protea_thread_join
    inc r14
    jmp .pool_free_join_loop
.pool_free_unmap:
%ifdef PROTEA_NO_HEAP
    ; The static pool block is reclaimed when the process exits.
    mov eax, 1
%else
    mov rdi, r12
    mov rsi, qword [r12 + 72]
    mov eax, SYS_MUNMAP
    syscall
    test rax, rax
    setns al
    movzx eax, al
%endif
    pop r14
    pop r13
    pop r12
    ret
.pool_free_fail:
    xor eax, eax
    ret

; Internal worker entry point, invoked by the existing 1:1 thread layer.
; RDI=pool pointer.
protea_task_pool_worker:
    ; Keep a small private batch on this worker's stack. Five saved registers
    ; leave RSP 16-byte aligned at call sites; the 8-entry buffer is 128 bytes.
    push r12
    push r13
    push r14
    push r15
    push rbx
    sub rsp, TASK_POOL_WORKER_BATCH * 16
    mov r12, rdi
.pool_worker_loop:
.pool_worker_lock:
    mov eax, 1
    xchg eax, dword [r12 + 56]
    test eax, eax
    jz .pool_worker_locked
    pause
    jmp .pool_worker_lock
.pool_worker_locked:
    cmp qword [r12 + 32], 0
    jne .pool_worker_take
    cmp dword [r12 + 48], 0
    jne .pool_worker_exit_locked
    mov r13d, dword [r12 + 60]
    mov dword [r12 + 56], 0
    lea rdi, [r12 + 60]
    mov esi, FUTEX_WAIT
    mov edx, r13d
    xor r10d, r10d
    xor r8d, r8d
    xor r9d, r9d
    mov eax, SYS_FUTEX
    syscall
    jmp .pool_worker_loop

.pool_worker_take:
    ; Claim up to TASK_POOL_WORKER_BATCH FIFO entries under one queue lock.
    ; Copy entries to the private stack buffer so callbacks run without the lock.
    mov r13, qword [r12 + 32]
    cmp r13, TASK_POOL_WORKER_BATCH
    jbe .pool_worker_batch_count_ready
    mov r13d, TASK_POOL_WORKER_BATCH
.pool_worker_batch_count_ready:
    mov r14, qword [r12 + 16]       ; current queue head
    mov rbx, qword [r12 + 88]        ; queue base
    xor r15d, r15d                   ; copied entries
.pool_worker_batch_copy:
    mov rax, r14
    shl rax, 4
    add rax, rbx
    mov rdx, qword [rax]
    mov rcx, r15
    shl rcx, 4
    mov qword [rsp + rcx], rdx
    mov rdx, qword [rax + 8]
    mov qword [rsp + rcx + 8], rdx
    inc r14
    cmp r14, qword [r12 + 8]
    jb .pool_worker_batch_head_ok
    xor r14d, r14d
.pool_worker_batch_head_ok:
    inc r15
    cmp r15, r13
    jb .pool_worker_batch_copy
    mov qword [r12 + 16], r14
    sub qword [r12 + 32], r13
    mov dword [r12 + 56], 0

    ; Run the claimed batch outside the queue lock. Completion remains an
    ; independent atomic decrement, with a wake only on outstanding -> zero.
    xor r14d, r14d
.pool_worker_batch_execute:
    mov rax, r14
    shl rax, 4
    mov rdx, qword [rsp + rax]
    mov rdi, qword [rsp + rax + 8]
    call rdx
.pool_worker_done:
    lock dec qword [r12 + 40]
    jnz .pool_worker_batch_next
    lock inc dword [r12 + 64]
    lea rdi, [r12 + 64]
    mov esi, FUTEX_WAKE
    mov edx, FUTEX_WAKE_ALL
    xor r10d, r10d
    xor r8d, r8d
    xor r9d, r9d
    mov eax, SYS_FUTEX
    syscall
.pool_worker_batch_next:
    inc r14
    cmp r14, r13
    jb .pool_worker_batch_execute
    jmp .pool_worker_loop

.pool_worker_exit_locked:
    mov dword [r12 + 56], 0
    add rsp, TASK_POOL_WORKER_BATCH * 16
    pop rbx
    pop r15
    pop r14
    pop r13
    pop r12
    ret

; Scoped threads: a scope owns a fixed set of spawned threads and joins them
; all before returning. Layout: [0] i64 count, [8..] 64 *u8 handles.

global protea_thread_scope_new
global protea_thread_scope_spawn
global protea_thread_scope_join_all
global protea_thread_scope
global protea_thread_scope_free

protea_thread_scope_new:
%ifdef PROTEA_NO_HEAP
    call protea_thread_scope_alloc
    test rax, rax
    jz .scn_fail
%else
    mov eax, SYS_MMAP
    xor edi, edi
    mov esi, 4096
    mov edx, PROT_READ_WRITE
    mov r10d, MAP_PRIVATE_ANON
    mov r8, -1
    xor r9d, r9d
    syscall
    test rax, rax
    js .scn_fail
%endif
    mov qword [rax], 0
    ret
.scn_fail:
    xor eax, eax
    ret

protea_thread_scope_spawn:
    ; RDI=scope, RSI=task fn(*u8)->void, RDX=arg
    test rdi, rdi
    jz .scs_fail
    push rbx
    push r12
    push r13
    mov r12, rdi               ; scope
    mov r13, rsi               ; task
    mov rbx, rdx               ; arg
    mov rax, qword [r12]
    cmp rax, 64
    jge .scs_full
    ; spawn
    mov rdi, r13
    mov rsi, rbx
    call protea_thread_spawn
    test rax, rax
    jz .scs_done_pop
    ; store handle
    mov rcx, qword [r12]
    mov qword [r12 + 8 + rcx*8], rax
    inc rcx
    mov qword [r12], rcx
.scs_done_pop:
    pop r13
    pop r12
    pop rbx
    ret
.scs_full:
    xor eax, eax
    pop r13
    pop r12
    pop rbx
    ret
.scs_fail:
    xor eax, eax
    ret

protea_thread_scope_join_all:
    test rdi, rdi
    jz .scj_done
    push rbx
    push r12
    mov r12, rdi
    xor rbx, rbx
.scj_loop:
    cmp rbx, qword [r12]
    jge .scj_reset
    mov rdi, qword [r12 + 8 + rbx*8]
    call protea_thread_join
    inc rbx
    jmp .scj_loop
.scj_reset:
    mov qword [r12], 0
    pop r12
    pop rbx
.scj_done:
    ret

protea_thread_scope:
    ; RDI=scope_fn fn(*u8)->void
    test rdi, rdi
    jz .sc_done
    push r12
    push r14
    sub rsp, 8
    mov r14, rdi               ; scope_fn
    ; allocate scope
    call protea_thread_scope_new
    test rax, rax
    jz .sc_done_pop
    mov r12, rax               ; scope ptr
    mov rdi, rax
    call r14                   ; scope_fn(scope)
    mov rdi, r12
    call protea_thread_scope_join_all
    ; free
    mov rdi, r12
%ifdef PROTEA_NO_HEAP
    call protea_thread_scope_release
%else
    mov esi, 4096
    mov eax, SYS_MUNMAP
    syscall
%endif
.sc_done_pop:
    add rsp, 8
    pop r14
    pop r12
.sc_done:
    ret

protea_thread_scope_free:
    test rdi, rdi
    jz .scf_done
%ifdef PROTEA_NO_HEAP
    call protea_thread_scope_release
%else
    mov esi, 4096
    mov eax, SYS_MUNMAP
    syscall
%endif
.scf_done:
    ret
