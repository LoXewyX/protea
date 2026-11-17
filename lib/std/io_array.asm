; Buffered stdin and whole-file reads for std::io. Requires std::array.
; Input and file reads use independent 4 KiB staging buffers.

default rel

section .bss
alignb 16
__protea_io_input_buffer: resb 4096
__protea_io_input_pos: resq 1
__protea_io_input_len: resq 1
alignb 16
__protea_io_file_buffer: resb 4096

section .text
global io_read_line
global io_read_all
global io_read_file

extern array_new_i8
extern io_flush
extern array_append_bytes
extern array_free

; Read one UTF-8 byte line from stdin. Newline is consumed but not returned.
; Input is buffered in 4 KiB chunks; all bytes after the newline stay buffered.
; EOF returns the final partial line, or an empty i8[] at EOF.
io_read_line:
    push rbp
    mov rbp, rsp
    push r12
    push r13
    push r14
    push r15
    mov edi, 128
    call array_new_i8
    test rax, rax
    jz .read_line_null
    mov r12, rax
.read_line_next:
    mov r13, qword [rel __protea_io_input_pos]
    mov r15, qword [rel __protea_io_input_len]
    cmp r13, r15
    jb .read_line_scan
    xor eax, eax
    xor edi, edi
    lea rsi, [rel __protea_io_input_buffer]
    mov edx, 4096
    syscall
    test rax, rax
    jg .read_line_refilled
    cmp rax, -4
    je .read_line_next
    test rax, rax
    jz .read_line_done
    jmp .read_line_fail
.read_line_refilled:
    mov qword [rel __protea_io_input_pos], 0
    mov qword [rel __protea_io_input_len], rax
    jmp .read_line_next
.read_line_scan:
    mov r14, r15
    sub r14, r13
    lea rsi, [rel __protea_io_input_buffer]
    add rsi, r13
    mov rdi, rsi
    mov rcx, r14
    mov al, 10
    cld
    repne scasb
    jnz .read_line_no_newline
    sub r14, rcx
    dec r14                         ; omit the newline byte
    mov rax, r15
    sub rax, rcx                    ; consume through the newline
    mov qword [rel __protea_io_input_pos], rax
    mov r15d, 1
    jmp .read_line_append
.read_line_no_newline:
    mov qword [rel __protea_io_input_pos], r15
    xor r15d, r15d
.read_line_append:
    test r14, r14
    jz .read_line_segment_done
    mov rdi, r12
    lea rsi, [rel __protea_io_input_buffer]
    add rsi, r13
    mov rdx, r14
    call array_append_bytes
    test eax, eax
    jz .read_line_fail
.read_line_segment_done:
    test r15d, r15d
    jz .read_line_next
.read_line_done:
    mov rax, r12
    jmp .read_line_return
.read_line_fail:
    mov rdi, r12
    call array_free
.read_line_null:
    xor eax, eax
.read_line_return:
    pop r15
    pop r14
    pop r13
    pop r12
    pop rbp
    ret

; Read stdin through EOF into an owned i8[] in 4 KiB chunks. Any bytes already
; prefetched by read_line are consumed first.
io_read_all:
    push rbp
    mov rbp, rsp
    push r12
    push r13
    push r14
    push r15
    mov edi, 4096
    call array_new_i8
    test rax, rax
    jz .read_all_null
    mov r12, rax
.read_all_next:
    mov r13, qword [rel __protea_io_input_pos]
    mov r14, qword [rel __protea_io_input_len]
    cmp r13, r14
    jae .read_all_syscall
    sub r14, r13
    mov rdi, r12
    lea rsi, [rel __protea_io_input_buffer]
    add rsi, r13
    mov rdx, r14
    mov rax, qword [rel __protea_io_input_len]
    mov qword [rel __protea_io_input_pos], rax
    call array_append_bytes
    test eax, eax
    jz .read_all_fail
    jmp .read_all_next
.read_all_syscall:
    xor eax, eax
    xor edi, edi
    lea rsi, [rel __protea_io_input_buffer]
    mov edx, 4096
    syscall
    test rax, rax
    jg .read_all_refilled
    cmp rax, -4
    je .read_all_syscall
    test rax, rax
    jz .read_all_done
    jmp .read_all_fail
