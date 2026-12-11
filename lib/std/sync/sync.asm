; Futex-backed synchronization primitives for Linux x86-64.
;
; WaitGroup-style counters, mutexes, spinlocks, rwlocks, barriers, condition
; variables, once cells, and arcs all use the same handle layout. Every handle
; comes from a static slot pool instead of a private 4 KiB mapping, and freeing
; a handle returns its slot for reuse.

bits 64
default rel

extern protea_thread_yield:weak
%define SYS_FUTEX 202
%define FUTEX_WAIT 0
%define FUTEX_WAKE 1
%define FUTEX_WAKE_ALL 0x7fffffff

%define PROTEA_SYNC_SLOTS 128
%define PROTEA_SYNC_SLOT_SIZE 4096

section .bss
alignb 16
protea_sync_area: resb PROTEA_SYNC_SLOTS * PROTEA_SYNC_SLOT_SIZE
section .data
align 8
protea_sync_mask: dq -1          ; PROTEA_SYNC_SLOTS free slots
protea_sync_lock: dd 0

section .text

; Internal: a zeroed 4096-byte handle. Returns its address, or -1 when the
; static pool is exhausted.
protea_sync_page_new:
    push rbx
.sync_alloc_lock:
    xor r8d, r8d
.sync_alloc_spin:
    mov eax, 1
    xchg eax, [rel protea_sync_lock]
    test eax, eax
    jz .sync_alloc_locked
    pause
    inc r8d
    cmp r8d, 64
    jb .sync_alloc_spin
    mov rax, protea_thread_yield
    test rax, rax
    jz .sync_alloc_lock
    call rax
    jmp .sync_alloc_lock
.sync_alloc_locked:
    mov rbx, [rel protea_sync_mask]
    test rbx, rbx
    jz .sync_alloc_full
    bsf rcx, rbx
    btr rbx, rcx
    mov [rel protea_sync_mask], rbx
    mov dword [rel protea_sync_lock], 0
    mov rax, rcx
    shl rax, 12
    lea rdx, [rel protea_sync_area]
    add rax, rdx
    ; Zero the slot so a reused handle starts from a clean state.
    mov rdi, rax
    push rax
    xor eax, eax
    mov ecx, PROTEA_SYNC_SLOT_SIZE / 8
    rep stosq
    pop rax
    pop rbx
    ret
.sync_alloc_full:
    mov dword [rel protea_sync_lock], 0
    mov rax, -1
    pop rbx
    ret

; Internal: RDI=handle returned by protea_sync_page_new.
protea_sync_page_free:
    test rdi, rdi
    jz .sync_free_done
    lea rax, [rel protea_sync_area]
    mov rcx, rdi
    sub rcx, rax
    shr rcx, 12
    cmp rcx, PROTEA_SYNC_SLOTS
    jae .sync_free_done
.sync_free_lock:
    xor r8d, r8d
.sync_free_spin:
    mov eax, 1
    xchg eax, [rel protea_sync_lock]
    test eax, eax
    jz .sync_free_locked
    pause
    inc r8d
    cmp r8d, 64
    jb .sync_free_spin
    mov rax, protea_thread_yield
    test rax, rax
    jz .sync_free_lock
    call rax
    jmp .sync_free_lock
.sync_free_locked:
    mov rax, 1
    shl rax, cl
    or [rel protea_sync_mask], rax
    mov dword [rel protea_sync_lock], 0
.sync_free_done:
    ret
global protea_waitgroup_new
global protea_waitgroup_add
global protea_waitgroup_done
global protea_waitgroup_wait
global protea_waitgroup_free

; Header is one 32-bit counter in a zero-initialized static slot.
protea_waitgroup_new:
    call protea_sync_page_new
    test rax, rax
    js .new_fail
    ret
.new_fail:
    xor eax, eax
    ret

; RDI=group RSI=delta. Reject negative/overflowing counters. Wake all when 0.
protea_waitgroup_add:
    test rdi, rdi
    jz .add_fail
    cmp rsi, 0x7fffffff
    jg .add_fail
    cmp rsi, -0x80000000
    jl .add_fail
    mov r8d, esi
