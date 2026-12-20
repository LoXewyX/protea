; Protea stable slot table (slab) for Linux x86-64 (NASM syntax).
;
; A slab stores i64 values in reusable slots and hands out 64-bit handles that
; stay valid across growth and slot reuse. A handle packs the slot index in the
; low 32 bits and a generation in the high 32 bits, so a handle to a removed
; slot is rejected instead of aliasing a later occupant.
;
; Header (64 bytes, 16-byte aligned):
;   +0  slots pointer
;   +8  slot capacity
;   +16 slots touched (high-water mark)
;   +24 free-list head (-1 when the list is empty)
;   +32 live entries
;   +40 next generation
;   +48..63 reserved
;
; Each slot is two i64 words: [value, generation]. A free slot stores the next
; free slot index in its value word and zero in its generation word, so reuse
; keeps memory bounded by the peak live count without tombstones, and scanning
; a generation word tells live from free.
;
; Storage comes from the shared static array pool. Growing the table extends
; the slot block in place while it is the newest reservation, so doubling costs
; neither a copy nor a second reservation; free() is a no-op because the pool is
; reclaimed at process exit.

bits 64
default rel

extern array_static_alloc
extern array_static_realloc

%define SLAB_HEADER_SIZE      64
%define SLAB_DEFAULT_CAPACITY 8
; Capacity must keep capacity * 16 inside a positive i64 and the generation
; shift space: 2^59 slots is far beyond the usable pool size.
%define SLAB_MAX_CAPACITY     0x07ffffffffffffff

section .rodata
slab_null_error:  db "slab: null table", 0
; Read-only probe header used by inlined loops when the table pointer is null:
; touched=0 rejects every get/remove slot and free_head=-1 rejects insert, so
; the inline fast path always falls to the slow block, which calls the runtime
; with the original null table. The slots pointer is never dereferenced.
align 8
global protea_slab_null_probe
protea_slab_null_probe:
    dq 0, 0, 0, -1, 0, 0, 0, 0
slab_slot_error:  db "slab: slot out of range", 0
slab_stale_error: db "slab: stale handle", 0

section .text

; RDI=initial slot capacity (0 selects the default). RAX=table or NULL when the
; static pool cannot serve it.
global protea_slab_new
protea_slab_new:
    push r12
    push r13
    test rdi, rdi
    js .new_fail
    jnz .new_positive
    mov rdi, SLAB_DEFAULT_CAPACITY
.new_positive:
    mov r12, rdi
    mov rax, r12
    shl rax, 4
    shr rax, 4
    cmp rax, r12
    jne .new_fail
    mov rdi, SLAB_HEADER_SIZE
    call array_static_alloc
    test rax, rax
    jz .new_fail
    mov r13, rax
    mov rdi, r12
    shl rdi, 4
    call array_static_alloc
    test rax, rax
    jz .new_fail
    mov [r13], rax                  ; slots
    mov [r13 + 8], r12              ; capacity
    mov qword [r13 + 16], 0         ; slots touched
    mov qword [r13 + 24], -1        ; free-list head
    mov qword [r13 + 32], 0         ; live entries
    mov qword [r13 + 40], 1         ; next generation
    mov rax, r13
    pop r13
    pop r12
    ret
.new_fail:
    xor eax, eax
    pop r13
    pop r12
    ret

; RDI=table, RSI=value. RAX=handle, or 0 when the table is null or the pool
; cannot grow it.
global protea_slab_insert
protea_slab_insert:
    test rdi, rdi
    jz .insert_zero
    mov r8, [rdi + 24]              ; free-list head
    test r8, r8
    js .insert_fresh
    ; Reuse path: leaf, no stack traffic, so a churning caller pays only the
    ; call itself.
    mov r9, [rdi]
    mov rcx, r8
    shl rcx, 4
    add rcx, r9                     ; reclaimed slot words
    mov rax, [rcx]                  ; next free slot
    mov [rdi + 24], rax
    mov [rcx], rsi                  ; value
    mov rdx, [rdi + 40]
    mov [rcx + 8], rdx              ; generation
    inc qword [rdi + 40]
    shl rdx, 32
    or rdx, r8
    inc qword [rdi + 32]
    mov rax, rdx
    ret
.insert_fresh:
    mov r8, [rdi + 16]              ; slots touched
    cmp r8, [rdi + 8]
    jb .insert_take
    ; Growth runs once per doubling, so it may spill.
    mov rax, [rdi + 8]
    shl rax, 1
    js .insert_zero
    mov r11, SLAB_MAX_CAPACITY
    cmp rax, r11                    ; unsigned: rejects wrapped capacity
    ja .insert_zero
    push rax                        ; new capacity
    push rdi                        ; table
    push rsi                        ; value
    push r8                         ; slot index
    shl rax, 4                      ; new slot bytes
    mov rdi, rax
    mov rsi, [rsp + 16]             ; table
    mov rdx, [rsi + 8]
    shl rdx, 4                      ; old slot bytes
    mov rsi, [rsi]
    call array_static_realloc
    mov r10, [rsp + 16]             ; table
    test rax, rax
    jz .insert_grow_fail
    cmp rax, [r10]
    je .insert_grow_installed
    ; The block was not the newest reservation, so the pool handed back a
    ; fresh one and the live slots move with it.
    mov rdx, rax
    mov rdi, rax
    mov rsi, [r10]
    mov rcx, [r10 + 8]
    shl rcx, 4
    cld
    rep movsb
    mov rax, rdx
.insert_grow_installed:
    mov [r10], rax
    mov rax, [rsp + 24]             ; new capacity
    mov [r10 + 8], rax
    mov r8, [rsp]                   ; slot index
    mov rsi, [rsp + 8]              ; value
    mov rdi, r10
    add rsp, 32