.read_all_refilled:
    mov qword [rel __protea_io_input_pos], 0
    mov qword [rel __protea_io_input_len], rax
    jmp .read_all_next
.read_all_done:
    mov rax, r12
    jmp .read_all_return
.read_all_fail:
    mov rdi, r12
    call array_free
.read_all_null:
    xor eax, eax
.read_all_return:
    pop r15
    pop r14
    pop r13
    pop r12
    pop rbp
    ret

; Read an entire file into an owned i8[]. Null means open/read/allocation error.
; Paths are copied into a temporary NUL-terminated stack buffer (max 4095 bytes).
io_read_file:
    push rbp
    mov rbp, rsp
    push r12
    push r13
    push r14
    push r15
    sub rsp, 4096
    test rdi, rdi
    jz .read_file_fail
    cmp rsi, 4095
    ja .read_file_fail
    test rsi, rsi
    jz .read_file_fail
    mov r8, rdi
    mov r9, rsi
    xor ecx, ecx
.read_file_path_check:
    cmp rcx, r9
    jae .read_file_path_ready
    cmp byte [r8 + rcx], 0
    je .read_file_fail
    inc rcx
    jmp .read_file_path_check
.read_file_path_ready:
    lea rdi, [rsp]
    mov rsi, r8
    mov rcx, r9
    cld
    rep movsb
    mov byte [rdi], 0
    mov eax, 257                    ; SYS_openat
    mov rdi, -100                   ; AT_FDCWD
    lea rsi, [rsp]
    xor edx, edx                    ; O_RDONLY
    xor r10d, r10d
    syscall
    test rax, rax
    js .read_file_fail
    mov r12, rax                    ; file descriptor
    mov edi, 4096
    call array_new_i8
    test rax, rax
    jz .read_file_close_fail
    mov r13, rax                    ; result buffer
.read_file_loop:
    xor eax, eax                    ; SYS_read
    mov rdi, r12
    lea rsi, [rel __protea_io_file_buffer]
    mov edx, 4096
    syscall
    test rax, rax
    jg .read_file_append
    cmp rax, -4
    je .read_file_loop
    test rax, rax
    jz .read_file_done
    jmp .read_file_release
.read_file_append:
    mov r14, rax
    mov rdi, r13
    lea rsi, [rel __protea_io_file_buffer]
    mov rdx, r14
    call array_append_bytes
    test eax, eax
    jnz .read_file_loop
.read_file_release:
    mov rdi, r13
    call array_free
.read_file_close_fail:
    mov eax, 3                      ; SYS_close
    mov rdi, r12
    syscall
.read_file_fail:
    xor eax, eax
    jmp .read_file_return
.read_file_done:
    mov eax, 3
    mov rdi, r12
    syscall
    mov rax, r13
.read_file_return:
    add rsp, 4096
    pop r15
    pop r14
    pop r13
    pop r12
    pop rbp
    ret

section .note.GNU-stack noalloc noexec nowrite progbits


section .bss
alignb 16
__protea_io_copy_buffer: resb 8192

section .rodata
__protea_io_read_exact_eof: db "io: unexpected end of file", 0
__protea_io_copy_error: db "io: read or write failed", 0

section .text

; Read exactly `count` bytes from stdin into `buffer`. Bytes already prefetched
; by read_line are consumed first, so mixing read_line and read_exact does not
; lose input. Returns the bytes read and an "unexpected end of file" error when
; stdin ends before count bytes arrive.
global io_read_exact
io_read_exact:
    push rbp
    mov rbp, rsp
    push rbx
    push r12
    push r13
    push r14
    push r15
    mov r12, rdi                    ; destination buffer
    mov r13, rsi                    ; requested byte count
    xor r14, r14                    ; bytes copied so far
    test r13, r13
    jz .read_exact_ok