.add_retry:
    mov eax, dword [rdi]
    mov ecx, eax
    add ecx, r8d
    js .add_fail
    mov edx, 0x7fffffff
    cmp ecx, edx
    ja .add_fail
    lock cmpxchg dword [rdi], ecx
    jne .add_retry
    test ecx, ecx
    jnz .add_ok
    mov esi, FUTEX_WAKE
    mov edx, FUTEX_WAKE_ALL
    mov eax, SYS_FUTEX
    syscall
.add_ok:
    mov eax, 1
    ret
.add_fail:
    xor eax, eax
    ret

; RDI=group. Equivalent to Add(-1).
protea_waitgroup_done:
    ; Use a sign-extended i64 delta. Writing only ESI would turn -1 into
    ; 4294967295 in RSI and make waitgroup_add reject the decrement.
    mov rsi, -1
    jmp protea_waitgroup_add

; RDI=group. Wait until the counter reaches zero.
protea_waitgroup_wait:
    test rdi, rdi
    jz .wait_fail
.wait_retry:
    mov eax, dword [rdi]
    test eax, eax
    jz .wait_ok
    mov edx, eax
    xor esi, esi                   ; FUTEX_WAIT
    xor r10d, r10d
    xor r8d, r8d
    xor r9d, r9d
    mov eax, SYS_FUTEX
    syscall
    jmp .wait_retry
.wait_ok:
    mov eax, 1
    ret
.wait_fail:
    xor eax, eax
    ret

; RDI=group. The caller must ensure that no task is still using it.
protea_waitgroup_free:
    test rdi, rdi
    jz .free_done
    call protea_sync_page_free
.free_done:
    ret

; Futex-backed mutual exclusion lock. State: 0=unlocked, 1=locked, 2=locked+waiters.
global protea_mutex_new
global protea_mutex_lock
global protea_mutex_try_lock
global protea_mutex_unlock
global protea_mutex_free

protea_mutex_new:
    call protea_sync_page_new
    test rax, rax
    js .mutex_new_fail
    ret
.mutex_new_fail:
    xor eax, eax
    ret

; RDI=mutex. Blocks until acquired.
protea_mutex_lock:
    test rdi, rdi
    jz .mutex_lock_done
    ; One word holds both fields: bit 0 = locked, bits 1..31 = parked waiters.
    xor eax, eax
    mov ecx, 1
    lock cmpxchg dword [rdi], ecx
    je .mutex_lock_done            ; uncontended and no queue: fast path
.mutex_lock_wait:
    ; Contended path: claim the lock in the contended state (2) instead of 1.
    ; A waiter woken by an unlock used to reacquire with 1, which lost the
    ; "still contended" bit, so the next unlock skipped the wake for the threads
    ; still parked on 2 and they slept forever. Taking it with 2 keeps the chain
    ; alive; the requested state is already 2 when the exchange parks.
    mov eax, dword [rdi]
    cmp eax, 2
    je .mutex_lock_park            ; already marked contended: do not dirty the line again
    mov eax, 2
    xchg eax, dword [rdi]
    test eax, eax
    jz .mutex_lock_done            ; the lock was free: acquired in state 2
.mutex_lock_park:
    mov esi, FUTEX_WAIT
    mov edx, 2                     ; expected value: locked with waiters
    xor r10d, r10d
    xor r8d, r8d
    xor r9d, r9d
    mov eax, SYS_FUTEX
    syscall
    jmp .mutex_lock_wait
.mutex_lock_done:
    ret

; RDI=mutex. Returns 1 on success, 0 otherwise.
protea_mutex_try_lock:
    test rdi, rdi
    jz .mutex_try_fail
    xor eax, eax
    mov ecx, 1
    lock cmpxchg dword [rdi], ecx
    je .mutex_try_ok
.mutex_try_fail:
    xor eax, eax
    ret
.mutex_try_ok:
    mov eax, 1
    ret

; RDI=mutex.
protea_mutex_unlock:
    test rdi, rdi
    jz .mutex_unlock_done
    xor eax, eax
    xchg dword [rdi], eax
    cmp eax, 2
    jne .mutex_unlock_done
    mov esi, FUTEX_WAKE
    mov edx, 1
    mov eax, SYS_FUTEX
    syscall