.insert_take:
    mov r9, [rdi]
    mov rcx, r8
    shl rcx, 4
    add rcx, r9
    mov [rcx], rsi
    mov rdx, [rdi + 40]
    mov [rcx + 8], rdx
    inc qword [rdi + 40]
    lea r10, [r8 + 1]
    mov [rdi + 16], r10
    inc qword [rdi + 32]
    shl rdx, 32
    or rdx, r8
    mov rax, rdx
    ret
.insert_grow_fail:
    add rsp, 32
.insert_zero:
    xor eax, eax
    ret

; RDI=table, RSI=handle. RAX=value, RDX=error (null on success).
global protea_slab_get
protea_slab_get:
    test rdi, rdi
    jz .get_null
    mov rax, rsi
    shr rax, 32
    jz .get_stale
    mov r8d, esi
    cmp r8, [rdi + 16]
    jae .get_stale
    mov r9, [rdi]
    mov rcx, r8
    shl rcx, 4
    add rcx, r9
    cmp [rcx + 8], rax
    jne .get_stale
    mov rax, [rcx]
    xor edx, edx
    ret
.get_null:
    xor eax, eax
    lea rdx, [rel slab_null_error]
    ret
.get_stale:
    xor eax, eax
    lea rdx, [rel slab_stale_error]
    ret

; RDI=table, RSI=handle. RAX=removed value, RDX=error (null on success).
global protea_slab_remove
protea_slab_remove:
    test rdi, rdi
    jz .remove_null
    mov rax, rsi
    shr rax, 32
    jz .remove_stale
    mov r8d, esi
    cmp r8, [rdi + 16]
    jae .remove_stale
    mov r9, [rdi]
    mov rcx, r8
    shl rcx, 4
    add rcx, r9
    cmp [rcx + 8], rax
    jne .remove_stale
    mov rax, [rcx]                  ; removed value
    mov rdx, [rdi + 24]
    mov [rcx], rdx                  ; link the slot into the free list
    mov [rdi + 24], r8
    mov qword [rcx + 8], 0          ; free marker invalidates the handle
    dec qword [rdi + 32]
    xor edx, edx
    ret
.remove_null:
    xor eax, eax
    lea rdx, [rel slab_null_error]
    ret
.remove_stale:
    xor eax, eax
    lea rdx, [rel slab_stale_error]
    ret

; RDI=table, RSI=handle, RDX=value. RAX=error (null on success).
global protea_slab_set
protea_slab_set:
    test rdi, rdi
    jz .set_null
    mov r8, rsi
    shr r8, 32
    jz .set_stale
    mov r9d, esi
    cmp r9, [rdi + 16]
    jae .set_stale
    mov r10, [rdi]
    mov rcx, r9
    shl rcx, 4
    add rcx, r10
    cmp [rcx + 8], r8
    jne .set_stale
    mov [rcx], rdx
    xor eax, eax
    ret
.set_null:
    lea rax, [rel slab_null_error]
    ret
.set_stale:
    lea rax, [rel slab_stale_error]
    ret

; RDI=table, RSI=handle. EAX=bool.
global protea_slab_contains
protea_slab_contains:
    test rdi, rdi
    jz .contains_false
    mov r8d, esi
    cmp r8, [rdi + 16]
    jae .contains_false
    mov r9, [rdi]
    mov rcx, r8
    shl rcx, 4
    add rcx, r9
    mov rax, rsi
    shr rax, 32
    jz .contains_false
    cmp [rcx + 8], rax
    sete al
    movzx eax, al
    ret
.contains_false:
    xor eax, eax
    ret

; RDI=table. RAX=live entries.
global protea_slab_len
protea_slab_len:
    test rdi, rdi
    jz .len_zero
    mov rax, [rdi + 32]
    ret
.len_zero:
    xor eax, eax
    ret

; RDI=table. RAX=slot capacity.
global protea_slab_capacity
protea_slab_capacity:
    test rdi, rdi
    jz .capacity_zero
    mov rax, [rdi + 8]
    ret
.capacity_zero:
    xor eax, eax
    ret

; RDI=table. RAX=slots touched so far (the range a dense scan must cover).
global protea_slab_slot_count
protea_slab_slot_count:
    test rdi, rdi
    jz .slot_count_zero
    mov rax, [rdi + 16]
    ret
.slot_count_zero:
    xor eax, eax
    ret

; RDI=table, RSI=slot index. RAX=value, RDX=error (null on success). A free or
; out-of-range slot reports an error, so a dense scan can skip empty slots.
global protea_slab_value_at
protea_slab_value_at:
    test rdi, rdi
    jz .value_at_null
    test rsi, rsi
    js .value_at_range
    cmp rsi, [rdi + 16]
    jae .value_at_range
    mov r8, [rdi]
    mov rcx, rsi
    shl rcx, 4
    add rcx, r8
    cmp qword [rcx + 8], 0
    je .value_at_range
    mov rax, [rcx]
    xor edx, edx
    ret
.value_at_null:
    xor eax, eax
    lea rdx, [rel slab_null_error]
    ret
.value_at_range:
    xor eax, eax
    lea rdx, [rel slab_slot_error]
    ret

; RDI=table. Drops every entry and keeps the current slot capacity. Handles
; issued before the clear keep their old generation and are rejected because
; new insertions draw from the monotonically increasing generation counter.
global protea_slab_clear
protea_slab_clear:
    test rdi, rdi
    jz .clear_done
    mov qword [rdi + 16], 0
    mov qword [rdi + 24], -1
    mov qword [rdi + 32], 0
.clear_done:
    ret

; RDI=table. The static pool is reclaimed at process exit, so free only marks
; the end of use, exactly like array_free and channel_free.
global protea_slab_free
protea_slab_free:
    ret
