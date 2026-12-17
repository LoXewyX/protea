; Fast, allocation-free PutImage for std::display::x11.
;
; x11_put_image_bands(socket, window_id, gc, depth, params, pixels) -> bytes
;   params[0] = width, params[1] = height. Pixels are 0x00RRGGBB words.
;   Uploads the image in horizontal bands that fit one X request and writes
;   each request from one static buffer, so presenting a frame does not
;   allocate from the bump-backed dynamic-array pool. Returns the number of
;   request bytes written, or -1 when the parameters are invalid or a write
;   fails.

default rel

%define SYS_WRITE 1
%define OP_PUT_IMAGE 72
%define ZPIXMAP 2
%define MAX_REQUEST_PIXELS 65529
%define IMAGE_BUFFER_SIZE 262144

; Stack frame after the pushes: rbp-8 rbx, -16 r12, -24 r13, -32 r14,
; -40 r15. Locals live below them.
%define L_PARAMS     -48
%define L_PIXELS     -56
%define L_WIDTH      -64
%define L_HEIGHT     -72
%define L_BAND       -80
%define L_TOP        -88
%define L_TOTAL      -96
%define L_REQUEST    -104
%define L_ROWS       -112

section .bss
alignb 16
x11_image_buffer: resb IMAGE_BUFFER_SIZE

section .text
global x11_put_image_bands

; rdi = socket, rsi = window id, rdx = gc, rcx = depth,
; r8 = *i64 params, r9 = *u32 pixels
x11_put_image_bands:
    push rbp
    mov rbp, rsp
    push rbx
    push r12
    push r13
    push r14
    push r15
    sub rsp, 80

    mov r12, rdi                 ; socket
    mov r13, rsi                 ; window id
    mov r14, rdx                 ; gc
    mov r15, rcx                 ; depth
    mov [rbp + L_PARAMS], r8
    mov [rbp + L_PIXELS], r9

    test r8, r8
    jz .image_fail
    test r9, r9
    jz .image_fail

    mov rax, qword [r8]
    mov [rbp + L_WIDTH], rax
    mov rcx, qword [r8 + 8]
    mov [rbp + L_HEIGHT], rcx
    test rax, rax
    jle .image_fail
    test rcx, rcx
    jle .image_fail
    cmp rax, MAX_REQUEST_PIXELS
    ja .image_fail

    ; band_height = min(max_pixels / width, height), at least one row.
    xor edx, edx
    mov rax, MAX_REQUEST_PIXELS
    div qword [rbp + L_WIDTH]
    test rax, rax
    jnz .have_band
    mov eax, 1
.have_band:
    cmp rax, qword [rbp + L_HEIGHT]
    jbe .band_ready
    mov rax, qword [rbp + L_HEIGHT]
.band_ready:
    mov [rbp + L_BAND], rax
    mov qword [rbp + L_TOP], 0
    mov qword [rbp + L_TOTAL], 0

.band_loop:
    mov rax, [rbp + L_TOP]
    cmp rax, [rbp + L_HEIGHT]
    jae .image_done

    mov rcx, [rbp + L_HEIGHT]
    sub rcx, rax                 ; rows = height - top
    cmp rcx, [rbp + L_BAND]
    jbe .rows_ready
    mov rcx, [rbp + L_BAND]
.rows_ready:
    mov [rbp + L_ROWS], rcx

    ; Request header.
    lea rbx, [x11_image_buffer]
    mov byte [rbx], OP_PUT_IMAGE
    mov byte [rbx + 1], ZPIXMAP
    mov rax, [rbp + L_WIDTH]
    imul rax, rcx                ; width * rows
    add rax, 6                   ; header words
    mov word [rbx + 2], ax
    mov dword [rbx + 4], r13d
    mov dword [rbx + 8], r14d
    mov rax, [rbp + L_WIDTH]
    mov word [rbx + 12], ax
    mov rax, [rbp + L_ROWS]
    mov word [rbx + 14], ax
    mov word [rbx + 16], 0       ; dst_x
    mov rax, [rbp + L_TOP]
    mov word [rbx + 18], ax      ; dst_y = top
    mov byte [rbx + 20], 0       ; left pad
    mov byte [rbx + 21], r15b    ; depth
    mov word [rbx + 22], 0

    ; Copy this band's pixels right after the header.
    mov rax, [rbp + L_TOP]
    imul rax, [rbp + L_WIDTH]    ; top * width
    shl rax, 2                   ; bytes
    mov rsi, [rbp + L_PIXELS]
    add rsi, rax
    lea rdi, [rbx + 24]
    mov rcx, [rbp + L_WIDTH]
    imul rcx, [rbp + L_ROWS]
    shl rcx, 2                   ; band bytes
    mov rdx, rcx
    cld
    rep movsb
    add rdx, 24                  ; request length
    mov [rbp + L_REQUEST], rdx

    ; write(2), retrying partial writes and EINTR.
    xor ebx, ebx                 ; bytes written so far
.write_loop:
    mov rax, SYS_WRITE
    mov rdi, r12
    lea rsi, [x11_image_buffer]
    add rsi, rbx
    mov rdx, [rbp + L_REQUEST]
    sub rdx, rbx
    syscall
    cmp rax, -4                  ; EINTR
    je .write_loop
    test rax, rax
    jle .image_fail
    add rbx, rax
    cmp rbx, [rbp + L_REQUEST]
    jb .write_loop

    mov rax, [rbp + L_REQUEST]
    add [rbp + L_TOTAL], rax
    mov rax, [rbp + L_BAND]
    add [rbp + L_TOP], rax
    jmp .band_loop

.image_done:
    mov rax, [rbp + L_TOTAL]
    jmp .image_return
.image_fail:
    mov rax, -1
.image_return:
    add rsp, 80
    pop r15
    pop r14
    pop r13
    pop r12
    pop rbx
    pop rbp
    ret