.mutex_unlock_done:
    ret

protea_mutex_free:
    test rdi, rdi
    jz .mutex_free_done
    call protea_sync_page_free
.mutex_free_done:
    ret

; Spinlock: state 0=unlocked, 1=locked. Uses test-and-set with pause.
global protea_spinlock_new
global protea_spinlock_lock
global protea_spinlock_try_lock
global protea_spinlock_unlock
global protea_spinlock_free

protea_spinlock_new:
    call protea_sync_page_new
    test rax, rax
    js .spin_new_fail
    ret
.spin_new_fail:
    xor eax, eax
    ret

protea_spinlock_lock:
    test rdi, rdi
    jz .spin_lock_done
.spin_lock_retry:
    xor eax, eax
    mov ecx, 1
    lock cmpxchg dword [rdi], ecx
    je .spin_lock_done
    pause
    jmp .spin_lock_retry
.spin_lock_done:
    ret

protea_spinlock_try_lock:
    test rdi, rdi
    jz .spin_try_fail
    xor eax, eax
    mov ecx, 1
    lock cmpxchg dword [rdi], ecx
    je .spin_try_ok
.spin_try_fail:
    xor eax, eax
    ret
.spin_try_ok:
    mov eax, 1
    ret

protea_spinlock_unlock:
    test rdi, rdi
    jz .spin_unlock_done
    mov dword [rdi], 0
.spin_unlock_done:
    ret

protea_spinlock_free:
    test rdi, rdi
    jz .spin_free_done
    call protea_sync_page_free
.spin_free_done:
    ret

; Arc: refcounted handle over an opaque *u8 data pointer.
; Layout: [0] i64 refcount, [8] *u8 data.
global protea_arc_new
global protea_arc_clone
global protea_arc_drop
global protea_arc_count
global protea_arc_get

protea_arc_new:
    ; RDI=data
    push rdi
    call protea_sync_page_new
    pop rdi
    test rax, rax
    js .arc_new_fail
    mov qword [rax], 1
    mov qword [rax + 8], rdi
    ret
.arc_new_fail:
    xor eax, eax
    ret

protea_arc_clone:
    test rdi, rdi
    jz .arc_clone_null
    ; atomic increment refcount
    mov rax, 1
    lock xadd qword [rdi], rax
    ; rax old count; ignore
.arc_clone_null:
    mov rax, rdi
    ret

protea_arc_drop:
    test rdi, rdi
    jz .arc_drop_false
    mov rax, -1
    lock xadd qword [rdi], rax
    ; rax was old count
    cmp rax, 1
    jne .arc_drop_notlast
    ; last: munmap handle (data not freed)
    push rdi
    call protea_sync_page_free
    pop rdi
    mov eax, 1
    ret
.arc_drop_notlast:
    xor eax, eax
    ret
.arc_drop_false:
    xor eax, eax
    ret

protea_arc_count:
    test rdi, rdi
    jz .arc_count_zero
    mov rax, qword [rdi]
    ret
.arc_count_zero:
    xor eax, eax
    ret

protea_arc_get:
    test rdi, rdi
    jz .arc_get_null
    mov rax, qword [rdi + 8]
    ret
.arc_get_null:
    xor eax, eax
    ret

; Typed mutex protecting an i64 value. Layout: [0] i32 state, [8] i64 value.
global protea_mutex_i64_new
global protea_mutex_i64_lock
global protea_mutex_i64_try_lock
global protea_mutex_i64_unlock
global protea_mutex_i64_get
global protea_mutex_i64_set
global protea_mutex_i64_free

protea_mutex_i64_new:
    ; RDI=initial value
    push rdi
    call protea_sync_page_new
    pop rdi
    test rax, rax
    js .mi64_new_fail
    mov dword [rax], 0
    mov qword [rax + 8], rdi
    ret
.mi64_new_fail:
    xor eax, eax
    ret

protea_mutex_i64_lock:
    ; delegate to raw mutex lock on same handle
    jmp protea_mutex_lock

