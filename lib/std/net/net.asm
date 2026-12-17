; Protea TCP networking for Linux x86-64, NASM syntax.
; System V AMD64 ABI. Uses Linux syscalls directly; no libc dependency.
;
; net_listen(port: i64) -> (listener: i64, error)
;   Creates an IPv4 TCP listener bound to 0.0.0.0:port. SO_REUSEADDR and
;   SO_REUSEPORT are enabled, so several server processes can share a port.
; net_accept(listener: i64) -> (connection: i64, error)
;   Blocks until a client connects. Retries EINTR.
; net_recv(connection: i64, buffer: *u8, length: i64) -> (bytes_read, error)
;   Reads up to `length` bytes. A return of 0 means the peer closed the stream.
; net_send(connection: i64, text: &str) -> (bytes_written, error)
;   Writes the whole slice, retrying partial writes and EINTR.
; net_send_bytes(connection: i64, buffer: *u8, length: i64) -> (bytes_written, error)
;   Same write loop for response bytes stored in a plain u8 buffer.
; net_unix_connect(path: &str) -> (socket, error)
;   Connects a SOCK_STREAM AF_UNIX socket to a filesystem path, which is how
;   X11 clients reach the display server at /tmp/.X11-unix/X<display>.
; net_poll_fds(fds: *i64, count: i64, timeout_ms: i64, ready: *u8) -> (i64, error)
;   Waits for readiness on `count` file descriptors. Indices with pending
;   input or hangup are written to `ready` as u8 values, and their count is
;   returned. A negative timeout waits indefinitely. `count` must be 1..256.
; net_set_nodelay(connection: i64) -> bool
;   Disables Nagle's algorithm so small responses are not delayed.
; net_close(connection: i64) -> void
; net_shutdown(connection: i64) -> void
;
; All pair-returning entry points use Protea's pair ABI: RAX = value,
; RDX = error pointer (null on success). Failures return -1 in RAX.

bits 64
default rel

%define SYS_READ       0
%define SYS_WRITE      1
%define SYS_SENDTO     44
%define SYS_CLOSE      3
%define SYS_SOCKET     41
%define SYS_CONNECT    42
%define SYS_ACCEPT     43
%define SYS_BIND       49
%define SYS_LISTEN     50
%define SYS_SHUTDOWN   48
%define SYS_POLL       7
%define SYS_SETSOCKOPT 54
%define POLLIN         1

%define AF_INET        2
%define AF_UNIX        1
%define SOCK_STREAM    1
%define SOL_SOCKET     1
%define SO_REUSEADDR   2
%define SO_REUSEPORT   15
%define IPPROTO_TCP    6
%define TCP_NODELAY    1
%define SHUT_RDWR      2
%define LISTEN_BACKLOG 1024
%define EINTR          -4
%define MSG_NOSIGNAL   0x4000

section .rodata
__protea_net_error: db "net: system call failed", 0

section .text
global net_listen
global net_accept
global net_unix_connect
global net_recv
global net_send
global net_send_bytes
global net_poll_fds
global net_set_nodelay
global net_close
global net_shutdown

; ---------------------------------------------------------------------------
; net_listen(port) -> (listener, error)
; ---------------------------------------------------------------------------
net_listen:
    push rbp
    mov rbp, rsp
    push r12
    push r13
    sub rsp, 32                  ; [rsp] int option value, [rsp+8] sockaddr_in

    test rdi, rdi
    jle .listen_error
    cmp rdi, 65535
    ja .listen_error
    mov r12, rdi

    mov eax, SYS_SOCKET
    mov edi, AF_INET
    mov esi, SOCK_STREAM
    xor edx, edx
    syscall
    test rax, rax
    js .listen_error
    mov r13, rax

    ; Allow immediate rebinding and multi-process (SO_REUSEPORT) listeners.
    mov dword [rsp], 1
    mov rdi, r13
    mov esi, SOL_SOCKET
    mov edx, SO_REUSEADDR
    mov r10, rsp
    mov r8d, 4
    mov eax, SYS_SETSOCKOPT
    syscall

    mov dword [rsp], 1
    mov rdi, r13
    mov esi, SOL_SOCKET
    mov edx, SO_REUSEPORT
    mov r10, rsp
    mov r8d, 4
    mov eax, SYS_SETSOCKOPT
    syscall

    ; struct sockaddr_in { u16 family = AF_INET, u16 port_be, u32 addr = 0, u8[8] }
    mov word [rsp + 8], AF_INET
    mov eax, r12d
    xchg al, ah                  ; host port -> network byte order
    mov [rsp + 10], ax
    mov dword [rsp + 12], 0      ; INADDR_ANY
    mov qword [rsp + 16], 0      ; sin_zero

    mov eax, SYS_BIND
    mov rdi, r13
    lea rsi, [rsp + 8]
    mov edx, 16
    syscall
    test rax, rax
    js .listen_bind_failed

    mov eax, SYS_LISTEN
    mov rdi, r13
    mov esi, LISTEN_BACKLOG
    syscall
    test rax, rax
    js .listen_bind_failed

    mov rax, r13
    xor edx, edx
    jmp .listen_done

