; Protea std::io for Linux x86-64, NASM syntax.
; System V AMD64 ABI. Output is buffered in a 4 KiB static buffer and flushed
; at process exit or explicitly through io::flush(). No libc or heap allocation.
; Fallible io::write_* calls return byte count in RAX and error in RDX.

default rel

extern __protea_f16_to_f32

section .rodata
newline_byte: db 10
__protea_true_text: db "true"
__protea_false_text: db "false"
__protea_nan_text: db "NaN"
__protea_inf_text: db "inf"
__protea_neginf_text: db "-inf"
array_open: db '['
array_close: db ']'
array_separator: db ',', ' '
io_write_error: db 119, 114, 105, 116, 101, 58, 32, 115, 121, 115, 116, 101, 109, 32, 99, 97, 108, 108, 32, 102, 97, 105, 108, 101, 100, 0
io_file_error: db "io: file operation failed", 0

section .bss
alignb 16
__protea_io_buffer: resb 4096
__protea_io_buffer_len: resq 1

section .text
global io_write_str
global io_write_i64
global io_write_char
global io_write_newline
global io_flush
global __protea_io_legacy_print_i64
global __protea_io_print_i64
global __protea_io_print_u64
global __protea_io_print_bool
global __protea_io_print_char
global __protea_io_print_str
global __protea_io_print_f16
global __protea_io_print_f32
global __protea_io_print_f64
global __protea_io_print_error
global __protea_io_print_i64_array
global __protea_io_print_str_array
global io_write_stderr_error
global io_write_stderr_str
global io_write_file
global io_write_file_bytes
global io_append_file
global __protea_io_print_i8_array

; Typed formatters used exclusively by std::io::print and std::io::println.
; They append to the shared buffer; they never issue a write syscall directly.
; Compatibility wrapper for the old `use "stdlib/std/io.asm" { fn print_i64(...); }`
; spelling.  The old helper printed one line; keep that behavior without
; restoring the removed global `print_i64` symbol.
__protea_io_legacy_print_i64:
    call __protea_io_print_i64
    jmp io_write_newline

__protea_io_print_i64:
    jmp io_write_i64

; Unsigned u64 decimal formatter. Unlike io_write_i64, this preserves the
; full range through UINT64_MAX.
__protea_io_print_u64:
    push rbp
    mov rbp, rsp
    sub rsp, 64
    lea rsi, [rbp - 1]
    mov rax, rdi
    ; Divide by ten with the reciprocal constant instead of `div`: one 64-bit
    ; divide is 20-40 cycles per digit and dominated the conversion. `mul` plus
    ; the shift is the exact unsigned quotient for every 64-bit input.
    mov r9, 0xCCCCCCCCCCCCCCCD
.print_u64_convert:
    mov r10, rax
    mul r9
    shr rdx, 3
    lea rcx, [rdx + rdx * 4]
    add rcx, rcx
    sub r10, rcx
    add r10b, '0'
    mov byte [rsi], r10b
    dec rsi
    mov rax, rdx
    test rax, rax
    jnz .print_u64_convert
    lea rdi, [rsi + 1]
    lea rsi, [rbp - 1]
    sub rsi, rdi
    inc rsi
    call io_write_str
    leave
    ret

__protea_io_print_bool:
    test rdi, rdi
    jz .print_bool_false
    lea rdi, [rel __protea_true_text]
    mov esi, 4
    jmp io_write_str
.print_bool_false:
    lea rdi, [rel __protea_false_text]
    mov esi, 5
    jmp io_write_str

__protea_io_print_char:
    jmp io_write_char

; Float formatters. Protea passes f16/f32/f64 as raw bit patterns in RDI.
__protea_io_print_f16:
    sub rsp, 8
    mov eax, edi
    call __protea_f16_to_f32
    add rsp, 8
    mov edi, eax
    jmp __protea_io_print_f32

__protea_io_print_f32:
    mov edi, edi
    movd xmm0, edi
    cvtss2sd xmm0, xmm0
    movq rdi, xmm0
    jmp __protea_io_print_f64

