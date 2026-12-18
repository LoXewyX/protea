; Row packer for the std::gfx image writers (NASM syntax, Linux x86-64).
;
; Canvas pixels are 0xRRGGBB u32 values; PPM and PNG need three bytes per
; pixel in R, G, B order. Writing each channel separately costs three byte
; stores and a null check per channel in generated code, so this routine
; builds the 24-bit value and stores it with one unaligned 32-bit write. The
; extra byte lands in the row buffer's padding and is never appended.

bits 64
default rel

global gfx_pack_rgb

; void gfx_pack_rgb(const u32 *pixels, i64 width, u8 *target, i64 offset)
;   RDI = pixels, RSI = width, RDX = target, RCX = offset
; The SSE2 loop packs four 0x00RRGGBB values per iteration and stores them at
; a three-byte stride. Each store writes one byte into the row padding, which
; the callers reserve. The tail uses the original scalar path.
section .text
gfx_pack_rgb:
    test rsi, rsi
    jle .done
    add rdx, rcx                    ; first destination byte
    xor r8, r8                      ; column
    mov rcx, rsi
    and rcx, -4
    jz .tail
    pcmpeqd xmm7, xmm7
    psrld xmm7, 24                  ; 0x000000FF per dword
    align 16
.vector:
    movdqu xmm0, [rdi + r8 * 4]
    movdqa xmm1, xmm0
    psrld xmm1, 16
    pand xmm1, xmm7                 ; red stays in the low byte
    movdqa xmm2, xmm0
    psrld xmm2, 8
    pand xmm2, xmm7
    pslld xmm2, 8                   ; green
    pand xmm0, xmm7
    pslld xmm0, 16                  ; blue
    por xmm1, xmm2
    por xmm1, xmm0
    lea r9, [r8 + r8 * 2]           ; output byte offset
    movd eax, xmm1
    mov dword [rdx + r9], eax
    psrldq xmm1, 4
    movd eax, xmm1
    mov dword [rdx + r9 + 3], eax
    psrldq xmm1, 4
    movd eax, xmm1
    mov dword [rdx + r9 + 6], eax
    psrldq xmm1, 4
    movd eax, xmm1
    mov dword [rdx + r9 + 9], eax
    add r8, 4
    cmp r8, rcx
    jb .vector
.tail:
    cmp r8, rsi
    jae .done
    align 16
.loop:
    mov r9d, dword [rdi + r8 * 4]
    mov r10d, r9d
    shr r10d, 16
    and r10d, 0xff                  ; red
    mov eax, r10d
    mov r10d, r9d
    shr r10d, 8
    and r10d, 0xff                  ; green
    shl r10d, 8
    or eax, r10d
    mov r10d, r9d
    and r10d, 0xff                  ; blue
    shl r10d, 16
    or eax, r10d
    lea r11, [r8 + r8 * 2]          ; three bytes per pixel
    mov dword [rdx + r11], eax
    inc r8
    cmp r8, rsi
    jl .loop
.done:
    xor eax, eax
    ret

; Four-output-pixel 2x2 box filter (SSE2).
; void gfx_downsample_2x_bulk(const u32 *source, u32 *target,
;                             i64 source_width, i64 target_width,
;                             i64 columns, i64 rows)
;   RDI = source, RSI = target, RDX = source_width, RCX = target_width,
;   R8 = output columns (multiple of 4), R9 = full rows.
; Every pixel is 0x00RRGGBB, which is B,G,R,0 in little-endian memory. Each
; 128-bit load covers four source pixels; two loads per row feed four outputs.
global gfx_downsample_2x_bulk
section .text
gfx_downsample_2x_bulk:
    test r8, r8
    jle .bulk_done
    test r9, r9
    jle .bulk_done
    push rbx
    push r12
    push r13
    push r14
    push r15
    mov r12, rdi                    ; source base
    mov r13, rsi                    ; target base
    mov r14, rdx                    ; source width
    mov r15, rcx                    ; target width
    movdqa xmm7, [rel two_words]
    xor r10, r10                    ; row
    align 16
