; Hot-path probe helper for std::hashset.
;
; The set layout matches hashset.p:
;   storage:  *u8
;   capacity: i64   (power of two, >= 8)
;   count:    i64
;   used:     i64
;   key_bytes: i64
;   key_capacity: i64
; Offsets in the HashSet struct: arena 0, storage 8, capacity 16, count 24,
; used 32, key_bytes 40, key_capacity 48.
;
; Inside `storage`:
;   slots:   capacity i64 at byte 0
;   entries: capacity i64 at byte capacity * 8 (long-key length)
;   keys:    key_capacity bytes at byte capacity * 16
;   ctrl:    capacity bytes at byte capacity * 16 + key_capacity
;
; The probe uses two 16-byte SSE2 compares instead of the AVX2 intrinsic so
; this module runs on any x86-64 CPU.

bits 64
default rel

global hashset_has
global hashset_insert
global hashset_remove

; bool hashset_has(u8 *storage, i64 capacity, i64 key_capacity,
;                  const u8 *source, i64 length)
;   RDI = storage, RSI = capacity, RDX = key_capacity, RCX = key, R8 = length
; Passed by value from HashSet so the probe never re-reads the struct.
; Returns 1 when the key is a member, 0 otherwise.
section .text
hashset_has:
    push rbx
    push r12
    push r13
    push r14
    push r15
    sub rsp, 8

    test rdi, rdi
    jz .false
    mov rbx, rdi                ; slots
    mov r12, rsi                ; capacity
    mov r14, rdx                ; key_capacity
    mov rsi, rcx                ; source
    mov rdx, r8                 ; length
    mov rcx, r12
    shl rcx, 4                  ; capacity * 16
    add r14, rcx
    add r14, rbx                ; ctrl base pointer
    lea rdi, [rbx + rcx]        ; keys base pointer

    ; FNV-1a over the key bytes: one 8-byte word at a time, then the tail,
    ; matching hash_bytes in hashset.p (word order matters for long keys).
    mov r15, -3750763034362895579
    mov r10, 1099511628211
    xor rcx, rcx
.hash_word:
    lea rax, [rcx + 8]
    cmp rax, rdx
    ja .hash_tail
    mov rax, qword [rsi + rcx]
    xor r15, rax
    imul r15, r10
    add rcx, 8
    jmp .hash_word
.hash_tail:
    cmp rcx, rdx
    jae .hash_done
    movzx eax, byte [rsi + rcx]
    xor r15, rax
    imul r15, r10
    inc rcx
    jmp .hash_tail
.hash_done:
    mov rax, r15
    and rax, 536870911
    jnz .hash_ready
    mov eax, 1
.hash_ready:
    mov r15, rax                ; 29-bit slot hash (never 0)
    lea r13, [r12 - 1]          ; mask
    mov r8, r15
    and r8, r13                 ; starting slot

    and eax, 127
    add eax, 128
    mov r9, 72340172838076673
    imul r9, rax
    movq xmm1, r9
    punpcklqdq xmm1, xmm1       ; 16 bytes of needle_ctrl
    pxor xmm0, xmm0

    cmp rdx, 4
    jg .long_loop

    ; Pack the short key into the low 32 bits of `data`.
    xor eax, eax
    test rdx, rdx
    jz .packed
    movzx ecx, byte [rsi]
    or rax, rcx
    cmp rdx, 1
    jbe .packed
    movzx ecx, byte [rsi + 1]
    shl rcx, 8
    or rax, rcx
    cmp rdx, 2
    jbe .packed
    movzx ecx, byte [rsi + 2]
    shl rcx, 16
    or rax, rcx
    cmp rdx, 3
    jbe .packed
    movzx ecx, byte [rsi + 3]
    shl rcx, 24
    or rax, rcx
.packed:
    mov rcx, r15
    shl rcx, 32
    add rax, rcx
    mov rcx, rdx
    shl rcx, 61
    add rax, rcx
    mov qword [rsp], rax        ; slot_value

