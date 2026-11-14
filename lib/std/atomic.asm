; Sequentially consistent i64 atomics for Linux x86-64.
;
; All functions take the address of a naturally aligned i64 in RDI. The x86-64
; locked operations provide the full memory barrier required for seq_cst.

bits 64
default rel

section .text

global atomic_load_i64
global atomic_store_i64
global atomic_compare_exchange_i64
global atomic_fetch_add_i64
global atomic_fetch_sub_i64
global atomic_swap_i64

; RDI=pointer, returns the current value.
atomic_load_i64:
    mov rax, qword [rdi]
    ret

; RDI=pointer, RSI=value. XCHG is implicitly locked and seq_cst.
atomic_store_i64:
    xchg qword [rdi], rsi
    ret

; RDI=pointer, RSI=expected, RDX=desired.
; Returns RAX=success (bool), RDX=observed value.
atomic_compare_exchange_i64:
    mov rax, rsi
    lock cmpxchg qword [rdi], rdx
    sete cl
    mov rdx, rax
    movzx eax, cl
    ret

; RDI=pointer, RSI=delta. Returns the previous value in RAX.
atomic_fetch_add_i64:
    mov rax, rsi
    lock xadd qword [rdi], rax
    ret

; RDI=pointer, RSI=delta. Returns the previous value in RAX.
atomic_fetch_sub_i64:
    mov rax, rsi
    neg rax
    lock xadd qword [rdi], rax
    ret

; RDI=pointer, RSI=value. Returns the previous value in RAX.
atomic_swap_i64:
    mov rax, rsi
    xchg qword [rdi], rax
    ret

section .note.GNU-stack noalloc noexec nowrite progbits
