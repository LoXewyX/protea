; Low-level bump arena for Protea.
;
; arena_new(capacity: i64) -> arena*
; arena_alloc(arena*, size: i64, alignment: i64) -> u8*
; arena_mark(arena*) -> i64
; arena_rewind(arena*, mark: i64) -> bool
; arena_reset(arena*) -> void
; arena_used(arena*) -> i64
; arena_remaining(arena*) -> i64
; arena_contains(arena*, pointer: u8*) -> bool
; arena_free(arena*) -> void
;
; The returned handle is a 32-byte block:
;   +0  data base
;   +8  capacity
;   +16 bytes used
;   +24 reserved (unused)
;
; This is deliberately a raw-pointer API. It does not participate in the
; compiler's ownership tracking; callers must arrange exactly one free, or put
; the handle in a Drop-managed struct whose destructor calls arena::free.

bits 64
default rel

extern protea_thread_yield:weak

%define ARENA_HEADER_SIZE    32

%define ARENA_STATIC_HEAP_SIZE (64 * 1024 * 1024)
section .bss
alignb 16
arena_static_heap:   resb ARENA_STATIC_HEAP_SIZE
arena_static_used:   resq 1
alignb 4
arena_static_lock:   resd 1

section .text

global arena_new
global arena_alloc
global arena_mark
global arena_rewind
global arena_reset
global arena_used
global arena_remaining
global arena_contains
global arena_free

; RDI=byte count. Returns 16-byte-aligned storage from the static pool, or
; NULL when the pool is exhausted. No mapping syscall is issued. The bump
; pointer is shared by every thread, so each arena reservation takes a spinlock.
arena_static_alloc:
    test rdi, rdi
    js .static_alloc_fail
    add rdi, 15
    jc .static_alloc_fail
    and rdi, -16
.static_alloc_lock:
    xor r8d, r8d
.static_alloc_spin:
    mov eax, 1
    xchg eax, [rel arena_static_lock]
    test eax, eax
    jz .static_alloc_locked
    pause
    inc r8d
    cmp r8d, 64
    jb .static_alloc_spin
    mov rax, protea_thread_yield
    test rax, rax
    jz .static_alloc_lock
    call rax
    jmp .static_alloc_lock
.static_alloc_locked:
    mov rdx, [rel arena_static_used]
    mov rcx, rdx
    add rcx, rdi
    jc .static_alloc_full
    cmp rcx, ARENA_STATIC_HEAP_SIZE
    ja .static_alloc_full
    mov [rel arena_static_used], rcx
    mov dword [rel arena_static_lock], 0
    lea rax, [rel arena_static_heap]
    add rax, rdx
    ret
.static_alloc_full:
    mov dword [rel arena_static_lock], 0
.static_alloc_fail:
    xor eax, eax
    ret

; RDI=capacity. Returns an opaque arena handle or NULL on invalid size/error.
arena_new:
    push r12
    mov r12, rdi
    test r12, r12
    jle .new_fail
    mov rax, r12
    add rax, ARENA_HEADER_SIZE
    jc .new_fail
    test rax, rax
    js .new_fail
    mov rdi, rax
    call arena_static_alloc
    test rax, rax
    jz .new_fail

    lea rcx, [rax + ARENA_HEADER_SIZE]
    mov [rax], rcx                 ; data base
    mov [rax + 8], r12             ; capacity
    mov qword [rax + 16], 0        ; used
    pop r12
    ret

.new_fail:
    xor eax, eax
    pop r12
    ret

