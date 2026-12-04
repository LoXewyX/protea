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