.read_exact_prefetch:
    mov rbx, qword [rel __protea_io_input_pos]
    mov r15, qword [rel __protea_io_input_len]
    cmp rbx, r15
    jae .read_exact_syscall
    mov rcx, r15
    sub rcx, rbx                    ; prefetched bytes available
    mov rax, r13
    sub rax, r14                    ; bytes still needed
    cmp rcx, rax
    cmovae rcx, rax
    lea rsi, [rel __protea_io_input_buffer]
    add rsi, rbx
    lea rdi, [r12 + r14]
    add r14, rcx
    add rbx, rcx
    mov qword [rel __protea_io_input_pos], rbx
    cld
    rep movsb
    cmp r14, r13
    jb .read_exact_syscall
    jmp .read_exact_ok
.read_exact_syscall:
    xor eax, eax                    ; SYS_read
    xor edi, edi                    ; stdin
    lea rsi, [r12 + r14]
    mov rdx, r13
    sub rdx, r14
    syscall
    test rax, rax
    jg .read_exact_got
    cmp rax, -4
    je .read_exact_syscall
    test rax, rax
    jz .read_exact_eof
    jmp .read_exact_fail
.read_exact_got:
    add r14, rax
    cmp r14, r13
    jb .read_exact_prefetch
.read_exact_ok:
    mov rax, r14
    xor edx, edx
    jmp .read_exact_return
.read_exact_eof:
    lea rdx, [rel __protea_io_read_exact_eof]
    mov rax, r14
    jmp .read_exact_return
.read_exact_fail:
    lea rdx, [rel __protea_io_copy_error]
    mov rax, r14
.read_exact_return:
    pop r15
    pop r14
    pop r13
    pop r12
    pop rbx
    pop rbp
    ret

; Copy standard input to standard output until EOF in 8 KiB chunks, including
; bytes already prefetched by read_line. Returns the bytes written.
global io_copy
io_copy:
    push rbp
    mov rbp, rsp
    push rbx
    push r12
    push r13
    push r14
    push r15
    call io_flush                   ; keep buffered println output ahead of the copy
    xor r12, r12                    ; total bytes written
    mov r13, qword [rel __protea_io_input_len]
    mov r14, qword [rel __protea_io_input_pos]
    cmp r14, r13
    jae .copy_read
    mov qword [rel __protea_io_input_pos], r13
    lea rbx, [rel __protea_io_input_buffer]
    add rbx, r14
    mov r15, r13
    sub r15, r14                    ; prefetched bytes left
    xor r14, r14
.copy_prefetch_write:
    mov eax, 1                      ; SYS_write
    mov edi, 1                      ; stdout
    lea rsi, [rbx + r14]
    mov rdx, r15
    sub rdx, r14
    syscall
    test rax, rax
    jg .copy_prefetch_ok
    cmp rax, -4
    je .copy_prefetch_write
    jmp .copy_fail
.copy_prefetch_ok:
    add r14, rax
    add r12, rax
    cmp r14, r15
    jb .copy_prefetch_write
.copy_read:
    xor eax, eax                    ; SYS_read
    xor edi, edi
    lea rsi, [rel __protea_io_copy_buffer]
    mov edx, 8192
    syscall
    test rax, rax
    jg .copy_have
    cmp rax, -4
    je .copy_read
    test rax, rax
    jz .copy_done
    jmp .copy_fail
.copy_have:
    mov r13, rax
    xor r14, r14
.copy_write:
    mov eax, 1
    mov edi, 1
    lea rsi, [rel __protea_io_copy_buffer]
    add rsi, r14
    mov rdx, r13
    sub rdx, r14
    syscall
    test rax, rax
    jg .copy_wrote
    cmp rax, -4
    je .copy_write
    jmp .copy_fail
.copy_wrote:
    add r14, rax
    add r12, rax
    cmp r14, r13
    jb .copy_write
    jmp .copy_read
.copy_done:
    mov rax, r12
    xor edx, edx
    jmp .copy_return
.copy_fail:
    lea rdx, [rel __protea_io_copy_error]
    mov rax, r12
.copy_return:
    pop r15
    pop r14
    pop r13
    pop r12
    pop rbx
    pop rbp
    ret
