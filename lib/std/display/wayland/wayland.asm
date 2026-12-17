; Wayland wire helpers for Protea std::display::wayland, NASM syntax.
; System V AMD64 ABI. Uses Linux syscalls directly; no libc dependency.

default rel

section .rodata
shm_name: db "protea-wayland", 0

section .text
global wl_create_shm_fd
global wl_pwrite
global wl_send_fd
global wl_recv

; wl_create_shm_fd(size: i64) -> i64
; Create an anonymous shared-memory file of `size` bytes and return its fd, or
; a negative errno. memfd_create(2) keeps the file out of the filesystem.
wl_create_shm_fd:
    push rbx
    push r12
    mov rbx, rdi                ; requested size
    lea rdi, [rel shm_name]
    mov esi, 1                  ; MFD_CLOEXEC
    mov eax, 319                ; SYS_memfd_create
    syscall
    test rax, rax
    js .done
    mov r12, rax                ; fd
    mov rdi, rax
    mov rsi, rbx
    mov eax, 77                 ; SYS_ftruncate
    syscall
    test rax, rax
    js .fail
    mov rax, r12
    jmp .done
.fail:
    mov rdi, r12
    mov eax, 3                  ; SYS_close
    syscall
    mov rax, -1
.done:
    pop r12
    pop rbx
    ret

; wl_pwrite(fd: i64, buffer: *u8, length: i64, offset: i64) -> i64
wl_pwrite:
    mov r10, rcx                ; pwrite64 offset argument
    mov eax, 18                 ; SYS_pwrite64
    syscall
    ret

; wl_send_fd(socket: i64, data: *u8, length: i64, fd: i64) -> i64
; sendmsg(2) with one SCM_RIGHTS control message carrying `fd`. Wayland passes
; the shared-memory descriptor to wl_shm.create_pool this way.
wl_send_fd:
    push rbp
    mov rbp, rsp
    sub rsp, 128
    mov r8, rcx                 ; preserve the fd

    ; struct msghdr at [rsp]: name, namelen, iov, iovlen, control, controllen.
    mov qword [rsp + 0], 0
    mov dword [rsp + 8], 0
    lea rax, [rsp + 64]
    mov qword [rsp + 16], rax
    mov qword [rsp + 24], 1
    mov [rsp + 64], rsi         ; iov_base
    mov [rsp + 72], rdx         ; iov_len
    lea rax, [rsp + 80]
    mov qword [rsp + 32], rax
    mov qword [rsp + 40], 24    ; CMSG_SPACE(sizeof(int))
    mov dword [rsp + 48], 0     ; msg_flags

    ; struct cmsghdr followed by the descriptor.
    mov qword [rsp + 80], 20    ; CMSG_LEN(sizeof(int))
    mov dword [rsp + 88], 1     ; SOL_SOCKET
    mov dword [rsp + 92], 1     ; SCM_RIGHTS
    mov dword [rsp + 96], r8d   ; fd

    lea rsi, [rsp]
    xor edx, edx                ; flags
    mov eax, 46                 ; SYS_sendmsg
    syscall
    leave
    ret

; wl_recv(socket: i64, buffer: *u8, length: i64) -> i64
; recvmsg(2) with a control buffer. Wayland attaches file descriptors to some
; messages (wl_keyboard.keymap carries the keymap fd); a plain recv would drop
; them in the socket queue, so receive the control data and close any SCM_RIGHTS
; descriptor we do not use.
wl_recv:
    push rbp
    mov rbp, rsp
    sub rsp, 160

    ; struct msghdr at [rsp]: name, namelen, iov, iovlen, control, controllen.
    mov qword [rsp + 0], 0
    mov dword [rsp + 8], 0
    lea rax, [rsp + 64]
    mov qword [rsp + 16], rax
    mov qword [rsp + 24], 1
    mov [rsp + 64], rsi         ; iov_base
    mov [rsp + 72], rdx         ; iov_len
    lea rax, [rsp + 96]
    mov qword [rsp + 32], rax
    mov qword [rsp + 40], 64    ; control buffer size
    mov dword [rsp + 48], 0     ; msg_flags

    lea rsi, [rsp]
    xor edx, edx                ; flags
    mov eax, 47                 ; SYS_recvmsg
    syscall
    mov r8, rax                 ; preserve bytes received / -errno
    test rax, rax
    js .done

    ; Close the first SCM_RIGHTS descriptor if the kernel delivered one.
    mov rax, [rsp + 32]
    mov rcx, [rsp + 40]         ; updated controllen
    cmp rcx, 24
    jb .done
    mov ecx, [rax + 8]          ; cmsg_level
    cmp ecx, 1                  ; SOL_SOCKET
    jne .done
    mov ecx, [rax + 12]         ; cmsg_type
    cmp ecx, 1                  ; SCM_RIGHTS
    jne .done
    mov edi, [rax + 16]         ; first descriptor
    mov eax, 3                  ; SYS_close
    syscall
.done:
    mov rax, r8
    leave
    ret