.short_loop:
    lea rax, [r8 + 32]
    cmp rax, r12
    ja .short_tail
    lea rax, [r14 + r8]

    movdqu xmm2, [rax]
    pcmpeqb xmm2, xmm1
    pmovmskb r11d, xmm2
    movdqu xmm3, [rax + 16]
    pcmpeqb xmm3, xmm1
    pmovmskb ecx, xmm3
    shl ecx, 16
    or r11d, ecx

.short_candidates:
    test r11d, r11d
    jz .short_empty
    bsf ecx, r11d
    mov eax, r11d
    dec eax
    and r11d, eax
    lea r10, [r8 + rcx]
    mov rcx, qword [rsp]
    cmp qword [rbx + r10 * 8], rcx
    je .true
    jmp .short_candidates

.short_empty:
    lea rax, [r14 + r8]
    movdqu xmm2, [rax]
    pcmpeqb xmm2, xmm0
    pmovmskb r10d, xmm2
    movdqu xmm3, [rax + 16]
    pcmpeqb xmm3, xmm0
    pmovmskb ecx, xmm3
    shl ecx, 16
    or r10d, ecx
    test r10d, r10d
    jnz .false
    add r8, 32
    and r8, r13
    jmp .short_loop

.short_tail:
    mov rax, qword [rbx + r8 * 8]
    test rax, rax
    jz .false
    mov rcx, qword [rsp]
    cmp rax, rcx
    je .true
    inc r8
    and r8, r13
    jmp .short_tail

.long_loop:
    lea rax, [r8 + 32]
    cmp rax, r12
    ja .long_tail
    lea rax, [r14 + r8]

    movdqu xmm2, [rax]
    pcmpeqb xmm2, xmm1
    pmovmskb r11d, xmm2
    movdqu xmm3, [rax + 16]
    pcmpeqb xmm3, xmm1
    pmovmskb ecx, xmm3
    shl ecx, 16
    or r11d, ecx

.long_candidates:
    test r11d, r11d
    jz .long_empty
    bsf ecx, r11d
    mov eax, r11d
    dec eax
    and r11d, eax
    lea r10, [r8 + rcx]         ; l = slot + bit
    mov rax, qword [rbx + r10 * 8]
    cmp rax, 1
    je .long_candidates
    mov rcx, rax
    shr rcx, 61
    and ecx, 7
    cmp ecx, 7
    jne .long_candidates
    mov rcx, rax
    shr rcx, 32
    and ecx, 536870911
    cmp rcx, r15
    jne .long_candidates
    lea rcx, [r12 + r10]
    cmp qword [rbx + rcx * 8], rdx
    jne .long_candidates

    ; Compare the stored key bytes with the source.
    push r10
    push r11
    mov ecx, eax                ; stored offset (low 32 bits)
    lea r10, [rdi + rcx]        ; stored key pointer
    xor ecx, ecx
.long_cmp8:
    lea rax, [rcx + 8]
    cmp rax, rdx
    ja .long_cmp_tail
    mov rax, qword [r10 + rcx]
    cmp rax, qword [rsi + rcx]
    jne .long_cmp_diff
    add rcx, 8
    jmp .long_cmp8
.long_cmp_tail:
    cmp rcx, rdx
    jae .long_cmp_hit
    mov al, byte [r10 + rcx]
    cmp al, byte [rsi + rcx]
    jne .long_cmp_diff
    inc rcx
    jmp .long_cmp_tail
.long_cmp_hit:
    pop r11
    pop r10
    jmp .true
.long_cmp_diff:
    pop r11
    pop r10
    jmp .long_candidates

.long_empty:
    lea rax, [r14 + r8]
    movdqu xmm2, [rax]
    pcmpeqb xmm2, xmm0
    pmovmskb r10d, xmm2
    movdqu xmm3, [rax + 16]
    pcmpeqb xmm3, xmm0
    pmovmskb ecx, xmm3
    shl ecx, 16
    or r10d, ecx
    test r10d, r10d
    jnz .false
    add r8, 32
    and r8, r13
    jmp .long_loop

