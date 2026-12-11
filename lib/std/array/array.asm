; Protea typed dynamic arrays for Linux x86-64 (NASM syntax).
;
; Header (stable handle, 32 bytes):
;   +0 length, +8 capacity, +16 data pointer, +24 element size
; The data buffer uses the element's native storage width (1, 2, 4, or 8).
; All scalar values are transported through GPR bit patterns in Protea's ABI.
;
; Constructors are typed (array_new_i8, array_new_f64, ...). The rest of
; the runtime is width-generic. Signed get/pop/remove wrappers sign-extend.
;
; Public common functions:
;   array_len, array_capacity, array_push, array_set, array_insert,
;   array_clear, array_clone, array_free
; Typed result/compare wrappers:
;   array_get_<type>, array_pop_<type>, array_remove_<type>,
;   array_contains_<type>
;
; Errors are NUL-terminated static strings returned in RDX for two-result
; operations and in RAX for set.

bits 64
default rel

extern __protea_f16_to_f32

%define ARRAY_STATIC_HEAP_SIZE (256 * 1024 * 1024)
; Per-thread shards: the first ARRAY_THREAD_SHARDS static stack slots (1 MiB
; each, 32 slots in thread.asm) map to their own 16 MiB bump region, so a
; spawned thread allocates without touching the shared lock.
%define ARRAY_THREAD_SHARDS     16
%define ARRAY_THREAD_SHARD_SIZE (16 * 1024 * 1024)
%define ARRAY_THREAD_STACK_SPAN (32 * 1024 * 1024)

; Weak so array-only programs do not need the thread runtime. A zero address
; means no static thread stack can be identified and every allocation uses
; the shared pool.
extern protea_thread_stacks:weak
extern protea_thread_yield:weak
; Weak so normal programs never force the shared path. The pool benchmark sets
; it to 1 to measure the contended shared pool while keeping thread stacks.
extern protea_pool_force_shared:weak

section .bss
alignb 16
array_static_heap:   resb ARRAY_STATIC_HEAP_SIZE
array_static_used:   resq 1
alignb 16
array_thread_heap:   resb ARRAY_THREAD_SHARDS * ARRAY_THREAD_SHARD_SIZE
array_thread_used:   resq ARRAY_THREAD_SHARDS
alignb 16
; Dedicated shard for the main thread (and any caller whose stack is not one
; of the static thread stacks). It is touched by one thread only, so it needs
; no lock, which removes the spinlock from single-threaded programs.
array_main_heap:     resb ARRAY_THREAD_SHARD_SIZE
array_main_used:     resq 1
alignb 4
array_static_lock:   resd 1

section .bss
; Diagnostics counters. Keeping one global cache line would serialize every
; thread on the same atomic even when allocations never touch the shared pool,
; so sharded threads account into their own padded slot instead.
alignb 64
array_allocations: resq 1
array_grows: resq 1
alignb 64
array_main_allocations: resq 1
array_main_grows: resq 1
alignb 64
array_thread_allocations: resq ARRAY_THREAD_SHARDS * 8
array_thread_grows: resq ARRAY_THREAD_SHARDS * 8

section .rodata
array_null_error:   db "array: null handle", 0
array_bounds_error: db "array: index out of bounds", 0
array_empty_error:  db "array: pop from empty array", 0

section .text

global array_new_sized
global array_len
global array_capacity
global array_push
global array_append_bytes
global array_get
global array_set
global array_pop
global array_insert
global array_remove
global array_clear
global array_contains
global array_contains_f16
global array_clone
global array_free
global array_allocation_count
global array_growth_count

; RDI=byte count. Returns 16-byte-aligned storage from the static pool, or
; NULL when every region that serves the caller is exhausted. No mapping
; syscall is issued.
;
; A thread running on a static-pool stack derives its slot from RSP and takes
; the lock-free shard path when that slot owns a shard. The shard cursor is
; written only by the thread that currently owns the stack slot, so no lock is
; needed. The main thread (and any caller whose stack is not a static thread
; stack) takes a dedicated lock-free main shard; only threads on later slots or
; whose shard is exhausted fall back to the shared locked bump region.
global array_static_alloc
global array_static_realloc
array_static_alloc:
    xor r11d, r11d                  ; no block to extend
    jmp array_static_alloc_begin

; RDI=new bytes, RSI=block, RDX=bytes reserved for that block. Returns RSI
; unchanged when the block is still the newest reservation of its region, so a
; geometric growth step costs no copy and no second reservation; otherwise it
; behaves like array_static_alloc.
array_static_realloc:
    xor r11d, r11d
    test rsi, rsi
    jz array_static_alloc_begin
    test rdx, rdx
    js array_static_alloc_begin
    mov r10, rdx
    add r10, 15
    jc array_static_alloc_begin
    and r10, -16                    ; aligned size of the old reservation
    mov r11d, 1
array_static_alloc_begin:
    test rdi, rdi
    js .static_alloc_fail
    add rdi, 15
    jc .static_alloc_fail
    and rdi, -16

    mov rax, protea_pool_force_shared
    test rax, rax
    jnz .static_alloc_shared
    mov rax, protea_thread_stacks
    test rax, rax
    jz .static_alloc_main
    mov rcx, rsp
    sub rcx, rax
    cmp rcx, ARRAY_THREAD_STACK_SPAN
    jae .static_alloc_main
    shr rcx, 20                     ; 1 MiB stacks -> slot index
    cmp rcx, ARRAY_THREAD_SHARDS
    jae .static_alloc_main
    lea rdx, [rel array_thread_used]
    mov r8, [rdx + rcx*8]
    test r11d, r11d
    jz .static_alloc_shard_bump
    mov rax, rcx
    shl rax, 24                     ; shard * 16 MiB
    lea rdx, [rel array_thread_heap]
    add rax, rdx                    ; shard base
    cmp rsi, rax
    jb .static_alloc_shard_bump
    mov rdx, rsi
    add rdx, r10                    ; end of the old reservation
    add rax, r8                     ; shard cursor
    cmp rdx, rax
    jne .static_alloc_shard_bump
    cmp rdi, r10
    jb .static_alloc_shard_bump
    mov rdx, rdi
    sub rdx, r10                    ; extra bytes
    add rdx, r8                     ; extended cursor
    cmp rdx, ARRAY_THREAD_SHARD_SIZE
    ja .static_alloc_shard_bump
    lea rax, [rel array_thread_used]
    mov [rax + rcx*8], rdx
    mov rax, rsi
    ret
.static_alloc_shard_bump:
    lea rdx, [rel array_thread_used]
    mov r9, r8
    add r9, rdi
    jc .static_alloc_shared
    cmp r9, ARRAY_THREAD_SHARD_SIZE
    ja .static_alloc_shared
    mov [rdx + rcx*8], r9
    mov rax, rcx
    shl rax, 24                     ; shard * 16 MiB
    lea rdx, [rel array_thread_heap]
    add rax, r8
    add rax, rdx
    ret

.static_alloc_main:
    mov r8, [rel array_main_used]
    test r11d, r11d
    jz .static_alloc_main_bump
    lea rax, [rel array_main_heap]
    cmp rsi, rax
    jb .static_alloc_main_bump
    mov rdx, rsi
    add rdx, r10                    ; end of the old reservation
    add rax, r8                     ; main cursor
    cmp rdx, rax
    jne .static_alloc_main_bump
    cmp rdi, r10
    jb .static_alloc_main_bump
    mov rax, rdi
    sub rax, r10                    ; extra bytes
    add rax, r8                     ; extended cursor
    jc .static_alloc_shared
    cmp rax, ARRAY_THREAD_SHARD_SIZE
    ja .static_alloc_shared
    mov [rel array_main_used], rax
    mov rax, rsi
    ret