.listen_bind_failed:
    mov eax, SYS_CLOSE
    mov rdi, r13
    syscall

.listen_error:
    mov rax, -1
    lea rdx, [rel __protea_net_error]

.listen_done:
    add rsp, 32
    pop r13
    pop r12
    pop rbp
    ret

; ---------------------------------------------------------------------------
; net_accept(listener) -> (connection, error)
; ---------------------------------------------------------------------------
net_accept:
    push rbp
    mov rbp, rsp
    push r12
    mov r12, rdi

    test r12, r12
    js .accept_error

.accept_retry:
    mov eax, SYS_ACCEPT
    mov rdi, r12
    xor esi, esi                 ; no peer address
    xor edx, edx                 ; no peer address length
    syscall
    cmp rax, EINTR
    je .accept_retry
    test rax, rax
    js .accept_error

    xor edx, edx
    jmp .accept_done

.accept_error:
    mov rax, -1
    lea rdx, [rel __protea_net_error]

.accept_done:
    pop r12
    pop rbp
    ret

; ---------------------------------------------------------------------------
; net_unix_connect(path) -> (socket, error)
;   RDI = path pointer, RSI = path length (&str ABI). Paths are limited to
;   107 bytes so the NUL-terminated sockaddr_un fits.
; ---------------------------------------------------------------------------
net_unix_connect:
    push rbp
    mov rbp, rsp
    push r12
    push r13
    push r14
    sub rsp, 128                 ; sockaddr_un: 2-byte family + 108-byte path

    mov r12, rdi                 ; path
    mov r13, rsi                 ; path length
    test r12, r12
    jz .unix_error
    test r13, r13
    jle .unix_error
    cmp r13, 107
    ja .unix_error

    mov eax, SYS_SOCKET
    mov edi, AF_UNIX
    mov esi, SOCK_STREAM
    xor edx, edx
    syscall
    test rax, rax
    js .unix_error
    mov r14, rax                 ; socket

    mov word [rsp], AF_UNIX
    xor ecx, ecx
.unix_copy:
    cmp rcx, r13
    jae .unix_copied
    mov al, byte [r12 + rcx]
    mov byte [rsp + rcx + 2], al
    inc rcx
    jmp .unix_copy
.unix_copied:
    mov byte [rsp + r13 + 2], 0

    mov eax, SYS_CONNECT
    mov rdi, r14
    lea rsi, [rsp]
    lea edx, [r13 + 3]           ; family + path + NUL
    syscall
    test rax, rax
    js .unix_connect_error

    mov rax, r14
    xor edx, edx
    jmp .unix_done

.unix_connect_error:
    mov eax, SYS_CLOSE
    mov rdi, r14
    syscall
.unix_error:
    mov rax, -1
    lea rdx, [rel __protea_net_error]

.unix_done:
    add rsp, 128
    pop r14
    pop r13
    pop r12
    pop rbp
    ret

; ---------------------------------------------------------------------------
; net_recv(connection, buffer, length) -> (bytes_read, error)
; ---------------------------------------------------------------------------
net_recv:
    push rbp
    mov rbp, rsp
    push r12
    push r13

    mov r12, rsi                 ; destination buffer
    mov r13, rdx                 ; byte capacity

    test rdi, rdi
    js .recv_error
    test r13, r13
    jle .recv_error
    test r12, r12
    jz .recv_error