.long_tail:
    mov rax, qword [rbx + r8 * 8]
    test rax, rax
    jz .false
    cmp rax, 1
    je .long_tail_next
    mov rcx, rax
    shr rcx, 61
    and ecx, 7
    cmp ecx, 7
    jne .long_tail_next
    mov rcx, rax
    shr rcx, 32
    and ecx, 536870911
    cmp rcx, r15
    jne .long_tail_next
    lea rcx, [r12 + r8]
    cmp qword [rbx + rcx * 8], rdx
    jne .long_tail_next
    mov ecx, eax
    lea r10, [rdi + rcx]
    xor ecx, ecx
.tail_cmp8:
    lea rax, [rcx + 8]
    cmp rax, rdx
    ja .tail_cmp_tail
    mov rax, qword [r10 + rcx]
    cmp rax, qword [rsi + rcx]
    jne .long_tail_next
    add rcx, 8
    jmp .tail_cmp8
.tail_cmp_tail:
    cmp rcx, rdx
    jae .true
    mov al, byte [r10 + rcx]
    cmp al, byte [rsi + rcx]
    jne .long_tail_next
    inc rcx
    jmp .tail_cmp_tail
.long_tail_next:
    inc r8
    and r8, r13
    jmp .long_tail

.true:
    mov eax, 1
    jmp .done
.false:
    xor eax, eax
.done:
    add rsp, 8
    pop r15
    pop r14
    pop r13
    pop r12
    pop rbx
    ret

; i64 hashset_insert(u8 *storage, i64 capacity, i64 key_capacity, i64 key_bytes,
;                    const u8 *source, i64 length)
;   RDI = storage, RSI = capacity, RDX = key_capacity, RCX = key_bytes,
;   R8 = key, R9 = length
; Returns -1 when the key is already present, otherwise the slot index in the
; low 32 bits with bit 32 set when that slot was empty (so `used` must grow).
; The routine copies a long key into the key area and writes the control byte,
; the slot and the entry length; the caller updates count/used/key_bytes.
section .text
hashset_insert:
    push rbx
    push r12
    push r13
    push r14
    push r15
    sub rsp, 32

    test rdi, rdi
    jz .insert_exists
    mov rbx, rdi                ; slots
    mov r12, rsi                ; capacity
    mov r14, rdx                ; key_capacity
    mov qword [rsp + 8], rcx    ; key_bytes
    mov rsi, r8                 ; source
    mov rdx, r9                 ; length
    lea r13, [r12 - 1]          ; mask
    mov rcx, r12
    shl rcx, 4
    add r14, rcx
    add r14, rbx                ; ctrl base pointer
    lea rdi, [rbx + rcx]        ; keys base pointer
    mov qword [rsp + 16], -1    ; tombstone
    mov dword [rsp + 24], 32    ; first_empty

    mov r15, -3750763034362895579
    mov r10, 1099511628211
    xor rcx, rcx
.insert_hash_word:
    lea rax, [rcx + 8]
    cmp rax, rdx
    ja .insert_hash_tail
    mov rax, qword [rsi + rcx]
    xor r15, rax
    imul r15, r10
    add rcx, 8
    jmp .insert_hash_word
.insert_hash_tail:
    cmp rcx, rdx
    jae .insert_hash_done
    movzx eax, byte [rsi + rcx]
    xor r15, rax
    imul r15, r10
    inc rcx
    jmp .insert_hash_tail
.insert_hash_done:
    mov rax, r15
    and rax, 536870911
    jnz .insert_hash_ready
    mov eax, 1
