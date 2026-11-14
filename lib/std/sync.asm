; WaitGroup-style counter using Linux futexes. Add work before launching tasks,
; call done from each task, and wait from the coordinator. Free after wait.

bits 64
default rel
%define SYS_MMAP 9
%define SYS_MUNMAP 11
%define SYS_FUTEX 202
%define PROT_READ_WRITE 3
%define MAP_PRIVATE_ANON 0x22
%define FUTEX_WAIT 0
%define FUTEX_WAKE 1
%define FUTEX_WAKE_ALL 0x7fffffff

section .text
global protea_waitgroup_new
global protea_waitgroup_add
global protea_waitgroup_done
global protea_waitgroup_wait
global protea_waitgroup_free

; Header is one 32-bit counter in a zero-initialized mmap page.
protea_waitgroup_new:
    mov eax, SYS_MMAP
    xor edi, edi
    mov esi, 4096
    mov edx, PROT_READ_WRITE
    mov r10d, MAP_PRIVATE_ANON
    mov r8, -1
    xor r9d, r9d
    syscall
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
    mov esi, 4096
    mov eax, SYS_MUNMAP
    syscall
.free_done:
    ret