.recv_retry:
    mov eax, SYS_READ
    mov rsi, r12
    mov rdx, r13
    syscall
    cmp rax, EINTR
    je .recv_retry
    test rax, rax
    js .recv_error

    xor edx, edx
    jmp .recv_done

.recv_error:
    mov rax, -1
    lea rdx, [rel __protea_net_error]

.recv_done:
    pop r13
    pop r12
    pop rbp
    ret

; ---------------------------------------------------------------------------
; net_send(connection, text) -> (bytes_written, error)
;   RDI = connection, RSI = text pointer, RDX = text length (&str ABI)
; ---------------------------------------------------------------------------
net_send:
    push rbp
    mov rbp, rsp
    push r12
    push r13
    push r14
    push r15

    mov r12, rdi                 ; connection
    mov r13, rsi                 ; next byte
    mov r14, rdx                 ; total length
    xor r15d, r15d               ; bytes written

    test r12, r12
    js .send_error
    test r14, r14
    js .send_error
    test r13, r13
    jz .send_error

.send_loop:
    cmp r15, r14
    jae .send_ok

    ; sendto with MSG_NOSIGNAL: a peer that closed the socket makes the
    ; call fail with EPIPE instead of delivering SIGPIPE to the process.
    mov eax, SYS_SENDTO
    mov rdi, r12
    lea rsi, [r13 + r15]
    mov rdx, r14
    sub rdx, r15
    mov r10, MSG_NOSIGNAL
    xor r8d, r8d
    xor r9d, r9d
    syscall
    cmp rax, EINTR
    je .send_loop
    test rax, rax
    js .send_error
    jz .send_ok                  ; peer stopped accepting: report progress
    add r15, rax
    jmp .send_loop

.send_ok:
    mov rax, r15
    xor edx, edx
    jmp .send_done

.send_error:
    mov rax, r15
    lea rdx, [rel __protea_net_error]

.send_done:
    pop r15
    pop r14
    pop r13
    pop r12
    pop rbp
    ret

; ---------------------------------------------------------------------------
; net_send_bytes(connection, buffer, length) -> (bytes_written, error)
;   RDI = connection, RSI = buffer pointer, RDX = length. The write loop and
;   the pair return are identical to net_send, so this is a tail call.
; ---------------------------------------------------------------------------
net_send_bytes:
    jmp net_send

; ---------------------------------------------------------------------------
; net_poll_fds(fds, count, timeout_ms, ready) -> (ready_count, error)
;   Builds a pollfd array from the i64 descriptor array at RDI and waits with
;   poll(2). Ready descriptor indices are written to the u8 array at RCX.
; ---------------------------------------------------------------------------
net_poll_fds:
    push rbp
    mov rbp, rsp
    push r12
    push r13
    push r14
    push r15
    sub rsp, 2112                ; 256 pollfd entries of 8 bytes, rounded up

    mov r12, rdi                 ; descriptor array
    mov r13, rsi                 ; descriptor count
    mov r14, rdx                 ; timeout in milliseconds
    mov r15, rcx                 ; ready index output

    test r13, r13
    jle .poll_error
    cmp r13, 256
    ja .poll_error
    test r12, r12
    jz .poll_error
    test r15, r15
    jz .poll_error

    xor ecx, ecx
.poll_fill:
    cmp rcx, r13
    jae .poll_wait
    mov eax, dword [r12 + rcx * 8]   ; low 32 bits are the descriptor
    mov dword [rsp + rcx * 8], eax
    mov word [rsp + rcx * 8 + 4], POLLIN
    mov word [rsp + rcx * 8 + 6], 0
    inc rcx
    jmp .poll_fill

.poll_wait:
    mov eax, SYS_POLL
    mov rdi, rsp
    mov rsi, r13
    mov rdx, r14
    syscall
    cmp rax, EINTR
    je .poll_wait
    test rax, rax
    js .poll_error

    xor r8d, r8d                 ; ready count
    xor ecx, ecx                 ; descriptor index
.poll_collect:
    cmp rcx, r13
    jae .poll_done
    mov dx, word [rsp + rcx * 8 + 6]   ; revents
    test dx, dx
    jz .poll_next
    mov byte [r15 + r8], cl
    inc r8
.poll_next:
    inc rcx
    jmp .poll_collect

.poll_done:
    mov rax, r8
    xor edx, edx
    jmp .poll_exit

