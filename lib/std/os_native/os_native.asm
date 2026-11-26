; Protea std::os native primitives for Linux x86-64, NASM syntax.
; System V AMD64 ABI. Uses Linux syscalls directly; no libc dependency.
;
; getcwd, chdir, uname_field, and read_environ return a byte count on success
; and a negative errno (or -2 for "buffer too small") on failure.

default rel

section .rodata
os_environ_path: db "/proc/self/environ", 0

section .text
global os_getpid
global os_getppid
global os_getcwd
global os_chdir
global os_uname_field
global os_read_environ
global os_exit

os_getpid:
    mov eax, 39                 ; SYS_getpid
    syscall
    ret

os_getppid:
    mov eax, 110                ; SYS_getppid
    syscall
    ret

; os_getcwd(buffer: *u8, capacity: i64) -> i64
os_getcwd:
    mov eax, 79                 ; SYS_getcwd
    syscall
    test rax, rax
    js .getcwd_done
    test rax, rax
    jz .getcwd_done
    cmp byte [rdi + rax - 1], 0
    jne .getcwd_done
    dec rax                     ; drop the trailing NUL from the count
.getcwd_done:
    ret

; os_chdir(path: *u8) -> i64. The caller supplies a NUL-terminated path.
os_chdir:
    mov eax, 80                 ; SYS_chdir
    syscall
    ret

; os_uname_field(field: i64, buffer: *u8, capacity: i64) -> i64
; field: 0 sysname, 1 nodename, 2 release, 3 version, 4 machine, 5 domainname.
os_uname_field:
    cmp rdi, 5
    ja .uname_bad
    mov r8, rdi                 ; field
    mov r9, rsi                 ; destination
    mov r10, rdx                ; capacity
    sub rsp, 392                ; struct utsname: six 65-byte fields
    mov rdi, rsp
    mov eax, 63                 ; SYS_uname
    syscall
    test rax, rax
    js .uname_fail

    imul r8, r8, 65
    add r8, rsp
    xor ecx, ecx
.find_nul:
    cmp rcx, 65
    jae .length_ready
    cmp byte [r8 + rcx], 0
    je .length_ready
    inc rcx
    jmp .find_nul
.length_ready:
    cmp r10, rcx
    jb .uname_small
    mov rsi, r8
    mov rdi, r9
    mov rdx, rcx
    rep movsb
    mov rax, rdx
    add rsp, 392
    ret

.uname_fail:
    add rsp, 392
    ret

.uname_small:
    mov rax, -2
    add rsp, 392
    ret

.uname_bad:
    mov rax, -2
    ret

; os_read_environ(buffer: *u8, capacity: i64) -> i64
; Reads /proc/self/environ, which contains NUL-separated NAME=VALUE entries.
os_read_environ:
    push r12
    push r13
    push r14
    push r15
    mov r12, rdi                ; buffer
    mov r13, rsi                ; capacity
    lea rdi, [rel os_environ_path]
    xor esi, esi                ; O_RDONLY
    xor edx, edx
    mov eax, 2                  ; SYS_open
    syscall
    test rax, rax
    js .environ_done
    mov r15, rax                ; fd
    xor r14d, r14d              ; total bytes read

.read_loop:
    cmp r14, r13
    jae .environ_full
    xor eax, eax                ; SYS_read
    mov edi, r15d
    lea rsi, [r12 + r14]
    mov rdx, r13
    sub rdx, r14
    syscall
    test rax, rax
    js .read_failed
    jz .environ_close
    add r14, rax
    jmp .read_loop

.read_failed:
    cmp rax, -4                 ; EINTR
    je .read_loop
    mov r8, rax
    mov eax, 3                  ; SYS_close
    mov edi, r15d
    syscall
    mov rax, r8
    jmp .environ_done

.environ_close:
    mov eax, 3                  ; SYS_close
    mov edi, r15d
    syscall
    mov rax, r14
    jmp .environ_done

.environ_full:
    mov eax, 3                  ; SYS_close
    mov edi, r15d
    syscall
    mov rax, -2

.environ_done:
    pop r15
    pop r14
    pop r13
    pop r12
    ret

; os_exit(status: i64) -> void
os_exit:
    mov eax, 60                 ; SYS_exit
    syscall
    ud2