.static_alloc_main_bump:
    mov r9, r8
    add r9, rdi
    jc .static_alloc_shared
    cmp r9, ARRAY_THREAD_SHARD_SIZE
    ja .static_alloc_shared
    mov [rel array_main_used], r9
    lea rax, [rel array_main_heap]
    add rax, r8
    ret

.static_alloc_shared:
    xor r8d, r8d
.static_alloc_spin:
    mov eax, 1
    xchg eax, [rel array_static_lock]
    test eax, eax
    jz .static_alloc_locked
    pause
    inc r8d
    cmp r8d, 64
    jb .static_alloc_spin
    mov rax, protea_thread_yield
    test rax, rax
    jz .static_alloc_shared
    call rax
    jmp .static_alloc_shared
.static_alloc_locked:
    mov rdx, [rel array_static_used]
    test r11d, r11d
    jz .static_alloc_bump
    lea rax, [rel array_static_heap]
    cmp rsi, rax
    jb .static_alloc_bump
    mov rcx, rsi
    add rcx, r10                    ; end of the old reservation
    add rax, rdx                    ; shared cursor
    cmp rcx, rax
    jne .static_alloc_bump
    cmp rdi, r10
    jb .static_alloc_bump
    mov rax, rdi
    sub rax, r10                    ; extra bytes
    add rax, rdx                    ; extended cursor
    jc .static_alloc_full
    cmp rax, ARRAY_STATIC_HEAP_SIZE
    ja .static_alloc_full
    mov [rel array_static_used], rax
    mov dword [rel array_static_lock], 0
    mov rax, rsi
    ret
.static_alloc_bump:
    mov rcx, rdx
    add rcx, rdi
    jc .static_alloc_full
    cmp rcx, ARRAY_STATIC_HEAP_SIZE
    ja .static_alloc_full
    mov [rel array_static_used], rcx
    mov dword [rel array_static_lock], 0
    lea rax, [rel array_static_heap]
    add rax, rdx
    ret
.static_alloc_full:
    mov dword [rel array_static_lock], 0
.static_alloc_fail:
    xor eax, eax
    ret

; RDI=capacity, RSI=element_size. Return stable header or null.
array_new_sized:
    test rdi, rdi
    js .new_fail_fast
    cmp rsi, 1
    je .new_size_ok
    cmp rsi, 2
    je .new_size_ok
    cmp rsi, 4
    je .new_size_ok
    cmp rsi, 8
    jne .new_fail_fast