.insert_hash_ready:
    mov r15, rax
    mov r8, r15
    and r8, r13

    and eax, 127
    add eax, 128
    mov r9, 72340172838076673
    imul r9, rax
    movq xmm1, r9
    punpcklqdq xmm1, xmm1
    pxor xmm0, xmm0

    cmp rdx, 4
    jg .insert_long_loop

    xor eax, eax
    test rdx, rdx
    jz .insert_packed
    movzx ecx, byte [rsi]
    or rax, rcx
    cmp rdx, 1
    jbe .insert_packed
    movzx ecx, byte [rsi + 1]
    shl rcx, 8
    or rax, rcx
    cmp rdx, 2
    jbe .insert_packed
    movzx ecx, byte [rsi + 2]
    shl rcx, 16
    or rax, rcx
    cmp rdx, 3
    jbe .insert_packed
    movzx ecx, byte [rsi + 3]
    shl rcx, 24
    or rax, rcx
.insert_packed:
    mov rcx, r15
    shl rcx, 32
    add rax, rcx
    mov rcx, rdx
    shl rcx, 61
    add rax, rcx
    mov qword [rsp], rax        ; slot_value

.insert_short_loop:
    lea rax, [r8 + 32]
    cmp rax, r12
    ja .insert_short_tail
    lea rax, [r14 + r8]

    movdqu xmm2, [rax]
    pcmpeqb xmm2, xmm0
    pmovmskb r10d, xmm2
    movdqu xmm3, [rax + 16]
    pcmpeqb xmm3, xmm0
    pmovmskb ecx, xmm3
    shl ecx, 16
    or r10d, ecx
    mov ecx, 32
    test r10d, r10d
    jz .insert_short_checked
    bsf ecx, r10d
.insert_short_checked:
    mov dword [rsp + 24], ecx   ; first_empty

    movdqu xmm2, [rax]
    pcmpeqb xmm2, xmm1
    pmovmskb r11d, xmm2
    movdqu xmm3, [rax + 16]
    pcmpeqb xmm3, xmm1
    pmovmskb ecx, xmm3
    shl ecx, 16
    or r11d, ecx

.insert_short_candidates:
    test r11d, r11d
    jz .insert_short_after_candidates
    bsf ecx, r11d
    mov eax, r11d
    dec eax
    and r11d, eax
    lea r10, [r8 + rcx]
    mov rcx, qword [rsp]
    cmp qword [rbx + r10 * 8], rcx
    je .insert_exists
    jmp .insert_short_candidates

.insert_short_after_candidates:
    cmp qword [rsp + 16], -1
    jne .insert_short_empty_check
    mov r9d, dword [rsp + 24]
    lea r10, [r14 + r8]
    xor ecx, ecx
.insert_short_tomb:
    cmp ecx, r9d
    jae .insert_short_empty_check
    cmp byte [r10 + rcx], 1
    je .insert_short_tomb_found
    inc ecx
    jmp .insert_short_tomb
.insert_short_tomb_found:
    lea rax, [r8 + rcx]
    mov qword [rsp + 16], rax
.insert_short_empty_check:
    cmp dword [rsp + 24], 32
    je .insert_short_next_group
    mov r9, qword [rsp + 16]
    cmp r9, -1
    jne .insert_short_place_tomb
    mov r9d, dword [rsp + 24]
    add r9, r8
    mov r10, 1
    jmp .insert_place
.insert_short_place_tomb:
    xor r10d, r10d
    jmp .insert_place
.insert_short_next_group:
    add r8, 32
    and r8, r13
    jmp .insert_short_loop

.insert_short_tail:
    mov rax, qword [rbx + r8 * 8]
    test rax, rax
    jz .insert_short_tail_empty
    cmp rax, 1
    jne .insert_short_tail_match
    cmp qword [rsp + 16], -1
    jne .insert_short_tail_next
    mov qword [rsp + 16], r8
    jmp .insert_short_tail_next
.insert_short_tail_match:
    mov rcx, qword [rsp]
    cmp rax, rcx
    je .insert_exists
.insert_short_tail_next:
    inc r8
    and r8, r13
    jmp .insert_short_tail
.insert_short_tail_empty:
    mov r9, qword [rsp + 16]
    cmp r9, -1
    jne .insert_short_tail_tomb
    mov r9, r8
    mov r10, 1
    jmp .insert_place
.insert_short_tail_tomb:
    xor r10d, r10d
    jmp .insert_place

