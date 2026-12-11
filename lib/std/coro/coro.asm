; Stackful coroutine runtime for Protea.
;
; A coroutine is a small stack plus a saved register context. `spawn` reserves a
; frame (128-byte header + 16 KiB stack) from a static arena and runs nothing;
; `run` switches into it, runs it to completion on its own stack, and returns
; whatever the body returned. Because the body keeps running on a real stack,
; `run` called from inside another coroutine nests: the caller's frame stays
; alive and suspended without occupying a kernel thread.
;
; coro_spawn(entry: fn(i64) -> i64, arg: i64) -> handle (or null)
; coro_run(handle) -> i64
;
; Frames come from a lock-protected free list backed by a bump arena, so a loop
; that spawns and awaits one task at a time reuses the same frame, while a tree
; of nested tasks uses one frame per live task. `run` releases the frame, so a
; handle must be run exactly once; a second run is undefined (the frame may
; already belong to another coroutine). Nothing here is preemptible: a body that
; never returns starves its parent, and a body that overflows its 16 KiB stack
; corrupts the neighbouring frame.

bits 64
default rel

%define CORO_STACK_SIZE   16384
%define CORO_FRAME_SIZE   16512          ; 128-byte header + stack, 16-byte aligned
%define CORO_MAX_FRAMES   2048
%define CORO_ARENA_SIZE   CORO_FRAME_SIZE * CORO_MAX_FRAMES

; Saved-register context (the first 7 slots of a frame and of the caller's
; 64-byte local block have the same shape).
%define CORO_RSP      0
%define CORO_RBX      8
%define CORO_RBP      16
%define CORO_R12      24
%define CORO_R13      32
%define CORO_R14      40
%define CORO_R15      48

; Frame-only fields.
%define CORO_STATE    56
%define CORO_ENTRY    64
%define CORO_ARG      72
%define CORO_RESULT   80
%define CORO_PARENT   88
%define CORO_NEXT     96
%define CORO_LOCAL_CTX 64                ; caller-side block, one spare slot at +56

%define CORO_FRESH    0
%define CORO_DONE     2

; Guards. A wrong answer from an exhausted arena or a smashed stack is worse
; than a crash, so both abort with a diagnostic instead of returning 0.
%define CORO_CANARY   0x434F524F43414E59   ; "COROCANY" at the low end of each stack
%define CORO_STACK_BASE 128               ; first byte of the stack area

section .bss
align 64
coro_arena:     resb CORO_ARENA_SIZE
coro_lock:      resd 1

section .data
align 8
coro_top:       dq coro_arena
coro_free:      dq 0

coro_exhausted_msg: db "protea: coroutine arena exhausted (2048 live tasks); no result was produced", 10
coro_exhausted_len equ $ - coro_exhausted_msg
coro_overflow_msg:  db "protea: coroutine stack overflow (16384 bytes); no result was produced", 10
coro_overflow_len  equ $ - coro_overflow_msg

section .text
global protea_coro_spawn
global protea_coro_run

; rsi = message, edx = length. Writes it to stderr and exits with status 1.
coro_abort:
    mov eax, 1                        ; SYS_write
    mov edi, 2                        ; stderr
    syscall
    mov eax, 60                       ; SYS_exit
    mov edi, 1
    syscall
    ud2

coro_exhausted_abort:
    lea rsi, [coro_exhausted_msg]
    mov edx, coro_exhausted_len
    call coro_abort

coro_overflow_abort:
    lea rsi, [coro_overflow_msg]
    mov edx, coro_overflow_len
    call coro_abort

; coro_take_frame() -> rax = frame pointer, or 0 when the arena is exhausted.
coro_take_frame:
    mov eax, 1
.lock:
    xchg eax, [coro_lock]
    test eax, eax
    jz .locked
    pause
    mov eax, 1
    jmp .lock
.locked:
    mov rax, [coro_free]
    test rax, rax
    jz .bump
    mov rdx, [rax + CORO_NEXT]
    mov [coro_free], rdx
    jmp .unlock