.bulk_row:
    mov rax, r10
    shl rax, 1
    imul rax, r14
    shl rax, 2                      ; row * 2 * source_width * 4
    lea r11, [r12 + rax]            ; top row
    lea rbx, [r11 + r14 * 4]        ; bottom row
    mov rax, r10
    imul rax, r15
    shl rax, 2
    lea rdi, [r13 + rax]            ; target row
    xor rdx, rdx                    ; output column
.bulk_col:
    movdqu xmm0, [r11]
    movdqu xmm1, [r11 + 16]
    movdqu xmm2, [rbx]
    movdqu xmm3, [rbx + 16]
    pxor xmm6, xmm6
    ; Outputs 0 and 1 from source pixels 0..3.
    movdqa xmm4, xmm0
    punpcklbw xmm4, xmm6
    movdqa xmm5, xmm2
    punpcklbw xmm5, xmm6
    paddw xmm4, xmm5                ; vertical sums for pixels 0,1
    pshufd xmm5, xmm4, 0x4e
    paddw xmm4, xmm5                ; output 0 in low four words
    movdqa xmm5, xmm0
    punpckhbw xmm5, xmm6
    movdqa xmm8, xmm2
    punpckhbw xmm8, xmm6
    paddw xmm5, xmm8                ; vertical sums for pixels 2,3
    pshufd xmm8, xmm5, 0x4e
    paddw xmm5, xmm8                ; output 1 in low four words
    punpcklqdq xmm4, xmm5           ; output 0 | output 1
    ; Outputs 2 and 3 from source pixels 4..7.
    movdqa xmm5, xmm1
    punpcklbw xmm5, xmm6
    movdqa xmm8, xmm3
    punpcklbw xmm8, xmm6
    paddw xmm5, xmm8
    pshufd xmm8, xmm5, 0x4e
    paddw xmm5, xmm8                ; output 2
    movdqa xmm8, xmm1
    punpckhbw xmm8, xmm6
    movdqa xmm9, xmm3
    punpckhbw xmm9, xmm6
    paddw xmm8, xmm9
    pshufd xmm9, xmm8, 0x4e
    paddw xmm8, xmm9                ; output 3
    punpcklqdq xmm5, xmm8           ; output 2 | output 3
    paddw xmm4, xmm7                ; rounding bias
    paddw xmm5, xmm7
    psrlw xmm4, 2
    psrlw xmm5, 2
    packuswb xmm4, xmm5             ; four BGRX pixels
    movdqu [rdi + rdx * 4], xmm4
    add r11, 32
    add rbx, 32
    add rdx, 4
    cmp rdx, r8
    jb .bulk_col
    inc r10
    cmp r10, r9
    jb .bulk_row
    pop r15
    pop r14
    pop r13
    pop r12
    pop rbx
.bulk_done:
    ret

section .rodata
align 16
two_words: times 8 dw 2

; Broadcast one 32-bit color over a run of pixels (SSE2).
; void gfx_fill_words(u32 *target, i64 count, u32 color)
;   RDI = target, RSI = count, EDX = color
global gfx_fill_words
section .text
gfx_fill_words:
    test rsi, rsi
    jle .fill_done
    movd xmm0, edx
    pshufd xmm0, xmm0, 0
    xor rax, rax
    mov rcx, rsi
    and rcx, -4
    je .fill_tail
    align 16
.fill_loop:
    movdqu [rdi + rax * 4], xmm0
    add rax, 4
    cmp rax, rcx
    jb .fill_loop
.fill_tail:
    cmp rax, rsi
    jae .fill_done
    mov dword [rdi + rax * 4], edx
    inc rax
    jmp .fill_tail
.fill_done:
    ret

; Copy one same-sized canvas shifted by (offset_x, offset_y) into another
; canvas, clipping at the destination edges.
; void gfx_blit_shifted(u32 *dst, const u32 *src,
;                       i64 width, i64 height, i64 offset_x, i64 offset_y)
;   RDI = dst, RSI = src, RDX = width, RCX = height, R8 = offset_x, R9 = offset_y
global gfx_blit_shifted
section .text
gfx_blit_shifted:
    test rdx, rdx
    jle .blit_done
    test rcx, rcx
    jle .blit_done
    push rbx
    push rbp
    push r12
    push r13
    push r14
    push r15
    mov r12, rdi                    ; dst
    mov r13, rsi                    ; src
    mov r14, rdx                    ; width
    mov r15, rcx                    ; height
    mov rbx, r8                     ; offset_x
    mov rbp, r9                     ; offset_y
    ; x_start = max(0, -offset_x)
    xor r10, r10
    test rbx, rbx
    jns .blit_xstart_ok
    mov r10, rbx
    neg r10