__protea_io_print_f64:
    push rbp
    mov rbp, rsp
    sub rsp, 384                  ; 64 bytes of scalars + 320 decimal digits
    mov r10, rdi                  ; raw bits
    mov r8, rdi
    shr r8, 63                    ; sign
    ; exponent
    mov rax, rdi
    shr rax, 52
    and rax, 0x7FF
    cmp rax, 0x7FF
    je .f64_special
    ; zero?
    mov rax, r10
    mov r9, 0x7FFFFFFFFFFFFFFF
    and rax, r9
    test rax, rax
    jnz .f64_normal
    ; zero
    xor edi, edi
    call io_write_i64
    jmp .f64_done
.f64_special:
    mov rax, r10
    mov r9, 0xFFFFFFFFFFFFF
    and rax, r9
    test rax, rax
    jnz .f64_nan
    test r8, r8
    jnz .f64_neginf
    lea rdi, [rel __protea_inf_text]
    mov esi, 3
    call io_write_str
    jmp .f64_done
.f64_neginf:
    lea rdi, [rel __protea_neginf_text]
    mov esi, 4
    call io_write_str
    jmp .f64_done
.f64_nan:
    lea rdi, [rel __protea_nan_text]
    mov esi, 3
    call io_write_str
    jmp .f64_done
.f64_normal:
    ; abs value in xmm1
    mov rax, r10
    mov r9, 0x7FFFFFFFFFFFFFFF
    and rax, r9
    movq xmm1, rax
    ; |x| >= 2^63 does not fit an i64; expand it into decimal digits instead.
    mov rax, 0x43E0000000000000
    movq xmm4, rax
    comisd xmm1, xmm4
    jae .f64_big
    ; integer part (truncated)
    cvttsd2si rcx, xmm1
    mov qword [rbp - 16], rcx     ; save integer part (io_write_char clobbers rcx)
    ; if |x| >= 2^53, fractional precision is exhausted: print integer only
    mov rax, 0x4340000000000000
    movq xmm4, rax
    comisd xmm1, xmm4
    jae .f64_skip_frac
    ; fractional
    mov rax, rcx
    cvtsi2sd xmm2, rax
    subsd xmm1, xmm2
    ; scale by 1e15
    mov rax, 1000000000000000
    cvtsi2sd xmm3, rax
    mulsd xmm1, xmm3
    cvttsd2si rax, xmm1
    mov qword [rbp - 8], rax
    jmp .f64_after_frac
.f64_skip_frac:
    mov qword [rbp - 8], 0
.f64_after_frac:
    ; sign
    test r8, r8
    jz .f64_no_sign
    mov rdi, '-'
    call io_write_char
.f64_no_sign:
    mov rdi, qword [rbp - 16]
    call io_write_i64
    mov rax, qword [rbp - 8]
    test rax, rax
    jz .f64_done
    mov rdi, '.'
    call io_write_char
    ; format frac_scaled (rax) as 15 digits, trim trailing zeros
    mov rax, qword [rbp - 8]
    lea rsi, [rbp - 17]
    mov rcx, 15
.f64_frac_loop:
    test rcx, rcx
    jz .f64_frac_done
    xor edx, edx
    mov r9, 10
    div r9
    add dl, '0'
    dec rsi
    mov byte [rsi], dl
    dec rcx
    jmp .f64_frac_loop
.f64_frac_done:
    ; trim trailing zeros
    mov rcx, 15
    lea rdi, [rbp - 17]
.f64_trim:
    test rcx, rcx
    jz .f64_trim_done
    cmp byte [rdi - 1], '0'
    jne .f64_trim_done
    dec rcx
    dec rdi
    jmp .f64_trim
.f64_trim_done:
    test rcx, rcx
    jz .f64_done
    lea rdi, [rbp - 32]
    mov rsi, rcx
    call io_write_str
.f64_done:
    leave
    ret

; Magnitudes at or above 2^63 are integers whose value is `M << shift` for a
; 53-bit significand M. The digits are built on the stack in little-endian
; order (320 bytes cover the 309 digits of the largest finite double) by
; doubling them `shift` times, then printed most-significant first. This is
; the same full expansion Rust's Display prints for large floats.
.f64_big:
    test r8, r8
    jz .f64_big_init
    mov rdi, '-'
    call io_write_char
.f64_big_init:
    mov rax, r10
    mov r9, 0xFFFFFFFFFFFFF
    and rax, r9
    mov rdx, 0x10000000000000
    or rax, rdx                   ; significand M (53 bits)
    mov rsi, rax
    mov r11, r10
    shr r11, 52
    and r11, 0x7FF
    sub r11, 1075                 ; shift = unbiased exponent - 52
    lea rdi, [rbp - 384]
    mov qword [rbp - 48], rdi     ; digit buffer base (io_write_char uses RDI)
    xor ecx, ecx
