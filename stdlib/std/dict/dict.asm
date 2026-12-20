; Hot-path probe helpers for std::dict.
;
; The arena layout matches dict.p: capacity words of hashes, value metadata,
; key starts and key lengths, then the key bytes at capacity*32 and the value
; bytes after the key area. All slot-indexed regions are 64-bit words.

; i64 dict_hash_string(const u8 *source, i64 length)
global dict_hash_string
dict_hash_string:
    mov rax, -3750763034362895579
    test rsi, rsi
    jz .done
    mov r8, 1099511628211
.loop:
    movzx edx, byte [rdi]
    xor rax, rdx
    imul rax, r8
    inc rdi
    dec rsi
    jnz .loop
.done:
    ret

; bool dict_key_equals(i64 *storage, i64 capacity, i64 slot,
;                      const u8 *source, i64 length)
global dict_key_equals
dict_key_equals:
    mov rax, rsi
    lea rax, [rax + rax * 2]
    shl rax, 3
    add rax, rdi
    lea r9, [rdx * 8]
    cmp qword [rax + r9], r8
    jne .false
    test r8, r8
    jz .true
    mov rax, rsi
    shl rax, 4
    add rax, rdi
    mov r10, qword [rax + r9]
    mov rax, rsi
    shl rax, 5
    add rax, rdi
    add rax, r10
    mov rsi, rax
    mov rdi, rcx
    mov rcx, r8
    repe cmpsb
    je .true
.false:
    xor eax, eax
    ret
.true:
    mov eax, 1
    ret

; i64 dict_find(i64 *storage, i64 capacity, const u8 *source, i64 length)
; Return the matching slot, or -1 when absent.
global dict_find
dict_find:
    push rbx
    push r12
    push r13
    push r14
    push r15
    mov rbx, rdi
    mov r12, rsi
    mov r13, rdx
    mov r14, rcx
    ; FNV-1a
    mov r15, -3750763034362895579
    mov rcx, r13
    mov rdx, r14
    test rdx, rdx
    jz .hash_done
    mov r8, 1099511628211
.hash_loop:
    movzx eax, byte [rcx]
    xor r15, rax
    imul r15, r8
    inc rcx
    dec rdx
    jnz .hash_loop
.hash_done:
    cmp r15, 0
    jne .check_minus_one
    mov r15, -2
    jmp .hash_ready
.check_minus_one:
    cmp r15, -1
    jne .hash_ready
    mov r15, -2
.hash_ready:
    lea r11, [r12 - 1]
    mov r9, r15
    and r9, r11
    xor r10d, r10d
.probe:
    mov rax, qword [rbx + r9 * 8]
    test rax, rax
    jz .not_found
    cmp rax, r15
    jne .next
    ; key length at storage[capacity * 3 + slot]
    mov rax, r12
    lea rax, [rax + rax * 2]
    shl rax, 3
    add rax, rbx
    cmp qword [rax + r9 * 8], r14
    jne .next
    test r14, r14
    jz .found
    ; key bytes at storage[capacity * 2 + slot] offset into keys
    mov rax, r12
    shl rax, 4
    add rax, rbx
    mov rdx, qword [rax + r9 * 8]
    mov rax, r12
    shl rax, 5
    add rax, rbx
    add rax, rdx
    mov rsi, rax
    mov rdi, r13
    mov rcx, r14
    repe cmpsb
    je .found
.next:
    inc r9
    and r9, r11
    inc r10
    cmp r10, r11
    jle .probe
.not_found:
    mov rax, -1
    jmp .ret
.found:
    mov rax, r9
.ret:
    pop r15
    pop r14
    pop r13
    pop r12
    pop rbx
    ret
