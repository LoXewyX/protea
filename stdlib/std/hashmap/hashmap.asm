; Hot-path probe helpers for std::hashmap.
;
; The slot table layout matches hashmap.p: 32 bytes per slot,
;   [0] full hash (0 empty, -1 tombstone)
;   [1] value
;   [2] key length
;   [3] key bytes inline (<= 8) or key pointer
; The string ABI passes &str as pointer then length in two registers.

; i64 hashmap_hash_string(const u8 *source, i64 length)
; FNV-1a over the key bytes.
global hashmap_hash_string
hashmap_hash_string:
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

; bool hashmap_key_equals(i64 *slots, i64 slot, const u8 *source, i64 length)
global hashmap_key_equals
hashmap_key_equals:
    shl rsi, 5
    add rdi, rsi
    cmp qword [rdi + 16], rcx
    jne .false
    test rcx, rcx
    jz .true
    cmp rcx, 8
    ja .long
    lea rsi, [rdi + 24]
    mov rdi, rdx
    repe cmpsb
    je .true
.false:
    xor eax, eax
    ret
.true:
    mov eax, 1
    ret
.long:
    mov rsi, qword [rdi + 24]
    mov rdi, rdx
    repe cmpsb
    je .true
    jmp .false

; i64 hashmap_find(i64 *slots, i64 mask, const u8 *source, i64 length)
; Return the matching slot, or -1 when absent.
;
; Every register here is caller-saved: the probe is the hottest code in the
; table, and five push/pop pairs per call cost more than the registers save.
;   rdi = slots   rdx = mask   rsi = source   r8 = length
;   r9  = hash    r10 = slot   rax = slot address   r11 = slot key bytes
; The key compare used `repe cmpsb`, which needs RDI, RSI and RCX at once and
; short keys ("k0".."k9999") pay its start-up cost on every candidate; it now
; walks 4 bytes at a time and finishes the tail byte by byte, indexing from
; RSI and from the slot key without moving either base.
global hashmap_find
hashmap_find:
    mov r8, rcx             ; length
    mov rcx, rdx            ; source, until the mask is in RDX
    mov rdx, rsi            ; mask
    mov rsi, rcx            ; source
    ; FNV-1a over the key bytes.
    mov r9, -3750763034362895579
    mov rcx, rsi
    mov r11, r8
    test r11, r11
    jz .hash_done
    mov r10, 1099511628211
.hash_loop:
    movzx eax, byte [rcx]
    xor r9, rax
    imul r9, r10
    inc rcx
    dec r11
    jnz .hash_loop
.hash_done:
    cmp r9, 0
    jne .check_minus_one
    mov r9, -2
    jmp .hash_ready
.check_minus_one:
    cmp r9, -1
    jne .hash_ready
    mov r9, -2
.hash_ready:
    mov r10, r9             ; starting slot, also the slot the probe walks
    and r10, rdx
.probe:
    mov rax, r10
    shl rax, 5
    add rax, rdi            ; slot address
    mov r11, qword [rax]
    test r11, r11
    jz .not_found
    cmp r11, r9
    jne .next
    mov r11, qword [rax + 16]
    cmp r11, r8
    jne .next
    test r8, r8
    jz .found
    lea r11, [rax + 24]     ; key bytes inline, or the pointer for long keys
    cmp r8, 8
    jbe .compare
    mov r11, qword [rax + 24]
.compare:
    xor eax, eax            ; byte offset into the key
.compare_word:
    lea rcx, [rax + 4]
    cmp rcx, r8
    ja .compare_bytes
    mov ecx, dword [rsi + rax]
    cmp ecx, dword [r11 + rax]
    jne .next
    add rax, 4
    jmp .compare_word
.compare_bytes:
    cmp rax, r8
    jae .found
.compare_byte:
    mov cl, byte [rsi + rax]
    cmp cl, byte [r11 + rax]
    jne .next
    inc rax
    cmp rax, r8
    jb .compare_byte
.found:
    mov rax, r10
    ret
.next:
    inc r10
    and r10, rdx
    ; A full lap without an empty slot means the key is absent; comparing
    ; against the starting slot avoids keeping a separate probe counter.
    mov rax, r9
    and rax, rdx
    cmp r10, rax
    jne .probe
.not_found:
    mov rax, -1
    ret