.f64_big_digits:
    mov rax, rsi
    xor edx, edx
    mov r8, 10
    div r8
    mov byte [rdi + rcx], dl      ; numeric digit, '0' added when printing
    inc rcx
    mov rsi, rax
    test rsi, rsi
    jnz .f64_big_digits
.f64_big_shift:
    test r11, r11
    jz .f64_big_print
    xor r8, r8                    ; digit index
    xor r9d, r9d                  ; carry
.f64_big_mul:
    cmp r8, rcx
    jge .f64_big_carry
    movzx eax, byte [rdi + r8]
    shl eax, 1
    add eax, r9d
    xor r9d, r9d
    cmp eax, 10
    jb .f64_big_store
    sub eax, 10
    mov r9d, 1
.f64_big_store:
    mov byte [rdi + r8], al
    inc r8
    jmp .f64_big_mul
.f64_big_carry:
    test r9d, r9d
    jz .f64_big_next
    mov byte [rdi + rcx], 1
    inc rcx
.f64_big_next:
    dec r11
    jnz .f64_big_shift
.f64_big_print:
    sub rcx, 1
    js .f64_done
.f64_big_char:
    mov qword [rbp - 40], rcx
    mov rsi, qword [rbp - 48]
    movzx edi, byte [rsi + rcx]
    add edi, '0'
    call io_write_char
    mov rcx, qword [rbp - 40]
    sub rcx, 1
    jns .f64_big_char
    jmp .f64_done

__protea_io_print_str:
    jmp io_write_str

; Error values are static NUL-terminated messages. Ordinary print writes them
; to stdout. `io::eprintln` is the separate stderr operation below.
__protea_io_print_error:
    test rdi, rdi
    jz .print_error_empty
    mov r8, rdi
    xor esi, esi
.print_error_length:
    cmp byte [r8 + rsi], 0
    je .print_error_write
    inc rsi
    jmp .print_error_length
.print_error_write:
    mov rdi, r8
    jmp io_write_str
.print_error_empty:
    xor eax, eax
    xor edx, edx
    ret

; ---------------------------------------------------------------------------
; write_str(value: &str) -> (i64, error)
;   RDI = UTF-8 data pointer, RSI = byte length.
;   Returns bytes written in RAX and null/error pointer in RDX.
;   Protea multi-return ABI: first result RAX, second result RDX.
; ---------------------------------------------------------------------------
; Buffered standard output. A single 4 KiB buffer is shared by print and write
; operations. Flush preserves unwritten bytes if a syscall fails.
io_flush:
    push rbp
    mov rbp, rsp
    push r12
    push r13
    push r14
    push r15
    mov r12, qword [rel __protea_io_buffer_len]
    lea r13, [rel __protea_io_buffer]
    xor r14d, r14d
.io_flush_loop:
    test r12, r12
    jz .io_flush_ok
    mov eax, 1                   ; SYS_write
    mov edi, 1                   ; stdout
    mov rsi, r13
    mov rdx, r12
    syscall
    test rax, rax
    jg .io_flush_progress
    cmp rax, -4                  ; EINTR
    je .io_flush_loop
    jmp .io_flush_failed
.io_flush_progress:
    add r13, rax
    sub r12, rax
    add r14, rax
    jmp .io_flush_loop
.io_flush_ok:
    mov qword [rel __protea_io_buffer_len], 0
    mov rax, r14
    xor edx, edx
    jmp .io_flush_done
.io_flush_failed:
    ; Compact bytes not yet written to the beginning of the buffer.
    lea rdi, [rel __protea_io_buffer]
    mov rsi, r13
    mov rcx, r12
    rep movsb
    mov qword [rel __protea_io_buffer_len], r12
    mov rax, r14
    lea rdx, [rel io_write_error]
.io_flush_done:
    pop r15
    pop r14
    pop r13
    pop r12
    pop rbp
    ret

; write_str(value: &str) -> (i64, error). Data is queued and flushed only when
; the fixed buffer fills. The accepted byte count is returned in RAX.
io_write_str:
    push rbp
    mov rbp, rsp
    push r12
    push r13
    push r14
    push r15
    mov r12, rdi                 ; next source byte
    mov r13, rsi                 ; source bytes remaining
    xor r14d, r14d               ; bytes accepted into buffer
