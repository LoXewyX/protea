; Secure entropy primitives for Protea std::random, NASM syntax.
; System V AMD64 ABI. Uses Linux syscalls directly; no libc dependency.

default rel

section .text
global random_getrandom

; random_getrandom(buffer: *u8, length: i64) -> i64
; Fills the buffer from the kernel CSPRNG (Linux getrandom(2), syscall 318).
; Returns the number of bytes written (which may be shorter than `length`) or a
; negative errno on failure.
random_getrandom:
    xor edx, edx                ; flags: no GRND_NONBLOCK / GRND_RANDOM
    mov eax, 318                ; SYS_getrandom
    syscall
    ret
