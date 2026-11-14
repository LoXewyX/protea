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
; The returned handle is a 32-byte mmap allocation:
;   +0  data base
;   +8  capacity
;   +16 bytes used
;   +24 total mapping size
;
; This is deliberately a raw-pointer API. It does not participate in the
; compiler's ownership tracking; callers must arrange exactly one free, or put
; the handle in a Drop-managed struct whose destructor calls arena::free.

bits 64
default rel

%define SYS_MMAP             9
%define SYS_MUNMAP           11
%define PROT_READ_WRITE      3
%define MAP_PRIVATE_ANON     0x22
%define ARENA_HEADER_SIZE    32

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
    mov rsi, rax                    ; total mapping size

    xor edi, edi
    mov edx, PROT_READ_WRITE
    mov r10d, MAP_PRIVATE_ANON
    mov r8, -1
    xor r9d, r9d
    mov eax, SYS_MMAP
    syscall
    test rax, rax
    js .new_fail

    lea rcx, [rax + ARENA_HEADER_SIZE]
    mov [rax], rcx                 ; data base
    mov [rax + 8], r12             ; capacity
    mov qword [rax + 16], 0        ; used
    mov rdx, r12
    add rdx, ARENA_HEADER_SIZE
    mov [rax + 24], rdx            ; total mapping size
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

    add rax, rcx                  ; result pointer
    sub rax, rcx                  ; recover aligned offset
    add rax, rsi
    mov [rdi + 16], rax
    add rax, rcx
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
arena_free:
    test rdi, rdi
    jz .free_done
    mov rsi, [rdi + 24]
    mov eax, SYS_MUNMAP
    syscall
.free_done:
    ret
