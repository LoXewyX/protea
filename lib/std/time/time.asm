; Protea time utilities for Linux x86-64, NASM syntax.
; System V AMD64 ABI. Uses Linux syscalls directly; no libc dependency.
;
; time_print_utc() -> (i64, error)
;   Writes the current UTC time as HH:MM:SS UTC followed by a newline.
;   Returns bytes written in RAX and null/error pointer in RDX.
;
; time_now_ns() -> (i64, error)
;   Returns CLOCK_MONOTONIC in nanoseconds. Use differences between calls
;   to measure elapsed time; this clock is not calendar time.
;
; time_unix_ns() -> (i64, error)
;   Returns CLOCK_REALTIME as nanoseconds since the Unix epoch (UTC).
;   This is wall-clock time and may jump if the system clock is adjusted.
;
; time_thread_ns() -> (i64, error)
;   Returns CLOCK_THREAD_CPUTIME_ID in nanoseconds. Unlike CLOCK_MONOTONIC,
;   this advances only while the calling thread is actually using the CPU.
;   Useful for microbenchmarks where scheduler preemption should be excluded.
;
; All four functions use Protea's pair-return ABI: RAX=value, RDX=error.

default rel

section .rodata
__protea_time_error: db 116, 105, 109, 101, 58, 32, 99, 108, 111, 99, 107, 47, 119, 114, 105, 116, 101, 32, 115, 121, 115, 116, 101, 109, 32, 99, 97, 108, 108, 32, 102, 97, 105, 108, 101, 100, 0

section .text
extern io_flush
global time_print_utc
global time_now_ns
global time_unix_ns
global time_thread_ns
global time_sleep_ns
global time_sleep_ms
global time_sleep_us
global time_sleep

; ---------------------------------------------------------------------------
; Clock-reading entry points select a Linux clock_gettime clock id in EDI.
; ---------------------------------------------------------------------------
time_now_ns:
    mov edi, 1                   ; CLOCK_MONOTONIC
    jmp __protea_time_get_ns

time_unix_ns:
    xor edi, edi                 ; CLOCK_REALTIME
    jmp __protea_time_get_ns

time_thread_ns:
    mov edi, 3                   ; CLOCK_THREAD_CPUTIME_ID
    jmp __protea_time_get_ns

__protea_time_get_ns:
    sub rsp, 16                  ; struct timespec { i64 sec, i64 nsec }
    mov eax, 228                 ; SYS_clock_gettime
    mov rsi, rsp
    syscall
    test rax, rax
    js .get_ns_failed

    mov r8, [rsp]                ; tv_sec
    imul r8, r8, 1000000000
    add r8, [rsp + 8]            ; tv_nsec
    mov rax, r8
    xor edx, edx                 ; null error
    add rsp, 16
    ret

.get_ns_failed:
    xor eax, eax
    lea rdx, [rel __protea_time_error]
    add rsp, 16
    ret

; ---------------------------------------------------------------------------
; time_print_utc() -> (bytes_written, error)
; Formats CLOCK_REALTIME as HH:MM:SS UTC\n and writes it to stdout.
; ---------------------------------------------------------------------------
time_print_utc:
    push rbp
    mov rbp, rsp
    sub rsp, 32                  ; timespec + 13-byte formatted output
    call io_flush                ; preserve ordering with buffered std::io output
    test rdx, rdx
    jnz .print_flush_failed
    xor edi, edi                 ; CLOCK_REALTIME
    mov eax, 228                 ; SYS_clock_gettime
    mov rsi, rsp
    syscall
    test rax, rax
    js .print_clock_failed

    ; Seconds within the current UTC day.
    mov rax, [rsp]
    xor edx, edx
    mov ecx, 86400
    div rcx
    mov rax, rdx

    ; Hours and seconds remaining within the hour.
    xor edx, edx
    mov ecx, 3600
    div rcx
    mov r8d, eax                 ; hour

    ; Minutes and seconds.
    mov rax, rdx
    xor edx, edx
    mov ecx, 60
    div rcx
    mov r9d, eax                 ; minute
    mov r10d, edx                ; second

    ; HH:MM:SS UTC\n at [rsp + 16], exactly 13 bytes.
    mov eax, r8d
    xor edx, edx
    mov ecx, 10
    div ecx
    add al, '0'
    mov [rsp + 16], al
    add dl, '0'
    mov [rsp + 17], dl
    mov byte [rsp + 18], ':'

    mov eax, r9d
    xor edx, edx
    mov ecx, 10
    div ecx
    add al, '0'
    mov [rsp + 19], al
    add dl, '0'
    mov [rsp + 20], dl
    mov byte [rsp + 21], ':'

    mov eax, r10d
    xor edx, edx
    mov ecx, 10
    div ecx
    add al, '0'
    mov [rsp + 22], al
    add dl, '0'
    mov [rsp + 23], dl
    mov byte [rsp + 24], ' '
    mov byte [rsp + 25], 'U'
    mov byte [rsp + 26], 'T'
    mov byte [rsp + 27], 'C'
    mov byte [rsp + 28], 10

    ; Write all bytes, retrying interrupted syscalls and handling partial writes.
    lea r8, [rsp + 16]           ; current buffer pointer
    mov r9d, 13                  ; bytes remaining
    xor r10d, r10d               ; total bytes written