.poll_error:
    mov rax, -1
    lea rdx, [rel __protea_net_error]

.poll_exit:
    add rsp, 2112
    pop r15
    pop r14
    pop r13
    pop r12
    pop rbp
    ret

; ---------------------------------------------------------------------------
; net_set_nodelay(connection) -> bool
; ---------------------------------------------------------------------------
net_set_nodelay:
    push rbp
    mov rbp, rsp
    sub rsp, 16

    mov dword [rsp], 1
    mov esi, IPPROTO_TCP
    mov edx, TCP_NODELAY
    mov r10, rsp
    mov r8d, 4
    mov eax, SYS_SETSOCKOPT
    syscall
    test rax, rax
    setz al
    movzx eax, al

    leave
    ret

; ---------------------------------------------------------------------------
; net_close(connection) -> void
; ---------------------------------------------------------------------------
net_close:
    test rdi, rdi
    js .close_done
    mov eax, SYS_CLOSE
    syscall
.close_done:
    xor eax, eax
    ret

; ---------------------------------------------------------------------------
; net_shutdown(connection) -> void
; ---------------------------------------------------------------------------
net_shutdown:
    test rdi, rdi
    js .shutdown_done
    mov eax, SYS_SHUTDOWN
    mov esi, SHUT_RDWR
    syscall
.shutdown_done:
    xor eax, eax
    ret


; ---------------------------------------------------------------------------
; UDP helpers (IPv4)
; ---------------------------------------------------------------------------

%define SOCK_DGRAM     2
%define SYS_SENDTO     44
%define SYS_RECVFROM   45

global net_udp_bind
global net_udp_send
global net_udp_recv

; net_udp_bind(port) -> (socket, error)
net_udp_bind:
    push rbp
    mov rbp, rsp
    push r12
    push r13
    sub rsp, 32

    test rdi, rdi
    jl .udp_bind_error
    cmp rdi, 65535
    ja .udp_bind_error
    mov r12, rdi

    mov eax, SYS_SOCKET
    mov edi, AF_INET
    mov esi, SOCK_DGRAM
    xor edx, edx
    syscall
    test rax, rax
    js .udp_bind_error
    mov r13, rax

    mov word [rsp + 8], AF_INET
    mov eax, r12d
    xchg al, ah
    mov [rsp + 10], ax
    mov dword [rsp + 12], 0
    mov qword [rsp + 16], 0

    mov eax, SYS_BIND
    mov rdi, r13
    lea rsi, [rsp + 8]
    mov edx, 16
    syscall
    test rax, rax
    js .udp_bind_failed

    mov rax, r13
    xor edx, edx
    jmp .udp_bind_done

.udp_bind_failed:
    mov eax, SYS_CLOSE
    mov rdi, r13
    syscall

.udp_bind_error:
    mov rax, -1
    lea rdx, [rel __protea_net_error]

.udp_bind_done:
    add rsp, 32
    pop r13
    pop r12
    pop rbp
    ret

; net_udp_send(socket, ip, port, text_ptr, text_len) -> (bytes, error)
; ip is a 32-bit IPv4 address in host byte order.
net_udp_send:
    push rbp
    mov rbp, rsp
    push r12
    push r13
    push r14
    push r15
    sub rsp, 32

    mov r12, rdi                 ; socket
    mov r13, rsi                 ; ip
    mov r14, rdx                 ; port
    mov r15, rcx                 ; text ptr
    mov qword [rsp], r8          ; text len

    mov word [rsp + 8], AF_INET
    mov eax, r14d
    xchg al, ah
    mov [rsp + 10], ax
    mov eax, r13d
    bswap eax
    mov [rsp + 12], eax
    mov qword [rsp + 16], 0

    mov eax, SYS_SENDTO
    mov rdi, r12
    mov rsi, r15
    mov rdx, qword [rsp]         ; length
    xor r10d, r10d
    lea r8, [rsp + 8]
    mov r9d, 16
    syscall
    test rax, rax
    js .udp_send_error

    xor edx, edx
    jmp .udp_send_done

.udp_send_error:
    mov rax, -1
    lea rdx, [rel __protea_net_error]

.udp_send_done:
    add rsp, 32
    pop r15
    pop r14
    pop r13
    pop r12
    pop rbp
    ret