protea_mutex_i64_try_lock:
    jmp protea_mutex_try_lock

protea_mutex_i64_unlock:
    jmp protea_mutex_unlock

protea_mutex_i64_get:
    test rdi, rdi
    jz .mi64_get_zero
    mov rax, qword [rdi + 8]
    ret
.mi64_get_zero:
    xor eax, eax
    ret

protea_mutex_i64_set:
    test rdi, rdi
    jz .mi64_set_done
    mov qword [rdi + 8], rsi
.mi64_set_done:
    ret

protea_mutex_i64_free:
    jmp protea_mutex_free

; Typed Arc holding an i64 value. Layout: [0] i64 refcount, [8] i64 value.
global protea_arc_i64_new
global protea_arc_i64_clone
global protea_arc_i64_drop
global protea_arc_i64_count
global protea_arc_i64_get
global protea_arc_i64_set

protea_arc_i64_new:
    ; RDI=value
    push rdi
    call protea_sync_page_new
    pop rdi
    test rax, rax
    js .ai64_new_fail
    mov qword [rax], 1
    mov qword [rax + 8], rdi
    ret
.ai64_new_fail:
    xor eax, eax
    ret

protea_arc_i64_clone:
    jmp protea_arc_clone

protea_arc_i64_drop:
    jmp protea_arc_drop

protea_arc_i64_count:
    jmp protea_arc_count

protea_arc_i64_get:
    test rdi, rdi
    jz .ai64_get_zero
    mov rax, qword [rdi + 8]
    ret
.ai64_get_zero:
    xor eax, eax
    ret

protea_arc_i64_set:
    test rdi, rdi
    jz .ai64_set_done
    mov qword [rdi + 8], rsi
.ai64_set_done:
    ret

; RwLock: multiple readers, exclusive writer. State: 0=free, >0=readers, -1=writer.
global protea_rwlock_new
global protea_rwlock_read_lock
global protea_rwlock_try_read_lock
global protea_rwlock_read_unlock
global protea_rwlock_write_lock
global protea_rwlock_try_write_lock
global protea_rwlock_write_unlock
global protea_rwlock_free

protea_rwlock_new:
    call protea_sync_page_new
    test rax, rax
    js .rw_new_fail
    ret
.rw_new_fail:
    xor eax, eax
    ret

protea_rwlock_read_lock:
    test rdi, rdi
    jz .rw_rl_done
.rw_rl_retry:
    mov eax, dword [rdi]
    cmp eax, 0
    jl .rw_rl_wait
    mov ecx, eax
    inc ecx
    lock cmpxchg dword [rdi], ecx
    jne .rw_rl_retry
    ret
.rw_rl_wait:
    ; [rdi + 4] counts parked threads so an unlock can skip the futex wake
    ; syscall when nobody is waiting. Register before re-reading the state: a
    ; writer that releases in between either clears the block before this read
    ; (so this thread does not park) or observes the registration and wakes.
    lock inc dword [rdi + 4]
    mov eax, dword [rdi]
    cmp eax, 0
    jge .rw_rl_unregister
    mov edx, eax
    mov esi, FUTEX_WAIT
    xor r10d, r10d
    xor r8d, r8d
    xor r9d, r9d
    mov eax, SYS_FUTEX
    syscall
.rw_rl_unregister:
    lock dec dword [rdi + 4]
    jmp .rw_rl_retry
.rw_rl_done:
    ret

protea_rwlock_try_read_lock:
    test rdi, rdi
    jz .rw_trl_fail
    mov eax, dword [rdi]
    cmp eax, 0
    jl .rw_trl_fail
    mov ecx, eax
    inc ecx
    lock cmpxchg dword [rdi], ecx
    jne .rw_trl_fail
    mov eax, 1
    ret
.rw_trl_fail:
    xor eax, eax
    ret

protea_rwlock_read_unlock:
    test rdi, rdi
    jz .rw_ru_done
    mov eax, -1
    lock xadd dword [rdi], eax
    cmp eax, 1
    jne .rw_ru_done
    cmp dword [rdi + 4], 0       ; only the last reader releases the writer
    je .rw_ru_done
    mov esi, FUTEX_WAKE
    mov edx, FUTEX_WAKE_ALL
    mov eax, SYS_FUTEX
    syscall