.bump:
    mov rax, [coro_top]
    lea rdx, [rax + CORO_FRAME_SIZE]
    lea rcx, [coro_arena + CORO_ARENA_SIZE]
    cmp rdx, rcx
    ja .empty
    mov [coro_top], rdx
    jmp .unlock
.empty:
    xor eax, eax
.unlock:
    mov dword [coro_lock], 0
    ret

; coro_release_frame(rdi = frame)
coro_release_frame:
    mov eax, 1
.lock:
    xchg eax, [coro_lock]
    test eax, eax
    jz .locked
    pause
    mov eax, 1
    jmp .lock
.locked:
    mov rax, [coro_free]
    mov [rdi + CORO_NEXT], rax
    mov [coro_free], rdi
    mov dword [coro_lock], 0
    ret

; coro_switch(rdi = from, rsi = to)
;
; Saves the callee-saved registers and the stack pointer of `from`, then
; restores `to` and returns into it. A fresh frame's saved rsp points at the
; address of coro_trampoline, so that `ret` enters it.
coro_switch:
    mov [rdi + CORO_RBX], rbx
    mov [rdi + CORO_RBP], rbp
    mov [rdi + CORO_R12], r12
    mov [rdi + CORO_R13], r13
    mov [rdi + CORO_R14], r14
    mov [rdi + CORO_R15], r15
    mov [rdi + CORO_RSP], rsp
    mov rbx, [rsi + CORO_RBX]
    mov rbp, [rsi + CORO_RBP]
    mov r12, [rsi + CORO_R12]
    mov r13, [rsi + CORO_R13]
    mov r14, [rsi + CORO_R14]
    mov r15, [rsi + CORO_R15]
    mov rsp, [rsi + CORO_RSP]
    ret

; First instruction of every coroutine. r12 holds its own frame (restored by
; coro_switch), so the body is called exactly like a normal function.
coro_trampoline:
    mov rax, [r12 + CORO_ENTRY]
    mov rdi, [r12 + CORO_ARG]
    call rax
    mov rcx, CORO_CANARY
    cmp [r12 + CORO_STACK_BASE], rcx
    jne coro_overflow_abort
    mov [r12 + CORO_RESULT], rax
    mov qword [r12 + CORO_STATE], CORO_DONE
    mov rdi, r12                      ; from = this frame
    mov rsi, [r12 + CORO_PARENT]      ; to = its caller's context
    call coro_switch
    ud2

; protea_coro_spawn(rdi = entry, rsi = arg) -> rax = handle, or 0.
protea_coro_spawn:
    push rbx
    push r12
    push r13
    mov r12, rdi
    mov r13, rsi
    call coro_take_frame
    test rax, rax
    jz .full
    mov rbx, rax
    lea rdx, [rbx + CORO_FRAME_SIZE]
    and rdx, -16
    sub rdx, 8
    lea rcx, [coro_trampoline]
    mov [rdx], rcx
    mov [rbx + CORO_RSP], rdx
    mov qword [rbx + CORO_STATE], CORO_FRESH
    mov [rbx + CORO_ENTRY], r12
    mov [rbx + CORO_ARG], r13
    mov qword [rbx + CORO_RESULT], 0
    mov [rbx + CORO_R12], rbx
    mov rcx, CORO_CANARY
    mov [rbx + CORO_STACK_BASE], rcx
    mov rax, rbx
    pop r13
    pop r12
    pop rbx
    ret
.full:
    pop r13
    pop r12
    pop rbx
    jmp coro_exhausted_abort

; protea_coro_run(rdi = handle) -> rax = body result.
protea_coro_run:
    test rdi, rdi
    jz .null
    sub rsp, CORO_LOCAL_CTX
    mov [rsp + 56], rdi               ; keep the handle in the spare slot
    mov [rdi + CORO_PARENT], rsp      ; the coroutine will return into this block
    mov rsi, rdi                      ; to = coroutine frame
    mov rdi, rsp                      ; from = caller-local context
    call coro_switch
    mov rdi, [rsp + 56]
    mov rax, [rdi + CORO_RESULT]
    mov [rsp + 56], rax
    call coro_release_frame
    mov rax, [rsp + 56]
    add rsp, CORO_LOCAL_CTX
    ret
.null:
    xor eax, eax
    ret