; net_udp_recv(socket, buffer, length) -> (bytes, error)
net_udp_recv:
    push rbp
    mov rbp, rsp

    mov rax, SYS_RECVFROM
    xor r10d, r10d
    xor r8d, r8d
    xor r9d, r9d
    syscall
    test rax, rax
    js .udp_recv_error

    xor edx, edx
    jmp .udp_recv_done

.udp_recv_error:
    mov rax, -1
    lea rdx, [rel __protea_net_error]

.udp_recv_done:
    pop rbp
    ret



; ---------------------------------------------------------------------------
; UDP helpers (IPv6)
; ---------------------------------------------------------------------------

%define AF_INET6       10

global net_udp6_bind
global net_udp6_send
global net_udp6_recv

; net_udp6_bind(port) -> (socket, error)
net_udp6_bind:
    push rbp
    mov rbp, rsp
    push r12
    push r13
    sub rsp, 48

    test rdi, rdi
    jl .u6_bind_error
    cmp rdi, 65535
    ja .u6_bind_error
    mov r12, rdi

    mov eax, SYS_SOCKET
    mov edi, AF_INET6
    mov esi, SOCK_DGRAM
    xor edx, edx
    syscall
    test rax, rax
    js .u6_bind_error
    mov r13, rax

    ; sockaddr_in6 at rsp
    mov word [rsp], AF_INET6
    mov eax, r12d
    xchg al, ah
    mov [rsp + 2], ax
    mov dword [rsp + 4], 0          ; flowinfo
    mov qword [rsp + 8], 0
    mov qword [rsp + 16], 0        ; addr (::)
    mov dword [rsp + 24], 0        ; scope_id

    mov eax, SYS_BIND
    mov rdi, r13
    mov rsi, rsp
    mov edx, 28
    syscall
    test rax, rax
    js .u6_bind_failed

    mov rax, r13
    xor edx, edx
    jmp .u6_bind_done

.u6_bind_failed:
    mov eax, SYS_CLOSE
    mov rdi, r13
    syscall

.u6_bind_error:
    mov rax, -1
    lea rdx, [rel __protea_net_error]

.u6_bind_done:
    add rsp, 48
    pop r13
    pop r12
    pop rbp
    ret

; net_udp6_send(socket, ip_ptr, port, text_ptr, text_len) -> (bytes, error)
; ip_ptr points to 16 bytes of IPv6 address in network byte order.
net_udp6_send:
    push rbp
    mov rbp, rsp
    push r12
    push r13
    push r14
    push r15
    sub rsp, 64

    mov r12, rdi                 ; socket
    mov r13, rsi                 ; ip_ptr
    mov r14, rdx                 ; port
    mov r15, rcx                 ; text ptr
    mov qword [rsp + 32], r8     ; text len

    ; build sockaddr_in6 at rsp
    mov word [rsp], AF_INET6
    mov eax, r14d
    xchg al, ah
    mov [rsp + 2], ax
    mov dword [rsp + 4], 0
    ; copy 16 bytes ip from r13 to rsp+8
    mov rsi, r13
    lea rdi, [rsp + 8]
    mov ecx, 16
    rep movsb
    mov dword [rsp + 24], 0

    mov eax, SYS_SENDTO
    mov rdi, r12
    mov rsi, r15
    mov rdx, qword [rsp + 32]
    xor r10d, r10d
    mov r8, rsp                  ; dest addr
    mov r9d, 28
    syscall
    test rax, rax
    js .u6_send_error

    xor edx, edx
    jmp .u6_send_done

.u6_send_error:
    mov rax, -1
    lea rdx, [rel __protea_net_error]

.u6_send_done:
    add rsp, 64
    pop r15
    pop r14
    pop r13
    pop r12
    pop rbp
    ret

; net_udp6_recv(socket, buffer, length) -> (bytes, error)
net_udp6_recv:
    push rbp
    mov rbp, rsp

    mov rax, SYS_RECVFROM
    xor r10d, r10d
    xor r8d, r8d
    xor r9d, r9d
    syscall
    test rax, rax
    js .u6_recv_error

    xor edx, edx
    jmp .u6_recv_done

.u6_recv_error:
    mov rax, -1
    lea rdx, [rel __protea_net_error]

.u6_recv_done:
    pop rbp
    ret