.insert_long_loop:
    lea rax, [r8 + 32]
    cmp rax, r12
    ja .insert_long_tail
    lea rax, [r14 + r8]

    movdqu xmm2, [rax]
    pcmpeqb xmm2, xmm0
    pmovmskb r10d, xmm2
    movdqu xmm3, [rax + 16]
    pcmpeqb xmm3, xmm0
    pmovmskb ecx, xmm3
    shl ecx, 16
    or r10d, ecx
    mov ecx, 32
    test r10d, r10d
    jz .insert_long_checked
    bsf ecx, r10d
.insert_long_checked:
    mov dword [rsp + 24], ecx

    movdqu xmm2, [rax]
    pcmpeqb xmm2, xmm1
    pmovmskb r11d, xmm2
    movdqu xmm3, [rax + 16]
    pcmpeqb xmm3, xmm1
    pmovmskb ecx, xmm3
    shl ecx, 16
    or r11d, ecx

.insert_long_candidates:
    test r11d, r11d
    jz .insert_long_after_candidates
    bsf ecx, r11d
    mov eax, r11d
    dec eax
    and r11d, eax
    lea r10, [r8 + rcx]
    mov rax, qword [rbx + r10 * 8]
    cmp rax, 1
    je .insert_long_candidates
    mov rcx, rax
    shr rcx, 61
    and ecx, 7
    cmp ecx, 7
    jne .insert_long_candidates
    mov rcx, rax
    shr rcx, 32
    and ecx, 536870911
    cmp rcx, r15
    jne .insert_long_candidates
    lea rcx, [r12 + r10]
    cmp qword [rbx + rcx * 8], rdx
    jne .insert_long_candidates
    mov ecx, eax
    lea r9, [rdi + rcx]
    xor ecx, ecx
.insert_long_cmp8:
    lea rax, [rcx + 8]
    cmp rax, rdx
    ja .insert_long_cmp_tail
    mov rax, qword [r9 + rcx]
    cmp rax, qword [rsi + rcx]
    jne .insert_long_candidates
    add rcx, 8
    jmp .insert_long_cmp8
.insert_long_cmp_tail:
    cmp rcx, rdx
    jae .insert_exists
    mov al, byte [r9 + rcx]
    cmp al, byte [rsi + rcx]
    jne .insert_long_candidates
    inc rcx
    jmp .insert_long_cmp_tail

.insert_long_after_candidates:
    cmp qword [rsp + 16], -1
    jne .insert_long_empty_check
    mov r9d, dword [rsp + 24]
    lea r10, [r14 + r8]
    xor ecx, ecx
.insert_long_tomb:
    cmp ecx, r9d
    jae .insert_long_empty_check
    cmp byte [r10 + rcx], 1
    je .insert_long_tomb_found
    inc ecx
    jmp .insert_long_tomb
.insert_long_tomb_found:
    lea rax, [r8 + rcx]
    mov qword [rsp + 16], rax
.insert_long_empty_check:
    cmp dword [rsp + 24], 32
    je .insert_long_next_group
    mov r9, qword [rsp + 16]
    cmp r9, -1
    jne .insert_long_place_tomb
    mov r9d, dword [rsp + 24]
    add r9, r8
    mov r10, 1
    jmp .insert_place
.insert_long_place_tomb:
    xor r10d, r10d
    jmp .insert_place
.insert_long_next_group:
    add r8, 32
    and r8, r13
    jmp .insert_long_loop

.insert_long_tail:
    mov rax, qword [rbx + r8 * 8]
    test rax, rax
    jz .insert_long_tail_empty
    cmp rax, 1
    je .insert_long_tail_next
    mov rcx, rax
    shr rcx, 61
    and ecx, 7
    cmp ecx, 7
    jne .insert_long_tail_next
    mov rcx, rax
    shr rcx, 32
    and ecx, 536870911
    cmp rcx, r15
    jne .insert_long_tail_next
    lea rcx, [r12 + r8]
    cmp qword [rbx + rcx * 8], rdx
    jne .insert_long_tail_next
    mov ecx, eax
    lea r9, [rdi + rcx]
    xor ecx, ecx