.print_write_loop:
    test r9, r9
    jz .print_ok
    mov eax, 1                   ; SYS_write
    mov edi, 1                   ; stdout
    mov rsi, r8
    mov rdx, r9
    syscall
    test rax, rax
    jg .print_write_progress
    cmp rax, -4                  ; EINTR: retry
    je .print_write_loop
    jmp .print_write_failed
.print_write_progress:
    add r8, rax
    sub r9, rax
    add r10, rax
    jmp .print_write_loop

.print_ok:
    mov rax, r10
    xor edx, edx
    add rsp, 32
    pop rbp
    ret

.print_write_failed:
    mov rax, r10
    lea rdx, [rel __protea_time_error]
    add rsp, 32
    pop rbp
    ret

.print_clock_failed:
    xor eax, eax
    lea rdx, [rel __protea_time_error]
    add rsp, 32
    pop rbp
    ret

.print_flush_failed:
    xor eax, eax
    ; Preserve RDX from io_flush so the caller receives the original I/O error.
    add rsp, 32
    pop rbp
    ret


; ---------------------------------------------------------------------------
; time_sleep_ns(duration_ns: i64) -> (i64, error)
; time_sleep_ms(duration_ms: i64) -> (i64, error)
; time_sleep_us(duration_us: i64) -> (i64, error)
; time_sleep(duration_seconds: i64) -> (i64, error)
; Sleep using nanosleep(2). Interrupted sleeps are retried with the remaining
; time reported by the kernel. A non-positive duration returns immediately.
; ---------------------------------------------------------------------------
time_sleep_ms:
    imul rdi, rdi, 1000000
    jmp time_sleep_ns

time_sleep_us:
    imul rdi, rdi, 1000
    jmp time_sleep_ns

time_sleep:
    imul rdi, rdi, 1000000000
    jmp time_sleep_ns

time_sleep_ns:
    test rdi, rdi
    jle .sleep_ok

    push rbp
    mov rbp, rsp
    push r12
    sub rsp, 32

    mov r12, rdi
.sleep_loop:
    test r12, r12
    jle .sleep_done

    mov rax, r12
    xor edx, edx
    mov rcx, 1000000000
    div rcx
    mov [rsp], rax
    mov [rsp + 8], rdx

    mov eax, 35                 ; SYS_nanosleep
    lea rdi, [rsp]
    lea rsi, [rsp + 16]
    syscall
    test rax, rax
    jz .sleep_done
    cmp rax, -4                 ; EINTR
    jne .sleep_failed

    mov rax, [rsp + 16]
    imul rax, rax, 1000000000
    add rax, [rsp + 24]
    mov r12, rax
    test r12, r12
    jg .sleep_loop
    jmp .sleep_done

.sleep_done:
    xor eax, eax
    xor edx, edx
    add rsp, 32
    pop r12
    pop rbp
    ret

.sleep_failed:
    xor eax, eax
    lea rdx, [rel __protea_time_error]
    add rsp, 32
    pop r12
    pop rbp
    ret

.sleep_ok:
    xor eax, eax
    xor edx, edx
    ret


section .note.GNU-stack noalloc noexec nowrite progbits