.io_write_str_loop:
    test r13, r13
    jz .io_write_str_ok
    mov rax, 4096
    sub rax, qword [rel __protea_io_buffer_len]
    test rax, rax
    jnz .io_write_str_copy
    call io_flush
    test rdx, rdx
    jnz .io_write_str_failed
    jmp .io_write_str_loop
.io_write_str_copy:
    mov r15, r13
    cmp r15, rax
    cmova r15, rax
    lea rdi, [rel __protea_io_buffer]
    mov rcx, qword [rel __protea_io_buffer_len]
    add rdi, rcx
    mov rsi, r12
    mov rcx, r15
    rep movsb
    add qword [rel __protea_io_buffer_len], r15
    add r12, r15
    sub r13, r15
    add r14, r15
    cmp qword [rel __protea_io_buffer_len], 4096
    jne .io_write_str_loop
    call io_flush
    test rdx, rdx
    jnz .io_write_str_failed
    jmp .io_write_str_loop
.io_write_str_ok:
    mov rax, r14
    xor edx, edx
    jmp .io_write_str_done
.io_write_str_failed:
    mov rax, r14
.io_write_str_done:
    pop r15
    pop r14
    pop r13
    pop r12
    pop rbp
    ret

; ---------------------------------------------------------------------------
; write_newline() -> (i64, error)
; Tail-call io_write_str so the pair is returned unchanged in RAX/RDX.
; ---------------------------------------------------------------------------
io_write_newline:
    lea rdi, [rel newline_byte]
    mov esi, 1
    jmp io_write_str

; ---------------------------------------------------------------------------
; write_i64(value: i64) -> (i64, error)
; Writes signed decimal digits without a trailing newline.
; ---------------------------------------------------------------------------
io_write_i64:
    push rbp
    mov rbp, rsp
    sub rsp, 64
    lea rsi, [rbp - 1]
    mov rax, rdi
    xor r8d, r8d
    test rax, rax
    jns .write_i64_digits
    mov r8b, 1
    neg rax                       ; unsigned magnitude, including INT64_MIN
.write_i64_digits:
    ; Same reciprocal-division conversion as __protea_io_print_u64.
    mov r9, 0xCCCCCCCCCCCCCCCD
.write_i64_convert:
    mov r10, rax
    mul r9
    shr rdx, 3
    lea rcx, [rdx + rdx * 4]
    add rcx, rcx
    sub r10, rcx
    add r10b, '0'
    mov byte [rsi], r10b
    dec rsi
    mov rax, rdx
    test rax, rax
    jnz .write_i64_convert
    test r8b, r8b
    jz .write_i64_ready
    mov byte [rsi], '-'
    dec rsi
.write_i64_ready:
    lea rdi, [rsi + 1]
    lea rsi, [rbp - 1]
    sub rsi, rdi
    inc rsi
    call io_write_str
    leave
    ret

; ---------------------------------------------------------------------------
; write_char(value: char) -> (i64, error)
; UTF-8 encode one Unicode scalar (invalid values become U+FFFD), then write.
; ---------------------------------------------------------------------------
io_write_char:
    push rbp
    mov rbp, rsp
    sub rsp, 16
    mov eax, edi
    cmp eax, 0x10FFFF
    ja .write_char_replacement
    cmp eax, 0xD800
    jb .write_char_valid
    cmp eax, 0xDFFF
    jbe .write_char_replacement
.write_char_valid:
    cmp eax, 0x7F
    ja .write_char_two
    mov byte [rbp - 4], al
    mov esi, 1
    jmp .write_char_send
.write_char_two:
    cmp eax, 0x7FF
    ja .write_char_three
    mov ecx, eax
    shr eax, 6
    or al, 0xC0
    mov byte [rbp - 4], al
    mov eax, ecx
    and al, 0x3F
    or al, 0x80
    mov byte [rbp - 3], al
    mov esi, 2
    jmp .write_char_send
.write_char_three:
    cmp eax, 0xFFFF
    ja .write_char_four
    mov ecx, eax
    shr eax, 12
    or al, 0xE0
    mov byte [rbp - 4], al
    mov eax, ecx
    shr eax, 6
    and al, 0x3F
    or al, 0x80
    mov byte [rbp - 3], al
    mov eax, ecx
    and al, 0x3F
    or al, 0x80
    mov byte [rbp - 2], al
    mov esi, 3
    jmp .write_char_send
