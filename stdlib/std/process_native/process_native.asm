default rel

section .rodata
sh_path: db "/bin/sh", 0
sh_name: db "sh", 0
sh_flag: db "-c", 0
empty_env: dq 0

section .text
global process_spawn
global process_exec
global process_wait
global process_kill
global process_exit

; process_spawn(command: *u8, length: i64) -> i64
process_spawn:
    ; save command ptr/len
    push rbp
    mov rbp, rsp
    push r12
    push r13
    push r14
    mov r12, rdi       ; command ptr
    mov r13, rsi       ; length

    mov eax, 57        ; SYS_fork
    syscall
    cmp rax, 0
    jl .spawn_error
    jg .spawn_parent

    ; child: build null-terminated command on stack
    ; allocate length+1 (aligned)
    mov rax, r13
    add rax, 16
    and rax, -16
    sub rsp, rax
    mov r14, rsp       ; buffer
    ; copy command
    mov rdi, r14
    mov rsi, r12
    mov rcx, r13
    rep movsb
    mov byte [r14 + r13], 0

    ; build argv on stack: [sh_name, sh_flag, cmd, 0]
    sub rsp, 32
    lea rax, [rel sh_name]
    mov [rsp], rax
    lea rax, [rel sh_flag]
    mov [rsp+8], rax
    mov [rsp+16], r14
    mov qword [rsp+24], 0

    ; execve
    lea rdi, [rel sh_path]
    mov rsi, rsp       ; argv
    lea rdx, [rel empty_env] ; envp
    mov eax, 59        ; SYS_execve
    syscall
    ; if exec fails, exit 127
    mov edi, 127
    mov eax, 60
    syscall

.spawn_parent:
    pop r14
    pop r13
    pop r12
    pop rbp
    ret

.spawn_error:
    mov rax, -1
    pop r14
    pop r13
    pop r12
    pop rbp
    ret

; process_exec(command: *u8, length: i64) -> i64
process_exec:
    push rbp
    mov rbp, rsp
    push r12
    push r13
    push r14
    mov r12, rdi
    mov r13, rsi

    mov rax, r13
    add rax, 16
    and rax, -16
    sub rsp, rax
    mov r14, rsp
    mov rdi, r14
    mov rsi, r12
    mov rcx, r13
    rep movsb
    mov byte [r14 + r13], 0

    sub rsp, 32
    lea rax, [rel sh_name]
    mov [rsp], rax
    lea rax, [rel sh_flag]
    mov [rsp+8], rax
    mov [rsp+16], r14
    mov qword [rsp+24], 0

    lea rdi, [rel sh_path]
    mov rsi, rsp
    lea rdx, [rel empty_env]
    mov eax, 59
    syscall
    ; execve only returns on failure, and by then RSP points into the argv
    ; block. Restore the frame from RBP before popping the saved registers.
    lea rsp, [rbp - 24]
    pop r14
    pop r13
    pop r12
    pop rbp
    ret

; process_wait(pid: i64) -> i64
process_wait:
    push rbp
    mov rbp, rsp
    sub rsp, 16
    mov rsi, rsp       ; status ptr
    xor rdx, rdx       ; options 0
    xor r10, r10       ; rusage 0
    mov eax, 61        ; SYS_wait4
    syscall
    cmp rax, 0
    jl .wait_error
    mov eax, [rsp]
    ; WIFEXITED: (status & 0x7f) == 0
    mov ecx, eax
    and ecx, 0x7f
    jne .wait_signal
    shr eax, 8
    and eax, 0xff
    add rsp, 16
    pop rbp
    ret
.wait_signal:
    mov eax, ecx
    add eax, 128
    add rsp, 16
    pop rbp
    ret
.wait_error:
    mov rax, -1
    add rsp, 16
    pop rbp
    ret

; process_kill(pid: i64, signal: i64) -> i64
process_kill:
    mov eax, 62        ; SYS_kill
    syscall
    ret

; process_exit(status: i64) -> void
process_exit:
    mov eax, 60        ; SYS_exit
    syscall
    ud2                 ; SYS_exit never returns