.insert_tail_cmp8:
    lea rax, [rcx + 8]
    cmp rax, rdx
    ja .insert_tail_cmp_tail
    mov rax, qword [r9 + rcx]
    cmp rax, qword [rsi + rcx]
    jne .insert_long_tail_next
    add rcx, 8
    jmp .insert_tail_cmp8
.insert_tail_cmp_tail:
    cmp rcx, rdx
    jae .insert_exists
    mov al, byte [r9 + rcx]
    cmp al, byte [rsi + rcx]
    jne .insert_long_tail_next
    inc rcx
    jmp .insert_tail_cmp_tail
.insert_long_tail_next:
    cmp qword [rsp + 16], -1
    jne .insert_long_tail_advance
    cmp qword [rbx + r8 * 8], 1
    jne .insert_long_tail_advance
    mov qword [rsp + 16], r8
.insert_long_tail_advance:
    inc r8
    and r8, r13
    jmp .insert_long_tail
.insert_long_tail_empty:
    mov r9, qword [rsp + 16]
    cmp r9, -1
    jne .insert_long_tail_tomb
    mov r9, r8
    mov r10, 1
    jmp .insert_place
.insert_long_tail_tomb:
    xor r10d, r10d
    jmp .insert_place

.insert_place:
    mov rax, r15
    and eax, 127
    add eax, 128
    lea rcx, [r14 + r9]
    mov byte [rcx], al
    cmp rdx, 4
    jg .insert_place_long
    mov rax, qword [rsp]
    mov qword [rbx + r9 * 8], rax
    jmp .insert_slot
.insert_place_long:
    mov rcx, qword [rsp + 8]
    lea r11, [rdi + rcx]
    xor ecx, ecx
.insert_copy8:
    lea rax, [rcx + 8]
    cmp rax, rdx
    ja .insert_copy_tail
    mov rax, qword [rsi + rcx]
    mov qword [r11 + rcx], rax
    add rcx, 8
    jmp .insert_copy8
.insert_copy_tail:
    cmp rcx, rdx
    jae .insert_copy_done
    mov al, byte [rsi + rcx]
    mov byte [r11 + rcx], al
    inc rcx
    jmp .insert_copy_tail
.insert_copy_done:
    mov rax, r15
    shl rax, 32
    mov rcx, 7
    shl rcx, 61
    add rax, rcx
    add rax, qword [rsp + 8]
    mov qword [rbx + r9 * 8], rax
    lea rcx, [r12 + r9]
    mov qword [rbx + rcx * 8], rdx
.insert_slot:
    mov rax, r9
    mov rcx, r10
    shl rcx, 32
    or rax, rcx
    jmp .insert_done
.insert_exists:
    mov rax, -1
.insert_done:
    add rsp, 32
    pop r15
    pop r14
    pop r13
    pop r12
    pop rbx
    ret

; i64 hashset_remove(u8 *storage, i64 capacity, i64 key_capacity,
;                    const u8 *source, i64 length)
;   RDI = storage, RSI = capacity, RDX = key_capacity, RCX = key, R8 = length
; Writes a tombstone in place of a matching slot and returns 1. Returns 0 when
; the key is absent. The caller decrements count.
section .text
hashset_remove:
    push rbx
    push r12
    push r13
    push r14
    push r15
    sub rsp, 8

    test rdi, rdi
    jz .remove_false
    mov rbx, rdi                ; slots
    mov r12, rsi                ; capacity
    mov r14, rdx                ; key_capacity
    mov rsi, rcx                ; source
    mov rdx, r8                 ; length
    lea r13, [r12 - 1]          ; mask
    mov rcx, r12
    shl rcx, 4
    add r14, rcx
    add r14, rbx                ; ctrl base pointer
    lea rdi, [rbx + rcx]        ; keys base pointer

    mov r15, -3750763034362895579
    mov r10, 1099511628211
    xor rcx, rcx