.write_char_four:
    mov ecx, eax
    shr eax, 18
    or al, 0xF0
    mov byte [rbp - 4], al
    mov eax, ecx
    shr eax, 12
    and al, 0x3F
    or al, 0x80
    mov byte [rbp - 3], al
    mov eax, ecx
    shr eax, 6
    and al, 0x3F
    or al, 0x80
    mov byte [rbp - 2], al
    mov eax, ecx
    and al, 0x3F
    or al, 0x80
    mov byte [rbp - 1], al
    mov esi, 4
    jmp .write_char_send
.write_char_replacement:
    mov byte [rbp - 4], 0xEF
    mov byte [rbp - 3], 0xBF
    mov byte [rbp - 2], 0xBD
    mov esi, 3
.write_char_send:
    lea rdi, [rbp - 4]
    call io_write_str
    leave
    ret

; ---------------------------------------------------------------------------
; print_error(value: error)
;   RDI = pointer to a static, NUL-terminated UTF-8 error message.
;   Writes to stderr (fd 2), followed by newline. A null error is a no-op.
;   Protea's `error("...")` values point into .rodata, so no heap is used.
; ---------------------------------------------------------------------------
io_write_stderr_error:
    push rbp
    mov rbp, rsp
    sub rsp, 16
    mov qword [rbp - 8], rdi
    call io_flush                ; preserve ordering with buffered stdout
    mov r8, qword [rbp - 8]
    test r8, r8
    jz .error_done
    xor r9d, r9d
.error_length:
    cmp byte [r8 + r9], 0
    je .error_write
    inc r9
    jmp .error_length
.error_write:
    test r9, r9
    jz .error_done
.error_write_loop:
    mov eax, 1                   ; SYS_write
    mov edi, 2                   ; stderr
    mov rsi, r8
    mov rdx, r9
    syscall
    test rax, rax
    jg .error_write_progress
    cmp rax, -4                  ; retry interrupted stderr writes
    je .error_write_loop
    jmp .error_done
.error_write_progress:
    add r8, rax
    sub r9, rax
    jnz .error_write_loop
    mov eax, 1                   ; newline to stderr
    mov edi, 2
    lea rsi, [rel newline_byte]
    mov edx, 1
.error_newline_retry:
    syscall
    cmp rax, -4                  ; retry interrupted newline write
    je .error_newline_retry
.error_done:
    leave
    ret


; ---------------------------------------------------------------------------
; write_stderr_str(value: &str)
;   RDI = UTF-8 data pointer, RSI = byte length.
;   Writes the slice to stderr, followed by a newline. Flush is handled by
;   the caller. Retries interrupted/partial writes.
; ---------------------------------------------------------------------------
io_write_stderr_str:
    push rbp
    mov rbp, rsp
    push r12
    push r13
    mov r12, rdi
    mov r13, rsi
.write_loop:
    test r13, r13
    jz .write_newline
    mov eax, 1                   ; SYS_write
    mov edi, 2                   ; stderr
    mov rsi, r12
    mov rdx, r13
    syscall
    test rax, rax
    jg .write_progress
    cmp rax, -4                  ; EINTR
    je .write_loop
    jmp .write_newline
.write_progress:
    add r12, rax
    sub r13, rax
    jnz .write_loop
.write_newline:
    mov eax, 1
    mov edi, 2
    lea rsi, [rel newline_byte]
    mov edx, 1
.newline_retry:
    syscall
    cmp rax, -4
    je .newline_retry
    pop r13
    pop r12
    pop rbp
    ret

; ---------------------------------------------------------------------------
; Array printers. The compiler specializes these calls from the static array
; element type. Inputs: RDI=data pointer, RSI=element count. No runtime type tag
; or per-element dynamic dispatch is needed.
; ---------------------------------------------------------------------------
__protea_io_print_i64_array:
    push rbp
    mov rbp, rsp
    push r12
    push r13
    push r14
    push r15
    mov r12, rdi
    mov r13, rsi
    lea rdi, [rel array_open]
    mov esi, 1
    call io_write_str
    xor r14d, r14d