.rw_ru_done:
    ret

protea_rwlock_write_lock:
    test rdi, rdi
    jz .rw_wl_done
.rw_wl_retry:
    mov eax, dword [rdi]
    test eax, eax
    jnz .rw_wl_wait
    mov ecx, -1
    lock cmpxchg dword [rdi], ecx
    jne .rw_wl_retry
    ret
.rw_wl_wait:
    lock inc dword [rdi + 4]
    mov eax, dword [rdi]
    test eax, eax
    jz .rw_wl_unregister
    mov edx, eax
    mov esi, FUTEX_WAIT
    xor r10d, r10d
    xor r8d, r8d
    xor r9d, r9d
    mov eax, SYS_FUTEX
    syscall
.rw_wl_unregister:
    lock dec dword [rdi + 4]
    jmp .rw_wl_retry
.rw_wl_done:
    ret

protea_rwlock_try_write_lock:
    test rdi, rdi
    jz .rw_twl_fail
    xor eax, eax
    mov ecx, -1
    lock cmpxchg dword [rdi], ecx
    jne .rw_twl_fail
    mov eax, 1
    ret
.rw_twl_fail:
    xor eax, eax
    ret

protea_rwlock_write_unlock:
    test rdi, rdi
    jz .rw_wu_done
    xor eax, eax
    xchg dword [rdi], eax
    cmp dword [rdi + 4], 0
    je .rw_wu_done
    mov esi, FUTEX_WAKE
    mov edx, FUTEX_WAKE_ALL
    mov eax, SYS_FUTEX
    syscall
.rw_wu_done:
    ret

protea_rwlock_free:
    test rdi, rdi
    jz .rw_free_done
    call protea_sync_page_free
.rw_free_done:
    ret

; Barrier: releases all waiters once `count` threads have arrived.
global protea_barrier_new
global protea_barrier_wait
global protea_barrier_free

protea_barrier_new:
    ; RDI=count
    push rdi
    call protea_sync_page_new
    pop rdi
    test rax, rax
    js .bar_new_fail
    mov dword [rax], edi        ; total
    mov dword [rax + 4], 0      ; arrived
    mov dword [rax + 8], 0      ; generation
    ret
.bar_new_fail:
    xor eax, eax
    ret

protea_barrier_wait:
    ; RDI=barrier
    test rdi, rdi
    jz .bar_wait_null
    push r12
    push r13
    push r14
    mov r14, rdi               ; barrier pointer (callee-saved)
    mov r12d, dword [r14]       ; total
    mov r13d, dword [r14 + 8]  ; generation before increment
    ; atomic increment arrived
    mov eax, 1
    lock xadd dword [r14 + 4], eax
    inc eax
    cmp eax, r12d
    jne .bar_wait_spin
    ; last arrival: reset and bump generation, wake all
    mov dword [r14 + 4], 0
    lock inc dword [r14 + 8]
    mov esi, FUTEX_WAKE
    mov edx, FUTEX_WAKE_ALL
    lea rdi, [r14 + 8]
    mov eax, SYS_FUTEX
    syscall
    jmp .bar_wait_done
.bar_wait_spin:
.bar_wait_loop:
    mov eax, dword [r14 + 8]
    cmp eax, r13d
    jne .bar_wait_done
    mov edx, r13d
    mov esi, FUTEX_WAIT
    xor r10d, r10d
    xor r8d, r8d
    xor r9d, r9d
    lea rdi, [r14 + 8]
    mov eax, SYS_FUTEX
    syscall
    jmp .bar_wait_loop
.bar_wait_null:
    ret
.bar_wait_done:
    pop r14
    pop r13
    pop r12
    ret

protea_barrier_free:
    test rdi, rdi
    jz .bar_free_done
    call protea_sync_page_free
.bar_free_done:
    ret

; Once: run an init function at most once; blocks callers until done.
global protea_once_new
global protea_once_run
global protea_once_free

protea_once_new:
    call protea_sync_page_new
    test rax, rax
    js .once_new_fail
    mov dword [rax], 0
    ret