.remove_hash_word:
    lea rax, [rcx + 8]
    cmp rax, rdx
    ja .remove_hash_tail
    mov rax, qword [rsi + rcx]
    xor r15, rax
    imul r15, r10
    add rcx, 8
    jmp .remove_hash_word
.remove_hash_tail:
    cmp rcx, rdx
    jae .remove_hash_done
    movzx eax, byte [rsi + rcx]
    xor r15, rax
    imul r15, r10
    inc rcx
    jmp .remove_hash_tail
.remove_hash_done:
    mov rax, r15
    and rax, 536870911
    jnz .remove_hash_ready
    mov eax, 1
.remove_hash_ready:
    mov r15, rax
    mov r8, r15
    and r8, r13

    and eax, 127
    add eax, 128
    mov r9, 72340172838076673
    imul r9, rax
    movq xmm1, r9
    punpcklqdq xmm1, xmm1
    pxor xmm0, xmm0

    cmp rdx, 4
    jg .remove_long_loop

    xor eax, eax
    test rdx, rdx
    jz .remove_packed
    movzx ecx, byte [rsi]
    or rax, rcx
    cmp rdx, 1
    jbe .remove_packed
    movzx ecx, byte [rsi + 1]
    shl rcx, 8
    or rax, rcx
    cmp rdx, 2
    jbe .remove_packed
    movzx ecx, byte [rsi + 2]
    shl rcx, 16
    or rax, rcx
    cmp rdx, 3
    jbe .remove_packed
    movzx ecx, byte [rsi + 3]
    shl rcx, 24
    or rax, rcx
.remove_packed:
    mov rcx, r15
    shl rcx, 32
    add rax, rcx
    mov rcx, rdx
    shl rcx, 61
    add rax, rcx
    mov qword [rsp], rax        ; slot_value

.remove_short_loop:
    lea rax, [r8 + 32]
    cmp rax, r12
    ja .remove_short_tail
    lea rax, [r14 + r8]

    movdqu xmm2, [rax]
    pcmpeqb xmm2, xmm1
    pmovmskb r11d, xmm2
    movdqu xmm3, [rax + 16]
    pcmpeqb xmm3, xmm1
    pmovmskb ecx, xmm3
    shl ecx, 16
    or r11d, ecx

.remove_short_candidates:
    test r11d, r11d
    jz .remove_short_empty
    bsf ecx, r11d
    mov eax, r11d
    dec eax
    and r11d, eax
    lea r10, [r8 + rcx]
    mov rcx, qword [rsp]
    cmp qword [rbx + r10 * 8], rcx
    jne .remove_short_candidates
    lea rcx, [r14 + r10]
    mov byte [rcx], 1
    mov qword [rbx + r10 * 8], 1
    jmp .remove_true

.remove_short_empty:
    lea rax, [r14 + r8]
    movdqu xmm2, [rax]
    pcmpeqb xmm2, xmm0
    pmovmskb r10d, xmm2
    movdqu xmm3, [rax + 16]
    pcmpeqb xmm3, xmm0
    pmovmskb ecx, xmm3
    shl ecx, 16
    or r10d, ecx
    test r10d, r10d
    jnz .remove_false
    add r8, 32
    and r8, r13
    jmp .remove_short_loop

.remove_short_tail:
    mov rax, qword [rbx + r8 * 8]
    test rax, rax
    jz .remove_false
    mov rcx, qword [rsp]
    cmp rax, rcx
    jne .remove_short_tail_next
    lea rcx, [r14 + r8]
    mov byte [rcx], 1
    mov qword [rbx + r8 * 8], 1
    jmp .remove_true
.remove_short_tail_next:
    inc r8
    and r8, r13
    jmp .remove_short_tail

.remove_long_loop:
    lea rax, [r8 + 32]
    cmp rax, r12
    ja .remove_long_tail
    lea rax, [r14 + r8]

    movdqu xmm2, [rax]
    pcmpeqb xmm2, xmm1
    pmovmskb r11d, xmm2
    movdqu xmm3, [rax + 16]
    pcmpeqb xmm3, xmm1
    pmovmskb ecx, xmm3
    shl ecx, 16
    or r11d, ecx

