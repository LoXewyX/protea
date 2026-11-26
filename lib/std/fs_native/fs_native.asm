; Protea std::fs native primitives for Linux x86-64, NASM syntax.
; System V AMD64 ABI. Uses Linux syscalls directly; no libc dependency.
;
; Path arguments are NUL-terminated byte strings. Every function returns 0 or a
; positive value on success and a negative errno on failure, except
; fs_getdents, which returns a byte count (0 at end of directory).

default rel

section .text
global fs_mkdir
global fs_rmdir
global fs_unlink
global fs_rename
global fs_stat
global fs_open_dir
global fs_getdents
global fs_close
global fs_create
global fs_readlink
global fs_symlink
global fs_chmod
global fs_getcwd
global fs_lstat

; fs_mkdir(path: *i8, mode: i64) -> i64
fs_mkdir:
    mov eax, 83                 ; SYS_mkdir
    syscall
    ret

; fs_rmdir(path: *i8) -> i64
fs_rmdir:
    mov eax, 84                 ; SYS_rmdir
    syscall
    ret

; fs_unlink(path: *i8) -> i64
fs_unlink:
    mov eax, 87                 ; SYS_unlink
    syscall
    ret

; fs_rename(old_path: *i8, new_path: *i8) -> i64
fs_rename:
    mov eax, 82                 ; SYS_rename
    syscall
    ret

; fs_stat(path: *i8, buffer: *i8) -> i64
; buffer must hold at least 144 bytes (struct stat, x86-64).
fs_stat:
    mov rdx, rsi                ; stat buffer
    mov rsi, rdi                ; path
    mov rdi, -100               ; AT_FDCWD
    xor r10d, r10d              ; flags
    mov eax, 262                ; SYS_newfstatat
    syscall
    ret

; fs_open_dir(path: *i8) -> i64
fs_open_dir:
    mov esi, 0x10000            ; O_RDONLY | O_DIRECTORY
    xor edx, edx
    mov eax, 2                  ; SYS_open
    syscall
    ret

; fs_create(path: *i8) -> i64
fs_create:
    mov esi, 577                ; O_WRONLY | O_CREAT | O_TRUNC
    mov edx, 420                ; 0644
    mov eax, 2                  ; SYS_open
    syscall
    test rax, rax
    js .create_done
    mov rdi, rax
    mov eax, 3                  ; SYS_close
    syscall
.create_done:
    ret

; fs_getdents(fd: i64, buffer: *i8, capacity: i64) -> i64
fs_getdents:
    mov eax, 217                ; SYS_getdents64
    syscall
    ret

; fs_close(fd: i64) -> i64
fs_close:
    mov eax, 3                  ; SYS_close
    syscall
    ret

; fs_readlink(path: *i8, buffer: *i8, capacity: i64) -> i64
fs_readlink:
    mov eax, 89                 ; SYS_readlink
    syscall
    ret

; fs_symlink(target: *i8, link_path: *i8) -> i64
fs_symlink:
    mov eax, 88                 ; SYS_symlink
    syscall
    ret

; fs_chmod(path: *i8, mode: i64) -> i64
fs_chmod:
    mov rdx, rsi                ; mode
    mov rsi, rdi                ; path
    mov rdi, -100               ; AT_FDCWD
    xor r10d, r10d              ; flags
    mov eax, 268                ; SYS_fchmodat
    syscall
    ret

; fs_getcwd(buffer: *i8, capacity: i64) -> i64
fs_getcwd:
    mov eax, 79                 ; SYS_getcwd
    syscall
    ret

; fs_lstat(path: *i8, buffer: *i8) -> i64
fs_lstat:
    mov rdx, rsi                ; stat buffer
    mov rsi, rdi                ; path
    mov rdi, -100               ; AT_FDCWD
    mov r10d, 256               ; AT_SYMLINK_NOFOLLOW
    mov eax, 262                ; SYS_newfstatat
    syscall
    ret