.blit_xstart_ok:
    ; x_end = min(width, width - offset_x)
    mov r11, r14
    test rbx, rbx
    jle .blit_xend_ok
    sub r11, rbx
.blit_xend_ok:
    ; y_start = max(0, -offset_y)
    xor r8, r8
    test rbp, rbp
    jns .blit_ystart_ok
    mov r8, rbp
    neg r8
.blit_ystart_ok:
    ; y_end = min(height, height - offset_y)
    mov r9, r15
    test rbp, rbp
    jle .blit_yend_ok
    sub r9, rbp
.blit_yend_ok:
    cmp r10, r11
    jge .blit_finish
    cmp r8, r9
    jge .blit_finish
    mov rcx, r11
    sub rcx, r10                    ; pixel count per row
.blit_row:
    mov rax, r8
    imul rax, r14
    add rax, r10
    lea rsi, [r13 + rax * 4]         ; source row start
    mov rax, r8
    add rax, rbp
    imul rax, r14
    mov rdx, r10
    add rdx, rbx
    add rax, rdx
    lea rdi, [r12 + rax * 4]         ; destination row start
    mov rdx, rcx                     ; keep count across rep movsd
    rep movsd
    mov rcx, rdx
    inc r8
    cmp r8, r9
    jb .blit_row
.blit_finish:
    pop r15
    pop r14
    pop r13
    pop r12
    pop rbp
    pop rbx
.blit_done:
    ret

; Nearest-neighbor image scaler.
; void gfx_scale_nearest(const u32 *source, u32 *target,
;                        i64 sw, i64 sh, i64 tw, i64 th)
;   RDI = source, RSI = target, RDX = sw, RCX = sh, R8 = tw, R9 = th.
; Uses 32-bit fractional accumulators so there is one divide per image and
; no divide in the pixel loop.
global gfx_scale_nearest
section .text
gfx_scale_nearest:
    test r8, r8
    jle .scale_done
    test r9, r9
    jle .scale_done
    test rdx, rdx
    jle .scale_done
    test rcx, rcx
    jle .scale_done
    push rbx
    push rbp
    push r12
    push r13
    push r14
    push r15
    mov r12, rdi                    ; source base
    mov r13, rsi                    ; target base
    mov r14, rdx                    ; source width
    mov r15, rcx                    ; source height
    ; step_x = (source_width << 32) / target_width
    mov rax, r14
    shl rax, 32
    xor rdx, rdx
    mov rcx, r8
    div rcx
    mov rbx, rax
    ; step_y = (source_height << 32) / target_height
    mov rax, r15
    shl rax, 32
    xor rdx, rdx
    mov rcx, r9
    div rcx
    mov rbp, rax
    xor r10, r10                    ; target row
    xor r11, r11                    ; y fractional accumulator
.scale_row:
    mov rax, r11
    shr rax, 32                     ; source row
    imul rax, r14
    shl rax, 2
    lea rsi, [r12 + rax]            ; source row pointer
    mov rax, r10
    imul rax, r8
    shl rax, 2
    lea rdi, [r13 + rax]            ; target row pointer
    xor rdx, rdx                    ; x fractional accumulator
    xor rcx, rcx                    ; target column
.scale_col:
    mov rax, rdx
    shr rax, 32                     ; source column
    mov eax, dword [rsi + rax * 4]
    mov dword [rdi + rcx * 4], eax
    add rdx, rbx
    inc rcx
    cmp rcx, r8
    jb .scale_col
    add r11, rbp
    inc r10
    cmp r10, r9
    jb .scale_row
    pop r15
    pop r14
    pop r13
    pop r12
    pop rbp
    pop rbx
.scale_done:
    xor eax, eax
    ret