.new_size_ok:
    ; Typed constructors jump here with an already validated 1/2/4/8 width.
    mov rax, rdi
    mul rsi
    test rdx, rdx
    jnz .new_fail_fast
    test rax, rax
    js .new_fail_fast

    ; Common case: reserve the header and data together from the caller's
    ; lock-free shard (or the main thread's shard). This is a leaf with no
    ; prologue, one stack-slot lookup, and one counter update. Layout is the
    ; same as two consecutive array_static_alloc calls: header, then data at
    ; header+32, with the cursor after the aligned data block.
    mov r8, rax
    add r8, 15
    jc .new_slow
    and r8, -16                     ; aligned data bytes
    mov rax, protea_pool_force_shared
    test rax, rax
    jnz .new_slow
    mov rax, protea_thread_stacks
    test rax, rax
    jz .new_fast_main
    mov rcx, rsp
    sub rcx, rax
    cmp rcx, ARRAY_THREAD_STACK_SPAN
    jae .new_fast_main
    shr rcx, 20                     ; 1 MiB stacks -> slot index
    cmp rcx, ARRAY_THREAD_SHARDS
    jae .new_slow

    lea rdx, [rel array_thread_used]
    mov r10, qword [rdx + rcx*8]
    lea r9, [r10 + 32]
    add r9, r8
    jc .new_slow
    cmp r9, ARRAY_THREAD_SHARD_SIZE
    ja .new_slow
    mov qword [rdx + rcx*8], r9

    mov r9d, 1
    test r8, r8
    jz .new_fast_shard_count
    inc r9d                         ; header + data were both reserved
.new_fast_shard_count:
    mov r11, rcx
    shl r11, 6                      ; one cache line per counter
    lea rdx, [rel array_thread_allocations]
    add qword [rdx + r11], r9
    shl rcx, 24                     ; shard * 16 MiB
    lea rdx, [rel array_thread_heap]
    add rcx, rdx
    add rcx, r10
    jmp .new_fast_header

.new_fast_main:
    mov r10, qword [rel array_main_used]
    lea r9, [r10 + 32]
    add r9, r8
    jc .new_slow
    cmp r9, ARRAY_THREAD_SHARD_SIZE
    ja .new_slow
    mov qword [rel array_main_used], r9
    mov r9d, 1
    test r8, r8
    jz .new_fast_main_count
    inc r9d
.new_fast_main_count:
    add qword [rel array_main_allocations], r9
    lea rcx, [rel array_main_heap]
    add rcx, r10

.new_fast_header:
    mov qword [rcx], 0
    mov qword [rcx + 8], rdi
    mov qword [rcx + 24], rsi
    test r8, r8
    jz .new_fast_no_data
    lea rax, [rcx + 32]
    mov qword [rcx + 16], rax
    mov rax, rcx
    ret
.new_fast_no_data:
    mov qword [rcx + 16], 0
    mov rax, rcx
    ret
.new_fail_fast:
    xor eax, eax
    ret

.new_slow:
    push rbx
    push r12
    push r13
    push r14
    push r15
    mov r12, rdi
    mov r13, rsi
    mov rax, r12
    mul r13
    test rdx, rdx
    jnz .new_fail
    test rax, rax
    js .new_fail
    mov r15, rax                    ; allocation bytes

    mov rdi, 32
    call array_static_alloc
    test rax, rax
    jz .new_fail
    call array_account_allocation
    mov r14, rax                    ; header
    mov qword [r14], 0
    mov qword [r14 + 8], r12
    mov qword [r14 + 16], 0
    mov qword [r14 + 24], r13

    test r15, r15
    jz .new_ok
    mov rdi, r15
    call array_static_alloc
    test rax, rax
    jz .new_fail
    call array_account_allocation
    mov qword [r14 + 16], rax
.new_ok:
    mov rax, r14
    jmp .new_done
.new_fail:
    xor eax, eax
.new_done:
    pop r15
    pop r14
    pop r13
    pop r12
    pop rbx
    ret

; RDI=element size. Returns a pool header whose data stack is reserved up
; front and never moved, so element addresses stay stable for the life of
; the pool. Grow-only pools free by restoring the length to zero.
;
; Pool storage comes from the static regions, so a pool is limited to its own
; shard/static region.
global array_new_pool
array_new_pool:
    push rbx
    push r12
    push r13
    push r14
    push r15
    test rdi, rdi
    jle .pool_new_fail
    cmp rdi, 0x10000
    ja .pool_new_fail
    mov r12, rdi                    ; element size
    mov rdi, 64
    call array_static_alloc
    test rax, rax
    jz .pool_new_fail
    mov r14, rax                    ; header
    mov rdi, 0x800000               ; 8 MiB static data stack
    call array_static_alloc
    test rax, rax
    jz .pool_new_fail
    mov r15, rax                    ; data
    mov rax, 0x800000
    xor edx, edx
    div r12                         ; capacity in elements
    mov qword [r14], 0
    mov qword [r14 + 8], rax
    mov qword [r14 + 16], r15
    mov qword [r14 + 24], r12
    mov qword [r14 + 32], r15       ; bump cursor: next free byte
    call array_account_allocation
    mov rax, r14
    jmp .pool_new_done
.pool_new_fail:
    xor eax, eax
.pool_new_done:
    pop r15
    pop r14
    pop r13
    pop r12
    pop rbx
    ret

; Account one constructor allocation. RDI/RSI/RDX hold the shard, main, and
; global counter addresses for the event being counted. A thread running on a
; static stack increments its own padded slot; the main thread uses its own
; counter; only threads without a shard fall back to the shared atomic.
array_account_allocation:
    lea rdi, [rel array_thread_allocations]
    lea rsi, [rel array_main_allocations]
    lea rdx, [rel array_allocations]
    jmp array_account
array_account_growth:
    lea rdi, [rel array_thread_grows]
    lea rsi, [rel array_main_grows]
    lea rdx, [rel array_grows]
array_account:
    push rax                        ; callers keep the allocated pointer
    mov rax, protea_thread_stacks
    test rax, rax
    jz .account_main
    mov rcx, rsp
    sub rcx, rax
    cmp rcx, ARRAY_THREAD_STACK_SPAN
    jae .account_main
    shr rcx, 20                     ; 1 MiB stacks -> slot index
    cmp rcx, ARRAY_THREAD_SHARDS
    jae .account_global
    shl rcx, 6                      ; one cache line per counter
    inc qword [rdi + rcx]
    pop rax
    ret
.account_main:
    inc qword [rsi]
    pop rax
    ret
.account_global:
    lock inc qword [rdx]
    pop rax
    ret

; Storage blocks reserved so far: array headers, data buffers, and growth
; blocks that could not be extended in place.
array_allocation_count:
    mov rax, qword [rel array_allocations]
    add rax, qword [rel array_main_allocations]
    lea rdx, [rel array_thread_allocations]
    mov ecx, ARRAY_THREAD_SHARDS
.account_allocs_loop:
    add rax, qword [rdx]
    add rdx, 64
    dec ecx
    jnz .account_allocs_loop
    ret

; Growth operations so far, whether in place or allocate-and-copy.
array_growth_count:
    mov rax, qword [rel array_grows]
    add rax, qword [rel array_main_grows]
    lea rdx, [rel array_thread_grows]
    mov ecx, ARRAY_THREAD_SHARDS
.account_grows_loop:
    add rax, qword [rdx]
    add rdx, 64
    dec ecx
    jnz .account_grows_loop
    ret

array_len:
    test rdi, rdi
    jz .len_null
    mov rax, qword [rdi]
    ret
.len_null:
    xor eax, eax
    ret

array_capacity:
    test rdi, rdi
    jz .capacity_null
    mov rax, qword [rdi + 8]
    ret
.capacity_null:
    xor eax, eax
    ret

; RDI=handle, RSI=value. EAX=bool.
array_push:
    ; Leaf fast path: a push into reserved capacity needs no callee-saved
    ; registers, so it avoids ten stack traffic instructions per call. The
    ; growth path below still spills because it calls the allocator.
    test rdi, rdi
    jz .push_fast_fail
    mov rax, qword [rdi]
    cmp rax, qword [rdi + 8]
    jae .push_slow_entry
    mov rdx, qword [rdi + 16]
    mov rcx, qword [rdi + 24]
    cmp rcx, 1
    je .push_fast_byte
    cmp rcx, 2
    je .push_fast_word
    cmp rcx, 4
    je .push_fast_dword
    mov qword [rdx + rax * 8], rsi
    jmp .push_fast_commit
.push_fast_byte:
    mov byte [rdx + rax], sil
    jmp .push_fast_commit
.push_fast_word:
    mov word [rdx + rax * 2], si
    jmp .push_fast_commit
.push_fast_dword:
    mov dword [rdx + rax * 4], esi
.push_fast_commit:
    inc rax
    mov qword [rdi], rax
    mov eax, 1
    ret
.push_fast_fail:
    xor eax, eax
    ret

.push_slow_entry:
    push rbx
    push r12
    push r13
    push r14
    push r15
    test rdi, rdi
    jz .push_fail
    mov r12, rdi                    ; handle
    mov r13, rsi                    ; value bits
    mov r14, qword [r12]            ; old length
    mov r15, qword [r12 + 8]        ; old capacity
    cmp r14, r15
    jb .push_store

    ; Grow geometrically, checking both element and byte-count overflow.
    test r15, r15
    jnz .push_double
    mov r15, 4
    jmp .push_allocate
.push_double:
    mov rax, 0x7fffffffffffffff
    cmp r15, rax
    ja .push_fail
    shl r15, 1
.push_allocate:
    mov rax, r15
    mul qword [r12 + 24]
    test rdx, rdx
    jnz .push_fail
    test rax, rax
    js .push_fail
    mov rbx, rax                    ; new allocation bytes

    ; Extend the current buffer when it is still the newest reservation;
    ; otherwise reserve a new block, copy, and leave the old one reserved.
    ; Exhaustion makes push fail instead of touching any other storage.
    mov rdi, rbx
    mov rsi, qword [r12 + 16]
    mov rdx, qword [r12 + 8]
    imul rdx, qword [r12 + 24]
    call array_static_realloc
    test rax, rax
    jz .push_fail
    call array_account_growth
    mov rbx, rax
    cmp rax, qword [r12 + 16]
    je .push_install
    mov rdi, rbx
    mov rsi, qword [r12 + 16]
    mov rcx, r14
    imul rcx, qword [r12 + 24]
    cld
    rep movsb
.push_install:
    mov qword [r12 + 16], rbx
    mov qword [r12 + 8], r15

.push_store:
    mov rdx, qword [r12 + 16]
    mov rax, r14
    imul rax, qword [r12 + 24]
    add rdx, rax
    mov rcx, qword [r12 + 24]
    cmp rcx, 1
    je .push_byte
    cmp rcx, 2
    je .push_word
    cmp rcx, 4
    je .push_dword
    mov qword [rdx], r13
    jmp .push_commit
.push_byte:
    mov byte [rdx], r13b
    jmp .push_commit
.push_word:
    mov word [rdx], r13w
    jmp .push_commit
.push_dword:
    mov dword [rdx], r13d
.push_commit:
    inc r14
    mov qword [r12], r14
    mov eax, 1
    jmp .push_done
.push_fail:
    xor eax, eax
.push_done:
    pop r15
    pop r14
    pop r13
    pop r12
    pop rbx
    ret

; RDI=byte-array handle, RSI=source, RDX=byte count. Appends in one copy.
; The byte-array capacity grows geometrically, so repeated string appends have
; amortized linear copying rather than reallocating/copying on every fragment.
; EAX=bool. Source bytes must not alias the destination allocation.
array_append_bytes:
    test rdi, rdi
    jz .append_bytes_fast_fail
    test rdx, rdx
    js .append_bytes_fast_fail
    test rdx, rdx
    jz .append_bytes_fast_ok
    cmp qword [rdi + 24], 1
    jne .append_bytes_fast_fail
    mov r8, qword [rdi]
    mov r9, r8
    add r9, rdx
    jc .append_bytes_fast_fail
    test r9, r9
    js .append_bytes_fast_fail
    cmp r9, qword [rdi + 8]
    ja .append_bytes_slow
    mov r10, rdi
    mov rdi, qword [r10 + 16]
    add rdi, r8
    ; `rep movsb` pays a fixed setup of tens of cycles, which dominates the
    ; one-to-four byte appends of key formatting and number printing. Below a
    ; cache line, a byte loop is several times faster.
    cmp rdx, 16
    jb .append_bytes_small
    mov rcx, rdx
    cld
    rep movsb
    mov qword [r10], r9
    jmp .append_bytes_fast_ok
.append_bytes_small:
    xor ecx, ecx
.append_bytes_small_loop:
    mov al, byte [rsi + rcx]
    mov byte [rdi + rcx], al
    inc rcx
    cmp rcx, rdx
    jb .append_bytes_small_loop
    mov qword [r10], r9
.append_bytes_fast_ok:
    mov eax, 1
    ret
.append_bytes_fast_fail:
    xor eax, eax
    ret
.append_bytes_slow:
    push rbx
    push r12
    push r13
    push r14
    push r15
    test rdi, rdi
    jz .append_bytes_fail
    test rdx, rdx
    js .append_bytes_fail
    test rdx, rdx
    jz .append_bytes_ok
    mov r12, rdi
    mov r13, rsi
    mov r14, rdx
    cmp qword [r12 + 24], 1
    jne .append_bytes_fail
    mov r15, qword [r12]
    mov rax, r15
    add rax, r14
    jc .append_bytes_fail
    test rax, rax
    js .append_bytes_fail
    mov rbx, rax                    ; required length
    cmp rbx, qword [r12 + 8]
    jbe .append_bytes_copy

    mov r15, qword [r12 + 8]
    test r15, r15
    jnz .append_bytes_grow
    mov r15, 4
.append_bytes_grow:
    cmp r15, rbx
    jae .append_bytes_allocate
    mov rax, 0x3fffffffffffffff
    cmp r15, rax
    ja .append_bytes_use_required
    shl r15, 1
    jmp .append_bytes_grow
.append_bytes_use_required:
    mov r15, rbx
.append_bytes_allocate:
    mov rdi, r15
    mov rsi, qword [r12 + 16]
    mov rdx, qword [r12 + 8]
    call array_static_realloc
    test rax, rax
    jz .append_bytes_fail
    call array_account_growth
    mov rbx, rax
    cmp rax, qword [r12 + 16]
    je .append_bytes_install
    mov rdi, rbx
    mov rsi, qword [r12 + 16]
    mov rcx, qword [r12]
    cld
    rep movsb
.append_bytes_install:
    mov qword [r12 + 16], rbx
    mov qword [r12 + 8], r15
.append_bytes_copy:
    mov rdi, qword [r12 + 16]
    add rdi, qword [r12]
    mov rsi, r13
    mov rcx, r14
    cld
    rep movsb
    ; Commit only after the entire byte span is copied.
    mov rax, qword [r12]
    add rax, r14
    mov qword [r12], rax
.append_bytes_ok:
    mov eax, 1
    jmp .append_bytes_done
.append_bytes_fail:
    xor eax, eax
.append_bytes_done:
    pop r15
    pop r14
    pop r13
    pop r12
    pop rbx
    ret

; RDI=handle, RSI=index. RAX=value (zero extended), RDX=error.
array_get:
    test rdi, rdi
    jz .get_null
    test rsi, rsi
    js .get_bounds
    cmp rsi, qword [rdi]
    jae .get_bounds
    mov r8, qword [rdi + 24]
    imul rsi, r8
    mov r9, qword [rdi + 16]
    add r9, rsi
    cmp r8, 1
    je .get_byte
    cmp r8, 2
    je .get_word
    cmp r8, 4
    je .get_dword
    mov rax, qword [r9]
    xor edx, edx
    ret
.get_byte:
    movzx eax, byte [r9]
    xor edx, edx
    ret
.get_word:
    movzx eax, word [r9]
    xor edx, edx
    ret
.get_dword:
    mov eax, dword [r9]
    xor edx, edx
    ret
.get_null:
    xor eax, eax
    lea rdx, [rel array_null_error]
    ret
.get_bounds:
    xor eax, eax
    lea rdx, [rel array_bounds_error]
    ret

; RDI=handle, RSI=index, RDX=value bits. RAX=error (null on success).
array_set:
    test rdi, rdi
    jz .set_null
    test rsi, rsi
    js .set_bounds
    cmp rsi, qword [rdi]
    jae .set_bounds
    mov r8, qword [rdi + 24]
    imul rsi, r8
    mov r9, qword [rdi + 16]
    add r9, rsi
    cmp r8, 1
    je .set_byte
    cmp r8, 2
    je .set_word
    cmp r8, 4
    je .set_dword
    mov qword [r9], rdx
    xor eax, eax
    ret
.set_byte:
    mov byte [r9], dl
    xor eax, eax
    ret
.set_word:
    mov word [r9], dx
    xor eax, eax
    ret
.set_dword:
    mov dword [r9], edx
    xor eax, eax
    ret
.set_null:
    lea rax, [rel array_null_error]
    ret
.set_bounds:
    lea rax, [rel array_bounds_error]
    ret

; RDI=handle. RAX=value (zero extended), RDX=error.
array_pop:
    test rdi, rdi
    jz .pop_null
    mov rcx, qword [rdi]
    test rcx, rcx
    jz .pop_empty
    dec rcx
    mov qword [rdi], rcx
    mov r8, qword [rdi + 24]
    imul rcx, r8
    mov r9, qword [rdi + 16]
    add r9, rcx
    cmp r8, 1
    je .pop_byte
    cmp r8, 2
    je .pop_word
    cmp r8, 4
    je .pop_dword
    mov rax, qword [r9]
    xor edx, edx
    ret
.pop_byte:
    movzx eax, byte [r9]
    xor edx, edx
    ret
.pop_word:
    movzx eax, word [r9]
    xor edx, edx
    ret
.pop_dword:
    mov eax, dword [r9]
    xor edx, edx
    ret
.pop_null:
    xor eax, eax
    lea rdx, [rel array_null_error]
    ret
.pop_empty:
    xor eax, eax
    lea rdx, [rel array_empty_error]
    ret

; RDI=handle, RSI=index, RDX=value. EAX=bool.
array_insert:
    push rbx
    push r12
    push r13
    push r14
    push r15
    test rdi, rdi
    jz .insert_fail
    mov r12, rdi
    mov r13, rsi
    mov r14, rdx
    mov r15, qword [r12]
    test r13, r13
    js .insert_fail
    cmp r13, r15
    ja .insert_fail
    mov rdi, r12
    mov rsi, r14
    call array_push
    test eax, eax
    jz .insert_fail

    mov r8, qword [r12 + 24]
    mov rax, r15
    sub rax, r13
    imul rax, r8
    test rax, rax
    jz .insert_store
    mov r9, qword [r12 + 16]
    mov r10, r13
    imul r10, r8
    lea rsi, [r9 + r10]            ; source first byte
    lea rdi, [rsi + r8]            ; destination first byte
    lea rsi, [rsi + rax - 1]       ; source last byte
    lea rdi, [rdi + rax - 1]       ; destination last byte
    mov rcx, rax
    std
    rep movsb
    cld

.insert_store:
    mov rdx, qword [r12 + 16]
    mov rax, r13
    imul rax, qword [r12 + 24]
    add rdx, rax
    mov rcx, qword [r12 + 24]
    cmp rcx, 1
    je .insert_byte
    cmp rcx, 2
    je .insert_word
    cmp rcx, 4
    je .insert_dword
    mov qword [rdx], r14
    mov eax, 1
    jmp .insert_done
.insert_byte:
    mov byte [rdx], r14b
    mov eax, 1
    jmp .insert_done
.insert_word:
    mov word [rdx], r14w
    mov eax, 1
    jmp .insert_done
.insert_dword:
    mov dword [rdx], r14d
    mov eax, 1
    jmp .insert_done
.insert_fail:
    xor eax, eax
.insert_done:
    pop r15
    pop r14
    pop r13
    pop r12
    pop rbx
    ret

; RDI=handle RSI=index. RAX=value (zero extended), RDX=error.
array_remove:
    push rbx
    push r12
    push r13
    push r14
    push r15
    test rdi, rdi
    jz .remove_null
    mov r12, rdi
    mov r13, rsi
    test r13, r13
    js .remove_bounds
    mov r14, qword [r12]
    cmp r13, r14
    jae .remove_bounds
    mov r15, qword [r12 + 24]
    mov r8, r13
    imul r8, r15
    mov r9, qword [r12 + 16]
    add r9, r8
    cmp r15, 1
    je .remove_byte
    cmp r15, 2
    je .remove_word
    cmp r15, 4
    je .remove_dword
    mov rbx, qword [r9]
    jmp .remove_shift
.remove_byte:
    movzx ebx, byte [r9]
    jmp .remove_shift
.remove_word:
    movzx ebx, word [r9]
    jmp .remove_shift
.remove_dword:
    mov ebx, dword [r9]
.remove_shift:
    lea r10, [r13 + 1]
    cmp r10, r14
    jae .remove_commit
    mov rax, r14
    sub rax, r10
    imul rax, r15
    lea rsi, [r9 + r15]            ; source
    mov rdi, r9                    ; destination
    mov rcx, rax
    cld
    rep movsb
.remove_commit:
    dec r14
    mov qword [r12], r14
    mov rax, rbx
    xor edx, edx
    jmp .remove_done
.remove_null:
    xor eax, eax
    lea rdx, [rel array_null_error]
    jmp .remove_done
.remove_bounds:
    xor eax, eax
    lea rdx, [rel array_bounds_error]
.remove_done:
    pop r15
    pop r14
    pop r13
    pop r12
    pop rbx
    ret

array_clear:
    test rdi, rdi
    jz .clear_done
    mov qword [rdi], 0
.clear_done:
    ret

; RDI=handle, RSI=needle bits, RDX=mode:
;   0 unsigned/bitwise, 1 signed integer, 2 f32 numeric, 3 f64 numeric.
;   EAX=bool.
array_contains:
    push r12
    push r13
    push r14
    test rdi, rdi
    jz .contains_no
    mov r8, qword [rdi]
    mov r9, qword [rdi + 24]
    mov r10, qword [rdi + 16]
    mov r13, rsi
    mov r14, rdx
    xor r12d, r12d
.contains_loop:
    cmp r12, r8
    jae .contains_no
    mov r11, r12
    imul r11, r9
    add r11, r10
    cmp r9, 1
    je .contains_byte
    cmp r9, 2
    je .contains_word
    cmp r9, 4
    je .contains_dword
    mov rax, qword [r11]
    jmp .contains_compare
.contains_byte:
    movzx eax, byte [r11]
    jmp .contains_compare
.contains_word:
    movzx eax, word [r11]
    jmp .contains_compare
.contains_dword:
    mov eax, dword [r11]
.contains_compare:
    cmp r14, 1
    jne .contains_float_check
    cmp r9, 1
    jne .contains_sign_word
    movsx rax, al
    jmp .contains_integer
.contains_sign_word:
    cmp r9, 2
    jne .contains_sign_dword
    movsx rax, ax
    jmp .contains_integer
.contains_sign_dword:
    cmp r9, 4
    jne .contains_integer
    movsxd rax, eax
.contains_integer:
    cmp rax, r13
    je .contains_yes
    jmp .contains_next
.contains_float_check:
    cmp r14, 2
    je .contains_f32
    cmp r14, 3
    je .contains_f64
    cmp rax, r13
    je .contains_yes
    jmp .contains_next
.contains_f32:
    movd xmm0, eax
    movd xmm1, r13d
    ucomiss xmm0, xmm1
    jp .contains_next
    je .contains_yes
    jmp .contains_next
.contains_f64:
    movq xmm0, rax
    movq xmm1, r13
    ucomisd xmm0, xmm1
    jp .contains_next
    je .contains_yes
.contains_next:
    inc r12
    jmp .contains_loop
.contains_yes:
    mov eax, 1
    pop r14
    pop r13
    pop r12
    ret
.contains_no:
    xor eax, eax
    pop r14
    pop r13
    pop r12
    ret

; RDI=handle, RSI=f16 needle bits. EAX=bool.
; Kept separate from array_contains so non-f16 arrays do not pull in the
; binary16 conversion helper through the generic comparison loop.
array_contains_f16:
    push r12
    push r13
    push r14
    test rdi, rdi
    jz .contains_f16_no
    mov r8, qword [rdi]
    mov r14, qword [rdi + 16]
    mov r13, rsi
    xor r12d, r12d
.contains_f16_loop:
    cmp r12, r8
    jae .contains_f16_no
    mov r11, r12
    shl r11, 1
    add r11, r14
    movzx eax, word [r11]
    call __protea_f16_to_f32
    movd xmm0, eax
    mov eax, r13d
    call __protea_f16_to_f32
    movd xmm1, eax
    ucomiss xmm0, xmm1
    jp .contains_f16_next
    je .contains_f16_yes
.contains_f16_next:
    inc r12
    jmp .contains_f16_loop
.contains_f16_yes:
    mov eax, 1
    jmp .contains_f16_done
.contains_f16_no:
    xor eax, eax
.contains_f16_done:
    pop r14
    pop r13
    pop r12
    ret

; RDI=source handle. Return an independent copy with capacity==length.
array_clone:
    push rbx
    push r12
    push r13
    push r14
    sub rsp, 8
    test rdi, rdi
    jz .clone_fail
    mov r12, rdi
    mov rdi, qword [r12]
    mov rsi, qword [r12 + 24]
    call array_new_sized
    add rsp, 8
    test rax, rax
    jz .clone_fail_after_call
    mov r13, rax
    mov r14, qword [r12]
    mov qword [r13], r14
    test r14, r14
    jz .clone_ok
    mov rcx, r14
    imul rcx, qword [r12 + 24]
    mov rsi, qword [r12 + 16]
    mov rdi, qword [r13 + 16]
    cld
    rep movsb
.clone_ok:
    mov rax, r13
    jmp .clone_done
.clone_fail_after_call:
    xor eax, eax
    jmp .clone_done
.clone_fail:
    xor eax, eax
    add rsp, 8
.clone_done:
    pop r14
    pop r13
    pop r12
    pop rbx
    ret

; RDI=handle. Releases data + header; null is harmless.
array_free:
    ; Static storage is reclaimed only when the process exits.
    ret

; Constructors: capacity in RDI, return a typed handle.
%macro ARRAY_NEW 2
global array_new_%1
array_new_%1:
    mov esi, %2
    jmp array_new_sized.new_size_ok
%endmacro

ARRAY_NEW i8, 1
ARRAY_NEW u8, 1
ARRAY_NEW bool, 1
ARRAY_NEW i16, 2
ARRAY_NEW u16, 2
ARRAY_NEW i32, 4
ARRAY_NEW u32, 4
ARRAY_NEW f16, 2
ARRAY_NEW f32, 4
ARRAY_NEW char, 4
ARRAY_NEW i64, 8
ARRAY_NEW u64, 8
ARRAY_NEW f64, 8
ARRAY_NEW error, 8

; Typed get/pop/remove wrappers normalize signed narrow integer values.
%macro ARRAY_SIGNED_RESULT 3
global array_get_%1
global array_pop_%1
global array_remove_%1
array_get_%1:
    sub rsp, 8
    call array_get
    add rsp, 8
    %2 rax, %3
    ret
array_pop_%1:
    sub rsp, 8
    call array_pop
    add rsp, 8
    %2 rax, %3
    ret
array_remove_%1:
    sub rsp, 8
    call array_remove
    add rsp, 8
    %2 rax, %3
    ret
%endmacro

%macro ARRAY_UNSIGNED_RESULT 1
global array_get_%1
global array_pop_%1
global array_remove_%1
array_get_%1:
    sub rsp, 8
    call array_get
    add rsp, 8
    ret
array_pop_%1:
    sub rsp, 8
    call array_pop
    add rsp, 8
    ret
array_remove_%1:
    sub rsp, 8
    call array_remove
    add rsp, 8
    ret
%endmacro

ARRAY_SIGNED_RESULT i8, movsx, al
ARRAY_SIGNED_RESULT i16, movsx, ax
ARRAY_SIGNED_RESULT i32, movsxd, eax
ARRAY_UNSIGNED_RESULT u8
ARRAY_UNSIGNED_RESULT bool
ARRAY_UNSIGNED_RESULT u16
ARRAY_UNSIGNED_RESULT u32
ARRAY_UNSIGNED_RESULT f16
ARRAY_UNSIGNED_RESULT f32
ARRAY_UNSIGNED_RESULT char
ARRAY_UNSIGNED_RESULT i64
ARRAY_UNSIGNED_RESULT u64
ARRAY_UNSIGNED_RESULT f64
ARRAY_UNSIGNED_RESULT error

; Contains wrappers choose correct signedness/floating equality.
%macro ARRAY_CONTAINS 2
global array_contains_%1
array_contains_%1:
    mov edx, %2
    jmp array_contains
%endmacro
ARRAY_CONTAINS i8, 1
ARRAY_CONTAINS i16, 1
ARRAY_CONTAINS i32, 1
ARRAY_CONTAINS i64, 1
ARRAY_CONTAINS u8, 0
ARRAY_CONTAINS u16, 0
ARRAY_CONTAINS u32, 0
ARRAY_CONTAINS u64, 0
ARRAY_CONTAINS bool, 0
ARRAY_CONTAINS char, 0
ARRAY_CONTAINS f32, 2
ARRAY_CONTAINS f64, 3
ARRAY_CONTAINS error, 0

; --------------------------------------------------------------------------
; Array sorting
;
; RDI = handle, ESI = comparison mode:
;   0 unsigned/bitwise, 1 signed integer, 2 f32, 3 f64, 4 f16, 5 bool
; The generic entry point chooses by element count and type:
;   - insertion sort for small arrays (n <= 24)
;   - counting sort for bool elements
;   - LSD radix sort for integer elements with n >= 64
;   - in-place heapsort for the remaining large arrays
; Sorting is not promised to be stable.
; --------------------------------------------------------------------------
global array_sort

array_sort:
    test rdi, rdi
    jz .sort_null
    push rbx
    push r12
    push r13
    push r14
    push r15
    sub rsp, 2080
    mov r12, rdi                    ; array handle
    mov r13, qword [r12]            ; length
    cmp r13, 1
    jbe .sort_done
    mov r14, qword [r12 + 16]       ; data pointer
    mov r15, qword [r12 + 24]       ; element size
    mov ebx, esi                    ; comparison mode

    cmp ebx, 5
    je .sort_bool
    cmp r13, 24
    jbe .sort_insertion

    ; Radix sort is a good fit for large integer arrays. The runtime keeps
    ; the generic heapsort as the fallback when scratch allocation fails.
    cmp ebx, 1
    ja .sort_heap
    cmp r15, 1
    jb .sort_heap
    cmp r15, 8
    ja .sort_heap
    cmp r13, 64
    jb .sort_heap
    mov rdi, r14
    mov rsi, r13
    mov rdx, r15
    mov rcx, rbx
    call array_sort_radix
    test eax, eax
    jnz .sort_done

.sort_heap:
    mov rdi, r14
    mov rsi, r13
    mov rdx, r15
    mov rcx, rbx
    call array_sort_heap
    jmp .sort_done

.sort_insertion:
    mov rdi, r14
    mov rsi, r13
    mov rdx, r15
    mov rcx, rbx
    call array_sort_insertion
    jmp .sort_done

.sort_bool:
    cmp r15, 1
    jne .sort_heap
    xor r8, r8                     ; index
    xor r9, r9                     ; number of true values
.sort_bool_count:
    cmp r8, r13
    jae .sort_bool_write
    movzx eax, byte [r14 + r8]
    test eax, eax
    setnz al
    movzx eax, al
    add r9, rax
    inc r8
    jmp .sort_bool_count
.sort_bool_write:
    mov r8, r13
    sub r8, r9                     ; number of false values
    xor ecx, ecx
.sort_bool_zeros:
    cmp rcx, r8
    jae .sort_bool_ones
    mov byte [r14 + rcx], 0
    inc rcx
    jmp .sort_bool_zeros
.sort_bool_ones:
    mov r10, r8
.sort_bool_ones_loop:
    cmp r10, r13
    jae .sort_done
    mov byte [r14 + r10], 1
    inc r10
    jmp .sort_bool_ones_loop

.sort_done:
    add rsp, 2080
    pop r15
    pop r14
    pop r13
    pop r12
    pop rbx
.sort_null:
    ret

; Stable LSD radix sort. RDI=data, RSI=count, RDX=element size, RCX=mode.
; Returns EAX=1 on success, 0 when the scratch allocation fails. The caller
; falls back to heapsort in the latter case.
array_sort_radix:
    push rbx
    push r12
    push r13
    push r14
    push r15
    sub rsp, 2112
    mov r12, rdi                    ; original data
    mov r13, rsi                    ; count
    mov r14, rdx                    ; element size
    mov r15, rcx                    ; mode

    ; OR together every transformed key word to find digit positions that are
    ; zero in all elements. Those LSD passes cannot change the order, so they
    ; are skipped; sorting small keys with mostly zero high bytes avoids most
    ; of the full-array passes. The sign flip of the top byte is a single XOR
    ; on the whole element, so the scan is one load and one OR per element.
    mov qword [rsp + 2080], 0
    xor r9d, r9d                    ; sign flip, zero for unsigned modes
    cmp r15, 1
    jne .radix_mask_start
    mov r9, 1
    mov rcx, r14
    shl rcx, 3
    dec rcx
    shl r9, cl
.radix_mask_start:
    xor edi, edi
.radix_mask_element:
    cmp rdi, r13
    jae .radix_mask_done
    mov rax, rdi
    imul rax, r14
    add rax, r12
    cmp r14, 8
    je .radix_mask_qword
    cmp r14, 4
    je .radix_mask_dword
    cmp r14, 2
    je .radix_mask_word
    movzx r10d, byte [rax]
    xor r10, r9
    or qword [rsp + 2080], r10
    jmp .radix_mask_next
.radix_mask_qword:
    mov r10, qword [rax]
    xor r10, r9
    or qword [rsp + 2080], r10
    jmp .radix_mask_next
.radix_mask_dword:
    mov r10d, dword [rax]
    xor r10, r9
    or qword [rsp + 2080], r10
    jmp .radix_mask_next
.radix_mask_word:
    movzx r10d, word [rax]
    xor r10, r9
    or qword [rsp + 2080], r10
.radix_mask_next:
    inc rdi
    jmp .radix_mask_element
.radix_mask_done:

    mov rdi, r13
    mov rsi, r14
    call array_new_sized
    test rax, rax
    jz .radix_fail
    mov qword [rsp + 2048], rax     ; scratch handle
    mov rbx, qword [rax + 16]       ; scratch data
    mov qword [rsp + 2056], r12     ; source
    mov qword [rsp + 2064], rbx     ; destination
    mov qword [rsp + 2072], 0       ; byte position

.radix_pass:
    mov rcx, qword [rsp + 2072]
    shl rcx, 3
    mov rax, qword [rsp + 2080]
    shr rax, cl
    test al, 1
    jz .radix_skip
    lea rdi, [rsp]
    xor eax, eax
    mov ecx, 256
    cld
    rep stosq                       ; clear 256 counters

    mov r8, qword [rsp + 2056]
    xor ecx, ecx
    mov rdx, qword [rsp + 2072]
.radix_count_loop:
    cmp rcx, r13
    jae .radix_prefix
    mov rax, rcx
    imul rax, r14
    add rax, r8
    movzx eax, byte [rax + rdx]
    mov r11, r14
    dec r11
    cmp rdx, r11
    jne .radix_count_plain
    cmp r15, 1
    jne .radix_count_plain
    xor al, 0x80                    ; signed two's-complement high byte
.radix_count_plain:
    inc qword [rsp + rax*8]
    inc rcx
    jmp .radix_count_loop

.radix_prefix:
    xor ecx, ecx
    xor edx, edx
.radix_prefix_loop:
    mov rax, qword [rsp + rcx*8]
    mov qword [rsp + rcx*8], rdx
    add rdx, rax
    inc rcx
    cmp rcx, 256
    jb .radix_prefix_loop

    mov r8, qword [rsp + 2056]
    mov r9, qword [rsp + 2064]
    xor ecx, ecx
    mov rdx, qword [rsp + 2072]
.radix_distribute_loop:
    cmp rcx, r13
    jae .radix_pass_done
    mov rax, rcx
    imul rax, r14
    add rax, r8
    movzx eax, byte [rax + rdx]
    mov r11, r14
    dec r11
    cmp rdx, r11
    jne .radix_distribute_plain
    cmp r15, 1
    jne .radix_distribute_plain
    xor al, 0x80
.radix_distribute_plain:
    mov r10, qword [rsp + rax*8]
    inc qword [rsp + rax*8]
    imul r10, r14
    add r10, r9                    ; destination address
    mov rax, rcx
    imul rax, r14
    add rax, r8                    ; source address
    cmp r14, 1
    je .radix_copy_byte
    cmp r14, 2
    je .radix_copy_word
    cmp r14, 4
    je .radix_copy_dword
    mov r11, qword [rax]
    mov qword [r10], r11
    jmp .radix_next
.radix_copy_byte:
    mov r11b, byte [rax]
    mov byte [r10], r11b
    jmp .radix_next
.radix_copy_word:
    mov r11w, word [rax]
    mov word [r10], r11w
    jmp .radix_next
.radix_copy_dword:
    mov r11d, dword [rax]
    mov dword [r10], r11d
.radix_next:
    inc rcx
    jmp .radix_distribute_loop

.radix_pass_done:
    mov rax, qword [rsp + 2056]
    mov rdx, qword [rsp + 2064]
    mov qword [rsp + 2056], rdx
    mov qword [rsp + 2064], rax
    inc qword [rsp + 2072]
    jmp .radix_advance
.radix_skip:
    inc qword [rsp + 2072]
.radix_advance:
    mov rax, qword [rsp + 2072]
    cmp rax, r14
    jb .radix_pass

    mov rsi, qword [rsp + 2056]
    cmp rsi, r12
    je .radix_free
    mov rdi, r12
    mov rcx, r13
    imul rcx, r14
    cld
    rep movsb
.radix_free:
    mov rdi, qword [rsp + 2048]
    call array_free
    mov eax, 1
    jmp .radix_done
.radix_fail:
    xor eax, eax
.radix_done:
    add rsp, 2112
    pop r15
    pop r14
    pop r13
    pop r12
    pop rbx
    ret

; RDI=data, RSI=count, RDX=size, RCX=mode.
array_sort_insertion:
    push rbx
    push rbp
    push r12
    push r13
    push r14
    push r15
    sub rsp, 8
    mov r12, rdi
    mov r13, rsi
    mov r14, rdx
    mov r15, rcx
    mov rbx, 1
.insertion_outer:
    cmp rbx, r13
    jae .insertion_done
    mov rbp, rbx
.insertion_inner:
    test rbp, rbp
    jz .insertion_next
    mov rdi, r12
    mov rsi, rbp
    lea rdx, [rbp - 1]
    mov rcx, r14
    mov r8, r15
    call array_sort_less
    test eax, eax
    jz .insertion_next
    mov rdi, r12
    mov rsi, rbp
    lea rdx, [rbp - 1]
    mov rcx, r14
    call array_sort_swap
    dec rbp
    jmp .insertion_inner
.insertion_next:
    inc rbx
    jmp .insertion_outer
.insertion_done:
    add rsp, 8
    pop r15
    pop r14
    pop r13
    pop r12
    pop rbp
    pop rbx
    ret

; RDI=data, RSI=count, RDX=size, RCX=mode.
array_sort_heap:
    push rbx
    push r12
    push r13
    push r14
    push r15
    mov r12, rdi
    mov r13, rsi
    mov r14, rdx
    mov r15, rcx
    cmp r13, 1
    jbe .heap_done
    mov rbx, r13
    shr rbx, 1
    dec rbx
.heap_build:
    mov rdi, r12
    mov rsi, rbx
    mov rdx, r13
    mov rcx, r14
    mov r8, r15
    call array_sort_sift_down
    test rbx, rbx
    jz .heap_build_done
    dec rbx
    jmp .heap_build
.heap_build_done:
    mov rbx, r13
    dec rbx
.heap_extract:
    test rbx, rbx
    jz .heap_done
    mov rdi, r12
    xor esi, esi
    mov rdx, rbx
    mov rcx, r14
    call array_sort_swap
    mov rdi, r12
    xor esi, esi
    mov rdx, rbx
    mov rcx, r14
    mov r8, r15
    call array_sort_sift_down
    dec rbx
    jmp .heap_extract
.heap_done:
    pop r15
    pop r14
    pop r13
    pop r12
    pop rbx
    ret

; RDI=data, RSI=root, RDX=count, RCX=size, R8=mode.
array_sort_sift_down:
    push rbx
    push rbp
    push r12
    push r13
    push r14
    push r15
    sub rsp, 8
    mov r12, rdi
    mov r13, rdx
    mov r14, rcx
    mov r15, r8
    mov rbx, rsi
.sift_loop:
    lea rbp, [rbx*2 + 1]
    cmp rbp, r13
    jae .sift_done
    lea r10, [rbp + 1]
    cmp r10, r13
    jae .sift_compare_root
    mov rdi, r12
    mov rsi, rbp
    mov rdx, r10
    mov rcx, r14
    mov r8, r15
    call array_sort_less
    test eax, eax
    jz .sift_compare_root
    inc rbp
.sift_compare_root:
    mov rdi, r12
    mov rsi, rbx
    mov rdx, rbp
    mov rcx, r14
    mov r8, r15
    call array_sort_less
    test eax, eax
    jz .sift_done
    mov rdi, r12
    mov rsi, rbx
    mov rdx, rbp
    mov rcx, r14
    call array_sort_swap
    mov rbx, rbp
    jmp .sift_loop
.sift_done:
    add rsp, 8
    pop r15
    pop r14
    pop r13
    pop r12
    pop rbp
    pop rbx
    ret

; RDI=data, RSI=i, RDX=j, RCX=size. Swaps two elements in place.
array_sort_swap:
    mov r8, rsi
    imul r8, rcx
    add r8, rdi
    mov r9, rdx
    imul r9, rcx
    add r9, rdi
    cmp rcx, 1
    je .swap_byte
    cmp rcx, 2
    je .swap_word
    cmp rcx, 4
    je .swap_dword
    mov r10, qword [r8]
    mov r11, qword [r9]
    mov qword [r8], r11
    mov qword [r9], r10
    ret
.swap_byte:
    mov r10b, byte [r8]
    mov r11b, byte [r9]
    mov byte [r8], r11b
    mov byte [r9], r10b
    ret
.swap_word:
    mov r10w, word [r8]
    mov r11w, word [r9]
    mov word [r8], r11w
    mov word [r9], r10w
    ret
.swap_dword:
    mov r10d, dword [r8]
    mov r11d, dword [r9]
    mov dword [r8], r11d
    mov dword [r9], r10d
    ret

; RDI=data, RSI=i, RDX=j, RCX=size, R8=mode. EAX=1 when data[i] < data[j].
array_sort_less:
    mov r9, rsi
    imul r9, rcx
    add r9, rdi
    mov r10, rdx
    imul r10, rcx
    add r10, rdi
    cmp r8d, 4
    je .less_f16
    cmp r8d, 2
    je .less_f32
    cmp r8d, 3
    je .less_f64
    cmp rcx, 1
    je .less_load_byte
    cmp rcx, 2
    je .less_load_word
    cmp rcx, 4
    je .less_load_dword
    mov rax, qword [r9]
    mov rdx, qword [r10]
    cmp r8d, 1
    je .less_signed_cmp
    jmp .less_unsigned_cmp
.less_load_byte:
    cmp r8d, 1
    je .less_load_byte_signed
    movzx eax, byte [r9]
    movzx edx, byte [r10]
    jmp .less_unsigned_cmp
.less_load_byte_signed:
    movsx rax, byte [r9]
    movsx rdx, byte [r10]
    jmp .less_signed_cmp
.less_load_word:
    cmp r8d, 1
    je .less_load_word_signed
    movzx eax, word [r9]
    movzx edx, word [r10]
    jmp .less_unsigned_cmp
.less_load_word_signed:
    movsx rax, word [r9]
    movsx rdx, word [r10]
    jmp .less_signed_cmp
.less_load_dword:
    cmp r8d, 1
    je .less_load_dword_signed
    mov eax, dword [r9]
    mov edx, dword [r10]
    jmp .less_unsigned_cmp
.less_load_dword_signed:
    movsxd rax, dword [r9]
    movsxd rdx, dword [r10]
    jmp .less_signed_cmp
.less_unsigned_cmp:
    cmp rax, rdx
    setb al
    movzx eax, al
    ret
.less_signed_cmp:
    cmp rax, rdx
    setl al
    movzx eax, al
    ret
.less_f32:
    mov eax, dword [r9]
    mov edx, dword [r10]
    movd xmm0, eax
    movd xmm1, edx
    ucomiss xmm0, xmm1
    jp .less_f32_nan
    setb al
    movzx eax, al
    ret
.less_f32_nan:
    ucomiss xmm0, xmm0
    jp .less_false
    mov eax, 1
    ret
.less_f64:
    mov rax, qword [r9]
    mov rdx, qword [r10]
    movq xmm0, rax
    movq xmm1, rdx
    ucomisd xmm0, xmm1
    jp .less_f64_nan
    setb al
    movzx eax, al
    ret
.less_f64_nan:
    ucomisd xmm0, xmm0
    jp .less_false
    mov eax, 1
    ret
.less_f16:
    ; Map binary16 values to unsigned keys. Flipping the sign bit for
    ; positive values and all bits for negative values gives numeric order;
    ; NaNs are mapped to the end without calling the f32 conversion helper.
    movzx eax, word [r9]
    mov ecx, eax
    and ecx, 0x7c00
    cmp ecx, 0x7c00
    jne .less_f16_left_numeric
    mov ecx, eax
    and ecx, 0x03ff
    jz .less_f16_left_numeric
    mov eax, 0xffff
    jmp .less_f16_left_ready
.less_f16_left_numeric:
    test eax, 0x8000
    jz .less_f16_left_positive
    not eax
    and eax, 0xffff
    jmp .less_f16_left_ready
.less_f16_left_positive:
    or eax, 0x8000
.less_f16_left_ready:
    movzx edx, word [r10]
    mov ecx, edx
    and ecx, 0x7c00
    cmp ecx, 0x7c00
    jne .less_f16_right_numeric
    mov ecx, edx
    and ecx, 0x03ff
    jz .less_f16_right_numeric
    mov edx, 0xffff
    jmp .less_f16_right_ready
.less_f16_right_numeric:
    test edx, 0x8000
    jz .less_f16_right_positive
    not edx
    and edx, 0xffff
    jmp .less_f16_right_ready
.less_f16_right_positive:
    or edx, 0x8000
.less_f16_right_ready:
    cmp eax, edx
    setb al
    movzx eax, al
    ret
.less_false:
    xor eax, eax
    ret

%macro ARRAY_SORT_WRAPPER 2
    global array_sort_%1
    array_sort_%1:
        mov esi, %2
        jmp array_sort
%endmacro

ARRAY_SORT_WRAPPER i8, 1
ARRAY_SORT_WRAPPER u8, 0
ARRAY_SORT_WRAPPER i16, 1
ARRAY_SORT_WRAPPER u16, 0
ARRAY_SORT_WRAPPER i32, 1
ARRAY_SORT_WRAPPER u32, 0
ARRAY_SORT_WRAPPER i64, 1
ARRAY_SORT_WRAPPER u64, 0
ARRAY_SORT_WRAPPER f16, 4
ARRAY_SORT_WRAPPER f32, 2
ARRAY_SORT_WRAPPER f64, 3
ARRAY_SORT_WRAPPER bool, 5
ARRAY_SORT_WRAPPER char, 0
ARRAY_SORT_WRAPPER error, 0

; Return the data pointer from any dynamic-array handle.
; All typed array handles share the same 32-byte header layout.
global array_as_ptr
array_as_ptr:
    test rdi, rdi
    jz .array_as_ptr_empty
    mov rax, qword [rdi + 16]
    ret
.array_as_ptr_empty:
    xor eax, eax
    ret

section .note.GNU-stack noalloc noexec nowrite progbits