.once_new_fail:
    xor eax, eax
    ret

protea_once_run:
    ; RDI=once, RSI=init_fn (no args)
    test rdi, rdi
    jz .once_run_done
    push r14
    push r15
    mov r14, rdi               ; once
    mov r15, rsi               ; init_fn
.once_run_retry:
    mov eax, dword [r14]
    test eax, eax
    jnz .once_run_wait
    xor eax, eax
    mov ecx, 1
    lock cmpxchg dword [r14], ecx
    jne .once_run_retry
    ; runner: call init_fn
    call r15
    mov dword [r14], 2
    mov rdi, r14
    mov esi, FUTEX_WAKE
    mov edx, FUTEX_WAKE_ALL
    mov eax, SYS_FUTEX
    syscall
    jmp .once_run_done_pop
.once_run_wait:
    cmp eax, 2
    je .once_run_done_pop
    mov edx, eax
    mov rdi, r14
    mov esi, FUTEX_WAIT
    xor r10d, r10d
    xor r8d, r8d
    xor r9d, r9d
    mov eax, SYS_FUTEX
    syscall
    mov eax, dword [r14]
    jmp .once_run_wait
.once_run_done_pop:
    pop r15
    pop r14
.once_run_done:
    ret

global protea_once_done
protea_once_done:
    test rdi, rdi
    jz .once_done_null
    cmp dword [rdi], 2
    sete al
    movzx rax, al
    ret
.once_done_null:
    xor eax, eax
    ret

protea_once_free:
    test rdi, rdi
    jz .once_free_done
    call protea_sync_page_free
.once_free_done:
    ret

; Condition variable backed by a futex word (sequence counter).
global protea_cond_new
global protea_cond_wait
global protea_cond_signal
global protea_cond_broadcast
global protea_cond_free

protea_cond_new:
    call protea_sync_page_new
    test rax, rax
    js .cond_new_fail
    mov dword [rax], 0
    ret
.cond_new_fail:
    xor eax, eax
    ret

; RDI=cond, RSI=mutex. Caller holds mutex; returns with mutex held.
protea_cond_wait:
    test rdi, rdi
    jz .cond_wait_done
    test rsi, rsi
    jz .cond_wait_done
    push r12
    push r13
    mov r12, rdi              ; cond
    mov r13, rsi              ; mutex
    mov eax, dword [r12]       ; seq
    ; save expected on stack
    sub rsp, 8
    mov dword [rsp], eax
    ; unlock mutex
    mov rdi, r13
    call protea_mutex_unlock
    ; A hand-off signal usually lands within a few hundred nanoseconds (the
    ; signaller only has to take the mutex we just released), while parking and
    ; waking costs microseconds. Spin briefly on the sequence before paying for
    ; the kernel.
    mov ecx, 128
.cond_wait_spin:
    mov edx, dword [rsp]
    cmp edx, dword [r12]
    jne .cond_wait_relock
    pause
    dec ecx
    jnz .cond_wait_spin
    ; [cond + 4] counts parked waiters so a signal can skip the futex wake when
    ; none is registered. Register before re-reading the sequence: a signal that
    ; bumps it in between either becomes visible here (so this thread does not
    ; park) or observes the registration and wakes us.
    lock inc dword [r12 + 4]
    mov edx, dword [rsp]
    cmp edx, dword [r12]
    jne .cond_wait_woken
    mov rdi, r12
    mov esi, FUTEX_WAIT
    xor r10d, r10d
    xor r8d, r8d
    xor r9d, r9d
    mov eax, SYS_FUTEX
    syscall
.cond_wait_woken:
    lock dec dword [r12 + 4]
.cond_wait_relock:
    add rsp, 8
    ; relock mutex
    mov rdi, r13
    call protea_mutex_lock
    pop r13
    pop r12
.cond_wait_done:
    ret

protea_cond_signal:
    test rdi, rdi
    jz .cond_sig_done
    lock inc dword [rdi]
    cmp dword [rdi + 4], 0
    je .cond_sig_done
    mov esi, FUTEX_WAKE
    mov edx, 1
    mov eax, SYS_FUTEX
    syscall