.i64_array_loop:
    cmp r14, r13
    jae .i64_array_done
    test r14, r14
    jz .i64_array_value
    lea rdi, [rel array_separator]
    mov esi, 2
    call io_write_str
.i64_array_value:
    mov rdi, qword [r12 + r14*8]
    call io_write_i64
    inc r14
    jmp .i64_array_loop
.i64_array_done:
    lea rdi, [rel array_close]
    mov esi, 1
    call io_write_str
    pop r15
    pop r14
    pop r13
    pop r12
    pop rbp
    ret

__protea_io_print_str_array:
    push rbp
    mov rbp, rsp
    push r12
    push r13
    push r14
    push r15
    mov r12, rdi
    mov r13, rsi
    lea rdi, [rel array_open]
    mov esi, 1
    call io_write_str
    xor r14d, r14d
.str_array_loop:
    cmp r14, r13
    jae .str_array_done
    test r14, r14
    jz .str_array_value
    lea rdi, [rel array_separator]
    mov esi, 2
    call io_write_str
.str_array_value:
    mov r15, r14
    shl r15, 4
    mov rdi, qword [r12 + r15]
    mov rsi, qword [r12 + r15 + 8]
    call io_write_str
    inc r14
    jmp .str_array_loop
.str_array_done:
    lea rdi, [rel array_close]
    mov esi, 1
    call io_write_str
    pop r15
    pop r14
    pop r13
    pop r12
    pop rbp
    ret

; write_file and append_file accept UTF-8 slices. The bytes variant accepts a
; raw pointer/length so an i8[] builder can be written without copying it.
io_write_file:
    mov r8d, 577                     ; O_WRONLY|O_CREAT|O_TRUNC
    jmp io_file_write_common
io_append_file:
    mov r8d, 1089                    ; O_WRONLY|O_CREAT|O_APPEND
    jmp io_file_write_common
io_write_file_bytes:
    mov r8d, 577                     ; O_WRONLY|O_CREAT|O_TRUNC
    jmp io_file_write_common
io_file_write_common:
    push rbp
    mov rbp, rsp
    push r12
    push r13
    push r14
    push r15
    sub rsp, 4096
    mov r12, rdx                     ; data pointer
    mov r13, rcx                     ; byte count
    xor r15d, r15d                   ; bytes written
    test r13, r13
    js .file_write_error
    test rdi, rdi
    jz .file_write_error
    cmp rsi, 4095
    ja .file_write_error
    test rsi, rsi
    jz .file_write_error
    mov r9, rdi
    mov r10, rsi
    xor ecx, ecx
.file_write_path_check:
    cmp rcx, r10
    jae .file_write_path_ready
    cmp byte [r9 + rcx], 0
    je .file_write_error
    inc rcx
    jmp .file_write_path_check
.file_write_path_ready:
    lea rdi, [rsp]
    mov rsi, r9
    mov rcx, r10
    cld
    rep movsb
    mov byte [rdi], 0
    mov eax, 257                     ; SYS_openat
    mov rdi, -100
    lea rsi, [rsp]
    mov edx, r8d
    mov r10d, 438                    ; 0666, filtered by umask
    syscall
    test rax, rax
    js .file_write_error
    mov r14, rax                     ; file descriptor
.file_write_loop:
    test r13, r13
    jz .file_write_close
    mov eax, 1                       ; SYS_write
    mov rdi, r14
    mov rsi, r12
    mov rdx, r13
    syscall
    test rax, rax
    jg .file_write_progress
    cmp rax, -4
    je .file_write_loop
    jmp .file_write_close_error
.file_write_progress:
    add r12, rax
    sub r13, rax
    add r15, rax
    jmp .file_write_loop
.file_write_close_error:
    mov eax, 3
    mov rdi, r14
    syscall
    jmp .file_write_error
.file_write_close:
    mov eax, 3                       ; SYS_close
    mov rdi, r14
    syscall
    mov rax, r15
    xor edx, edx
    jmp .file_write_return
.file_write_error:
    mov rax, r15
    lea rdx, [rel io_file_error]
.file_write_return:
    add rsp, 4096
    pop r15
    pop r14
    pop r13
    pop r12
    pop rbp
    ret

; i8[] display is byte output, not numeric array notation.
__protea_io_print_i8_array:
    jmp io_write_str

section .note.GNU-stack noalloc noexec nowrite progbits