; RDI=arena, RSI=size, RDX=alignment. Returns aligned data pointer or NULL.
arena_alloc:
    test rdi, rdi
    jz .alloc_fail
    test rsi, rsi
    jle .alloc_fail
    test rdx, rdx
    jle .alloc_fail

    ; Alignment must be a positive power of two.
    mov rax, rdx
    dec rax
    test rdx, rax
    jnz .alloc_fail

    mov rcx, [rdi]                 ; base
    mov r8, [rdi + 8]              ; capacity
    mov r9, [rdi + 16]             ; used

    mov rax, rdx
    dec rax                        ; alignment mask
    add rax, r9                    ; used + mask
    jc .alloc_fail
    mov r10, rdx
    dec r10
    not r10
    and rax, r10                   ; aligned offset
    cmp rax, r8
    ja .alloc_fail
    mov r10, r8
    sub r10, rax                   ; remaining capacity
    cmp rsi, r10
    ja .alloc_fail

    mov r10, rax                  ; aligned offset
    add r10, rsi                  ; new used
    mov [rdi + 16], r10
    add rax, rcx                  ; result pointer = base + offset
    ret

.alloc_fail:
    xor eax, eax
    ret

; RDI=arena. Returns the current bump offset, or -1 for NULL.
arena_mark:
    test rdi, rdi
    jz .mark_fail
    mov rax, [rdi + 16]
    ret
.mark_fail:
    mov rax, -1
    ret

; RDI=arena, RSI=mark. Rewinds only to a valid prior offset.
arena_rewind:
    test rdi, rdi
    jz .rewind_fail
    test rsi, rsi
    js .rewind_fail
    mov rax, [rdi + 8]
    cmp rsi, rax
    ja .rewind_fail
    mov rax, [rdi + 16]
    cmp rsi, rax
    ja .rewind_fail
    mov [rdi + 16], rsi
    mov eax, 1
    ret
.rewind_fail:
    xor eax, eax
    ret

arena_reset:
    test rdi, rdi
    jz .reset_done
    mov qword [rdi + 16], 0
.reset_done:
    ret

arena_used:
    test rdi, rdi
    jz .used_zero
    mov rax, [rdi + 16]
    ret
.used_zero:
    xor eax, eax
    ret

arena_remaining:
    test rdi, rdi
    jz .remaining_zero
    mov rax, [rdi + 8]
    sub rax, [rdi + 16]
    ret
.remaining_zero:
    xor eax, eax
    ret

; RDI=arena, RSI=pointer. True when pointer is in [base, base+used).
arena_contains:
    test rdi, rdi
    jz .contains_false
    test rsi, rsi
    jz .contains_false
    mov rax, [rdi]
    cmp rsi, rax
    jb .contains_false
    mov rcx, rax
    add rcx, [rdi + 16]
    cmp rsi, rcx
    jae .contains_false
    mov eax, 1
    ret
.contains_false:
    xor eax, eax
    ret

; RDI=arena. NULL is accepted as a no-op.
;
; The static heap is a bump allocator, so a block can be returned only when it
; is the most recent allocation: the block's end must still equal the bump
; pointer. Freeing the top block rewinds the pointer; freeing anything below it
; is a no-op, because later live allocations cannot be moved. Callers that want
; their blocks reused free them in reverse allocation order.
arena_free:
    test rdi, rdi
    jz .free_done
    lea rax, [rel arena_static_heap]
    mov rcx, rdi
    sub rcx, rax                 ; offset of the handle in the heap
    cmp rcx, ARENA_STATIC_HEAP_SIZE
    jae .free_done
    mov r8, [rdi + 8]            ; capacity
    add r8, ARENA_HEADER_SIZE
    jc .free_done
    add r8, 15
    jc .free_done
    and r8, -16                  ; rounded size, as arena_static_alloc did
    mov r9, ARENA_STATIC_HEAP_SIZE
    sub r9, rcx
    cmp r8, r9
    ja .free_done
.free_spin:
    mov eax, 1
    xchg eax, [rel arena_static_lock]
    test eax, eax
    jz .free_locked
    pause
    jmp .free_spin
.free_locked:
    mov rdx, [rel arena_static_used]
    mov rax, rcx
    add rax, r8
    cmp rax, rdx
    jne .free_unlock
    mov [rel arena_static_used], rcx
.free_unlock:
    mov dword [rel arena_static_lock], 0
.free_done:
    ret