.cond_sig_done:
    ret

protea_cond_broadcast:
    test rdi, rdi
    jz .cond_bc_done
    lock inc dword [rdi]
    cmp dword [rdi + 4], 0
    je .cond_bc_done
    mov esi, FUTEX_WAKE
    mov edx, FUTEX_WAKE_ALL
    mov eax, SYS_FUTEX
    syscall
.cond_bc_done:
    ret

protea_cond_free:
    test rdi, rdi
    jz .cond_free_done
    call protea_sync_page_free
.cond_free_done:
    ret

; Typed mutex protecting a *u8 value. Layout: [0] i32 state, [8] *u8 value.
global protea_mutex_ptr_new
global protea_mutex_ptr_lock
global protea_mutex_ptr_try_lock
global protea_mutex_ptr_unlock
global protea_mutex_ptr_get
global protea_mutex_ptr_set
global protea_mutex_ptr_free

protea_mutex_ptr_new:
    push rdi
    call protea_sync_page_new
    pop rdi
    test rax, rax
    js .mp_new_fail
    mov dword [rax], 0
    mov qword [rax + 8], rdi
    ret
.mp_new_fail:
    xor eax, eax
    ret

protea_mutex_ptr_lock:
    jmp protea_mutex_lock
protea_mutex_ptr_try_lock:
    jmp protea_mutex_try_lock
protea_mutex_ptr_unlock:
    jmp protea_mutex_unlock
protea_mutex_ptr_get:
    test rdi, rdi
    jz .mp_get_null
    mov rax, qword [rdi + 8]
    ret
.mp_get_null:
    xor eax, eax
    ret
protea_mutex_ptr_set:
    test rdi, rdi
    jz .mp_set_done
    mov qword [rdi + 8], rsi
.mp_set_done:
    ret
protea_mutex_ptr_free:
    jmp protea_mutex_free

; Typed Arc holding a *u8 value.
global protea_arc_ptr_new
global protea_arc_ptr_clone
global protea_arc_ptr_drop
global protea_arc_ptr_count
global protea_arc_ptr_get
global protea_arc_ptr_set

protea_arc_ptr_new:
    push rdi
    call protea_sync_page_new
    pop rdi
    test rax, rax
    js .ap_new_fail
    mov qword [rax], 1
    mov qword [rax + 8], rdi
    ret
.ap_new_fail:
    xor eax, eax
    ret

protea_arc_ptr_clone:
    jmp protea_arc_clone
protea_arc_ptr_drop:
    jmp protea_arc_drop
protea_arc_ptr_count:
    jmp protea_arc_count
protea_arc_ptr_get:
    test rdi, rdi
    jz .ap_get_null
    mov rax, qword [rdi + 8]
    ret
.ap_get_null:
    xor eax, eax
    ret
protea_arc_ptr_set:
    test rdi, rdi
    jz .ap_set_done
    mov qword [rdi + 8], rsi
.ap_set_done:
    ret

; OnceCell: [0] i64 state (0=uninit,1=init), [8] *u8 value.
global protea_oncecell_new
global protea_oncecell_get
global protea_oncecell_set
global protea_oncecell_free

protea_oncecell_new:
    call protea_sync_page_new
    test rax, rax
    js .oc_new_fail
    mov qword [rax], 0
    mov qword [rax + 8], 0
    ret
.oc_new_fail:
    xor eax, eax
    ret

protea_oncecell_get:
    test rdi, rdi
    jz .oc_get_null
    cmp qword [rdi], 1
    jne .oc_get_null
    mov rax, qword [rdi + 8]
    ret
.oc_get_null:
    xor eax, eax
    ret

protea_oncecell_set:
    test rdi, rdi
    jz .oc_set_fail
    mov rax, 0
    mov rdx, 1
    lock cmpxchg qword [rdi], rdx
    jnz .oc_set_fail
    mov qword [rdi + 8], rsi
    mov rax, 1
    ret
.oc_set_fail:
    mov rax, 0
    ret

protea_oncecell_free:
    test rdi, rdi
    jz .oc_free_done
    call protea_sync_page_free
.oc_free_done:
    ret