.remove_long_candidates:
    test r11d, r11d
    jz .remove_long_empty
    bsf ecx, r11d
    mov eax, r11d
    dec eax
    and r11d, eax
    lea r10, [r8 + rcx]
    mov rax, qword [rbx + r10 * 8]
    cmp rax, 1
    je .remove_long_candidates
    mov rcx, rax
    shr rcx, 61
    and ecx, 7
    cmp ecx, 7
    jne .remove_long_candidates
    mov rcx, rax
    shr rcx, 32
    and ecx, 536870911
    cmp rcx, r15
    jne .remove_long_candidates
    lea rcx, [r12 + r10]
    cmp qword [rbx + rcx * 8], rdx
    jne .remove_long_candidates
    mov ecx, eax
    lea r9, [rdi + rcx]
    xor ecx, ecx
.remove_long_cmp8:
    lea rax, [rcx + 8]
    cmp rax, rdx
    ja .remove_long_cmp_tail
    mov rax, qword [r9 + rcx]
    cmp rax, qword [rsi + rcx]
    jne .remove_long_candidates
    add rcx, 8
    jmp .remove_long_cmp8
.remove_long_cmp_tail:
    cmp rcx, rdx
    jae .remove_long_hit
    mov al, byte [r9 + rcx]
    cmp al, byte [rsi + rcx]
    jne .remove_long_candidates
    inc rcx
    jmp .remove_long_cmp_tail
.remove_long_hit:
    lea rcx, [r14 + r10]
    mov byte [rcx], 1
    mov qword [rbx + r10 * 8], 1
    jmp .remove_true

.remove_long_empty:
    lea rax, [r14 + r8]
    movdqu xmm2, [rax]
    pcmpeqb xmm2, xmm0
    pmovmskb r10d, xmm2
    movdqu xmm3, [rax + 16]
    pcmpeqb xmm3, xmm0
    pmovmskb ecx, xmm3
    shl ecx, 16
    or r10d, ecx
    test r10d, r10d
    jnz .remove_false
    add r8, 32
    and r8, r13
    jmp .remove_long_loop

.remove_long_tail:
    mov rax, qword [rbx + r8 * 8]
    test rax, rax
    jz .remove_false
    cmp rax, 1
    je .remove_long_tail_next
    mov rcx, rax
    shr rcx, 61
    and ecx, 7
    cmp ecx, 7
    jne .remove_long_tail_next
    mov rcx, rax
    shr rcx, 32
    and ecx, 536870911
    cmp rcx, r15
    jne .remove_long_tail_next
    lea rcx, [r12 + r8]
    cmp qword [rbx + rcx * 8], rdx
    jne .remove_long_tail_next
    mov ecx, eax
    lea r9, [rdi + rcx]
    xor ecx, ecx
.remove_tail_cmp8:
    lea rax, [rcx + 8]
    cmp rax, rdx
    ja .remove_tail_cmp_tail
    mov rax, qword [r9 + rcx]
    cmp rax, qword [rsi + rcx]
    jne .remove_long_tail_next
    add rcx, 8
    jmp .remove_tail_cmp8
.remove_tail_cmp_tail:
    cmp rcx, rdx
    jae .remove_tail_hit
    mov al, byte [r9 + rcx]
    cmp al, byte [rsi + rcx]
    jne .remove_long_tail_next
    inc rcx
    jmp .remove_tail_cmp_tail
.remove_tail_hit:
    lea rcx, [r14 + r8]
    mov byte [rcx], 1
    mov qword [rbx + r8 * 8], 1
    jmp .remove_true
.remove_long_tail_next:
    inc r8
    and r8, r13
    jmp .remove_long_tail

.remove_true:
    mov eax, 1
    jmp .remove_done
.remove_false:
    xor eax, eax
.remove_done:
    add rsp, 8
    pop r15
    pop r14
    pop r13
    pop r12
    pop rbx
    ret
