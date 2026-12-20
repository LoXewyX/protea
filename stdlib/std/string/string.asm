; Efficient UTF-8 string builders built on the byte dynamic-array layout.
; Handles are owned i8[] arrays; append operations borrow and mutate a builder.

bits 64
default rel

extern array_new_i8
extern array_append_bytes
extern array_free

section .rodata
string_true: db "true"
string_false: db "false"
string_replacement: db 0xef, 0xbf, 0xbd

; The two characters of every value below 100, in order: `string_append_i64`
; turns a remainder into its two digits with one 16-bit load instead of two
; more multiply-and-subtract steps.
align 2
string_digit_pairs:
%assign string_digit 0
%rep 100
    db '0' + string_digit / 10, '0' + string_digit % 10
    %assign string_digit string_digit + 1
%endrep

section .bss
alignb 1
; 0 = not detected, 1 = unavailable, 2 = available. Written only with the
; same value by racing threads, so the checks need no lock.
string_avx2_flag: resb 1
string_erms_flag: resb 1

section .text
global string_new
global string_bytes_move
global string_from_str
global string_as_str
global string_str_as_ptr
global string_str_byte_len
global string_str_is_empty
global string_str_starts_with
global string_str_contains
global string_str_ends_with
global string_str_trim_ascii
global string_str_slice_span
global string_str_strip_prefix
global string_str_strip_suffix
global string_str_eq_ignore_ascii_case
global string_str_find_substring
global string_str_rfind_substring
global string_str_count_substring
global string_str_is_ascii
global string_str_contains_ascii_whitespace
global string_concat
global string_append_str
global string_append_range
global string_truncate
global string_append_i64
global string_append_bool
global string_append_char
global string_append_error

; capacity -> i8[]
string_new:
    jmp array_new_i8

; Detect AVX2 once: CPUID leaf 7 EBX bit 5, after checking OSXSAVE/AVX and
; that XCR0 actually saves the YMM state (otherwise AVX instructions fault).
string_detect_avx2:
    push rbx
    mov eax, 0
    cpuid
    cmp eax, 7
    jb .detect_no
    mov eax, 1
    cpuid
    mov eax, ecx
    and eax, 0x18000000
    cmp eax, 0x18000000
    jne .detect_no
    xor ecx, ecx
    xgetbv
    and eax, 6
    cmp eax, 6
    jne .detect_no
    mov eax, 7
    xor ecx, ecx
    cpuid
    test ebx, 0x20
    jz .detect_no
    mov byte [rel string_avx2_flag], 2
    pop rbx
    ret
.detect_no:
    mov byte [rel string_avx2_flag], 1
    pop rbx
    ret

; Detect ERMS once: CPUID leaf 7 EBX bit 9 means `rep movsb` uses the fast
; string engine. It is the best copy for large, non-overlapping ranges, but
; its block engine degrades badly when source and destination overlap, so it
; is never used for a shifted tail.
string_detect_erms:
    push rbx
    mov eax, 0
    cpuid
    cmp eax, 7
    jb .erms_no
    mov eax, 7
    xor ecx, ecx
    cpuid
    test ebx, 0x200
    jz .erms_no
    mov byte [rel string_erms_flag], 2
    pop rbx
    ret
.erms_no:
    mov byte [rel string_erms_flag], 1
    pop rbx
    ret

; (destination: *u8, source: *u8, count: i64) -> void. Forward copy for
; overlapping ranges where destination < source (a tail shifted left).
; Writes stay behind the read cursor, so a forward copy is safe for any
; overlap in this direction. Large non-overlapping copies use `rep movsb`
; with ERMS; AVX2 moves 128 bytes per iteration for overlapping tails; SSE2
; is the portable fallback.
string_bytes_move:
    cmp byte [rel string_avx2_flag], 0
    jne .check_erms
    push rdx
    call string_detect_avx2
    pop rdx
.check_erms:
    cmp byte [rel string_erms_flag], 0
    jne .bytes_move_known
    push rdx
    call string_detect_erms
    pop rdx
.bytes_move_known:
    cmp byte [rel string_erms_flag], 2
    jne .check_avx2
    cmp rdx, 1024
    jb .check_avx2
    mov rax, rsi
    sub rax, rdi
    cmp rax, rdx
    jb .check_avx2
    mov rcx, rdx
    rep movsb
    ret
.check_avx2:
    cmp byte [rel string_avx2_flag], 2
    jne .bytes_move_sse
    jmp .bytes_move_avx2_entry
.bytes_move_sse:
    mov r8, rdx
    shr r8, 6
    jz .bytes_move_small
.bytes_move_block:
    movdqu xmm0, [rsi]
    movdqu xmm1, [rsi + 16]
    movdqu xmm2, [rsi + 32]
    movdqu xmm3, [rsi + 48]
    movdqu [rdi], xmm0
    movdqu [rdi + 16], xmm1
    movdqu [rdi + 32], xmm2
    movdqu [rdi + 48], xmm3
    add rsi, 64
    add rdi, 64
    dec r8
    jnz .bytes_move_block
    and rdx, 63
    jmp .bytes_move_small

.bytes_move_avx2_entry:
    mov r8, rdx
    shr r8, 7
    jz .bytes_move_avx2_remainder
.bytes_move_avx2_block:
    vmovdqu ymm0, [rsi]
    vmovdqu ymm1, [rsi + 32]
    vmovdqu ymm2, [rsi + 64]
    vmovdqu ymm3, [rsi + 96]
    vmovdqu [rdi], ymm0
    vmovdqu [rdi + 32], ymm1
    vmovdqu [rdi + 64], ymm2
    vmovdqu [rdi + 96], ymm3
    add rsi, 128
    add rdi, 128
    dec r8
    jnz .bytes_move_avx2_block
    and rdx, 127
.bytes_move_avx2_remainder:
    test rdx, 64
    jz .bytes_move_avx2_32
    vmovdqu ymm0, [rsi]
    vmovdqu ymm1, [rsi + 32]
    vmovdqu [rdi], ymm0
    vmovdqu [rdi + 32], ymm1
    add rsi, 64
    add rdi, 64
    and rdx, 63
.bytes_move_avx2_32:
    test rdx, 32
    jz .bytes_move_avx2_done
    vmovdqu ymm0, [rsi]
    vmovdqu [rdi], ymm0
    add rsi, 32
    add rdi, 32
    and rdx, 31
.bytes_move_avx2_done:
    vzeroupper
    jmp .bytes_move_small

.bytes_move_small:
    mov rcx, rdx
    shr rcx, 4
    jz .bytes_move_tail
.bytes_move_16:
    movdqu xmm0, [rsi]
    movdqu [rdi], xmm0
    add rsi, 16
    add rdi, 16
    dec rcx
    jnz .bytes_move_16
.bytes_move_tail:
    mov rcx, rdx
    and rcx, 15
    rep movsb
    ret

; (value: &str) -> i8[]. Copy a borrowed UTF-8 slice into owned storage.
string_from_str:
    push rbp
    mov rbp, rsp
    push r12
    sub rsp, 24
    mov qword [rbp - 16], rdi
    mov qword [rbp - 24], rsi
    mov rdi, rsi
    call array_new_i8
    test rax, rax
    jz .from_str_done
    mov r12, rax
    mov rdi, r12
    mov rsi, qword [rbp - 16]
    mov rdx, qword [rbp - 24]
    call array_append_bytes
    test eax, eax
    jnz .from_str_success
    mov rdi, r12
    call array_free
    xor eax, eax
    jmp .from_str_done
.from_str_success:
    mov rax, r12
.from_str_done:
    add rsp, 24
    pop r12
    pop rbp
    ret

; (self: i8[]) -> &str. Return the owned buffer's data pointer and byte length.
string_as_str:
    test rdi, rdi
    jz .as_str_empty
    mov rax, qword [rdi + 16]
    mov rdx, qword [rdi]
    ret
.as_str_empty:
    xor eax, eax
    xor edx, edx
    ret

; (&str) -> *i8. The slice data pointer is the first ABI component.
string_str_as_ptr:
    mov rax, rdi
    ret

; (*i8, i64) -> &str. Assemble a borrowed text view from a pointer and a
; length. The caller guarantees both describe initialized UTF-8 bytes.
global string_str_from_parts
string_str_from_parts:
    mov rax, rdi
    mov rdx, rsi
    ret

; (&str) -> i64. Return the UTF-8 byte length.
string_str_byte_len:
    mov rax, rsi
    ret

; (&str) -> bool. The second ABI component is the UTF-8 byte length.
string_str_is_empty:
    test rsi, rsi
    sete al
    movzx eax, al
    ret

; (value: &str, prefix: &str) -> bool.
; ABI: value=(rdi,rsi), prefix=(rdx,rcx).
string_str_starts_with:
    cmp rcx, rsi
    ja .starts_with_false
    xor r8d, r8d
.starts_with_loop:
    cmp r8, rcx
    jae .starts_with_true
    mov al, byte [rdi + r8]
    cmp al, byte [rdx + r8]
    jne .starts_with_false
    inc r8
    jmp .starts_with_loop
.starts_with_true:
    mov eax, 1
    ret
.starts_with_false:
    xor eax, eax
    ret

; (value: &str, needle: &str) -> bool.
; ABI: value=(rdi,rsi), needle=(rdx,rcx). Empty needle is always contained.
string_str_contains:
    test rcx, rcx
    jz .contains_true
    cmp rcx, rsi
    ja .contains_false
    mov r8, rsi
    sub r8, rcx
    xor r9d, r9d
.contains_outer:
    cmp r9, r8
    ja .contains_false
    xor r10d, r10d
.contains_inner:
    cmp r10, rcx
    jae .contains_true
    lea r11, [r9 + r10]
    mov al, byte [rdi + r11]
    cmp al, byte [rdx + r10]
    jne .contains_next
    inc r10
    jmp .contains_inner
.contains_next:
    inc r9
    jmp .contains_outer
.contains_true:
    mov eax, 1
    ret
.contains_false:
    xor eax, eax
    ret

; (&str, i64, i64) -> &str. Borrow bytes in [start, end), clamping both
; bounds so callers cannot form a view outside the source.
; ABI: self=(rdi,rsi), start=rdx, end=rcx; result=(rax,rdx).
string_str_slice_span:
    test rdx, rdx
    jns .slice_span_start_ok
    xor edx, edx
.slice_span_start_ok:
    cmp rcx, rsi
    jle .slice_span_end_ok
    mov rcx, rsi
.slice_span_end_ok:
    cmp rdx, rcx
    jle .slice_span_ordered
    mov rcx, rdx
.slice_span_ordered:
    lea rax, [rdi + rdx]
    sub rcx, rdx
    mov rdx, rcx
    ret

; (value: &str, suffix: &str) -> bool.
; ABI: value=(rdi,rsi), suffix=(rdx,rcx).
string_str_ends_with:
    cmp rcx, rsi
    ja .ends_with_false
    mov r8, rsi
    sub r8, rcx
    xor r9d, r9d
.ends_with_loop:
    cmp r9, rcx
    jae .ends_with_true
    lea r10, [r8 + r9]
    mov al, byte [rdi + r10]
    cmp al, byte [rdx + r9]
    jne .ends_with_false
    inc r9
    jmp .ends_with_loop
.ends_with_true:
    mov eax, 1
    ret
.ends_with_false:
    xor eax, eax
    ret

; (&str) -> &str. Trim ASCII whitespace bytes from both ends.
; Whitespace set: HT, LF, VT, FF, CR, and SPACE.
; (&str, &str) -> &str. Remove matching prefix; otherwise return self.
; ABI: self=(rdi,rsi), prefix=(rdx,rcx); result=(rax,rdx).
string_str_strip_prefix:
    cmp rcx, rsi
    ja .strip_prefix_unchanged
    xor r8d, r8d
.strip_prefix_compare:
    cmp r8, rcx
    jae .strip_prefix_match
    mov al, byte [rdi + r8]
    cmp al, byte [rdx + r8]
    jne .strip_prefix_unchanged
    inc r8
    jmp .strip_prefix_compare
.strip_prefix_match:
    add rdi, rcx
    sub rsi, rcx
.strip_prefix_unchanged:
    mov rax, rdi
    mov rdx, rsi
    ret

; (&str, &str) -> &str. Remove matching suffix; otherwise return self.
; ABI: self=(rdi,rsi), suffix=(rdx,rcx); result=(rax,rdx).
string_str_strip_suffix:
    cmp rcx, rsi
    ja .strip_suffix_unchanged
    mov r8, rsi
    sub r8, rcx
    xor r9d, r9d
.strip_suffix_compare:
    cmp r9, rcx
    jae .strip_suffix_match
    lea r10, [r8 + r9]
    mov al, byte [rdi + r10]
    cmp al, byte [rdx + r9]
    jne .strip_suffix_unchanged
    inc r9
    jmp .strip_suffix_compare
.strip_suffix_match:
    mov rsi, r8
.strip_suffix_unchanged:
    mov rax, rdi
    mov rdx, rsi
    ret

string_str_trim_ascii:
    test rsi, rsi
    jz .trim_ascii_done
.trim_ascii_leading:
    test rsi, rsi
    jz .trim_ascii_done
    movzx eax, byte [rdi]
    cmp eax, 32
    je .trim_ascii_drop_leading
    cmp eax, 9
    jb .trim_ascii_trailing
    cmp eax, 13
    ja .trim_ascii_trailing
.trim_ascii_drop_leading:
    inc rdi
    dec rsi
    jmp .trim_ascii_leading
.trim_ascii_trailing:
    test rsi, rsi
    jz .trim_ascii_done
    lea r8, [rdi + rsi - 1]
    movzx eax, byte [r8]
    cmp eax, 32
    je .trim_ascii_drop_trailing
    cmp eax, 9
    jb .trim_ascii_done
    cmp eax, 13
    ja .trim_ascii_done
.trim_ascii_drop_trailing:
    dec rsi
    jmp .trim_ascii_trailing
.trim_ascii_done:
    mov rax, rdi
    mov rdx, rsi
    ret

; (&str, &str) -> bool. ASCII-only case folding, bytes >= 0x80 unchanged.
; ABI: self=(rdi,rsi), other=(rdx,rcx).
string_str_eq_ignore_ascii_case:
    cmp rsi, rcx
    jne .eq_ascii_case_false
    xor r8d, r8d
.eq_ascii_case_loop:
    cmp r8, rsi
    jae .eq_ascii_case_true
    movzx eax, byte [rdi + r8]
    movzx r9d, byte [rdx + r8]
    cmp eax, 'A'
    jb .eq_ascii_case_left_ready
    cmp eax, 'Z'
    ja .eq_ascii_case_left_ready
    add eax, 32
.eq_ascii_case_left_ready:
    cmp r9d, 'A'
    jb .eq_ascii_case_right_ready
    cmp r9d, 'Z'
    ja .eq_ascii_case_right_ready
    add r9d, 32
.eq_ascii_case_right_ready:
    cmp eax, r9d
    jne .eq_ascii_case_false
    inc r8
    jmp .eq_ascii_case_loop
.eq_ascii_case_true:
    mov eax, 1
    ret
.eq_ascii_case_false:
    xor eax, eax
    ret

; (&str, &str) -> i64. Return first byte offset, or -1 if absent.
; Empty needle matches at offset 0. ABI: haystack=(rdi,rsi), needle=(rdx,rcx).
string_str_find_substring:
    test rcx, rcx
    jz .find_substring_zero
    cmp rcx, rsi
    ja .find_substring_missing
    mov r8, rsi
    sub r8, rcx
    xor r9d, r9d
.find_substring_outer:
    cmp r9, r8
    ja .find_substring_missing
    xor r10d, r10d
.find_substring_inner:
    cmp r10, rcx
    jae .find_substring_found
    lea r11, [r9 + r10]
    mov al, byte [rdi + r11]
    cmp al, byte [rdx + r10]
    jne .find_substring_next
    inc r10
    jmp .find_substring_inner
.find_substring_next:
    inc r9
    jmp .find_substring_outer
.find_substring_found:
    mov rax, r9
    ret
.find_substring_zero:
    xor eax, eax
    ret
.find_substring_missing:
    mov rax, -1
    ret

; (&str, &str) -> i64. Return last matching byte offset, or -1 if absent.
; Empty needle matches at the end of the haystack.
; ABI: haystack=(rdi,rsi), needle=(rdx,rcx).
string_str_rfind_substring:
    test rcx, rcx
    jz .rfind_substring_empty
    cmp rcx, rsi
    ja .rfind_substring_missing
    mov r8, rsi
    sub r8, rcx
    mov r9, r8
.rfind_substring_outer:
    xor r10d, r10d
.rfind_substring_inner:
    cmp r10, rcx
    jae .rfind_substring_found
    lea r11, [r9 + r10]
    mov al, byte [rdi + r11]
    cmp al, byte [rdx + r10]
    jne .rfind_substring_next
    inc r10
    jmp .rfind_substring_inner
.rfind_substring_next:
    test r9, r9
    jz .rfind_substring_missing
    dec r9
    jmp .rfind_substring_outer
.rfind_substring_found:
    mov rax, r9
    ret
.rfind_substring_empty:
    mov rax, rsi
    ret
.rfind_substring_missing:
    mov rax, -1
    ret

; (&str, &str) -> i64. Count non-overlapping occurrences.
; Empty needle occurs at every byte boundary: haystack length + 1.
; ABI: haystack=(rdi,rsi), needle=(rdx,rcx).
string_str_count_substring:
    test rcx, rcx
    jnz .count_substring_nonempty
    lea rax, [rsi + 1]
    ret
.count_substring_nonempty:
    cmp rcx, rsi
    ja .count_substring_zero
    mov r8, rsi
    sub r8, rcx
    xor r9d, r9d
    xor r10d, r10d
.count_substring_outer:
    cmp r10, r8
    ja .count_substring_done
    xor r11d, r11d
.count_substring_inner:
    cmp r11, rcx
    jae .count_substring_match
    lea rax, [r10 + r11]
    mov al, byte [rdi + rax]
    cmp al, byte [rdx + r11]
    jne .count_substring_next
    inc r11
    jmp .count_substring_inner
.count_substring_match:
    inc r9
    add r10, rcx
    jmp .count_substring_outer
.count_substring_next:
    inc r10
    jmp .count_substring_outer
.count_substring_done:
    mov rax, r9
    ret
.count_substring_zero:
    xor eax, eax
    ret

; (&str) -> bool. True iff every byte is ASCII (< 0x80).
; ABI: view=(rdi,rsi), result in al.
string_str_is_ascii:
    xor r8d, r8d
.is_ascii_loop:
    cmp r8, rsi
    jae .is_ascii_yes
    test byte [rdi + r8], 0x80
    jnz .is_ascii_no
    inc r8
    jmp .is_ascii_loop
.is_ascii_yes:
    mov eax, 1
    ret
.is_ascii_no:
    xor eax, eax
    ret

; (&str) -> bool. True iff any ASCII whitespace byte is present.
; Whitespace is HT, LF, VT, FF, CR, or SPACE.
string_str_contains_ascii_whitespace:
    xor r8d, r8d
.contains_ascii_ws_loop:
    cmp r8, rsi
    jae .contains_ascii_ws_no
    mov al, byte [rdi + r8]
    cmp al, 9
    je .contains_ascii_ws_yes
    cmp al, 10
    je .contains_ascii_ws_yes
    cmp al, 11
    je .contains_ascii_ws_yes
    cmp al, 12
    je .contains_ascii_ws_yes
    cmp al, 13
    je .contains_ascii_ws_yes
    cmp al, 32
    je .contains_ascii_ws_yes
    inc r8
    jmp .contains_ascii_ws_loop
.contains_ascii_ws_yes:
    mov eax, 1
    ret
.contains_ascii_ws_no:
    xor eax, eax
    ret

; (left: &str, right: &str) -> i8[]. Allocate once for both slices.
string_concat:
    push rbp
    mov rbp, rsp
    push r12
    sub rsp, 40
    mov qword [rbp - 16], rdi
    mov qword [rbp - 24], rsi
    mov qword [rbp - 32], rdx
    mov qword [rbp - 40], rcx
    mov rax, rsi
    add rax, rcx
    jc .concat_fail
    test rax, rax
    js .concat_fail
    mov rdi, rax
    call array_new_i8
    test rax, rax
    jz .concat_fail
    mov r12, rax
    mov rdi, r12
    mov rsi, qword [rbp - 16]
    mov rdx, qword [rbp - 24]
    call array_append_bytes
    test eax, eax
    jz .concat_free_fail
    mov rdi, r12
    mov rsi, qword [rbp - 32]
    mov rdx, qword [rbp - 40]
    call array_append_bytes
    test eax, eax
    jz .concat_free_fail
    mov rax, r12
    jmp .concat_done
.concat_free_fail:
    mov rdi, r12
    call array_free
.concat_fail:
    xor eax, eax
.concat_done:
    add rsp, 40
    pop r12
    pop rbp
    ret

; (builder: i8[], value: &str) -> bool
string_append_str:
    jmp array_append_bytes

; (builder: i8[], source: &str, start: i64, end: i64) -> bool
; Copies the half-open byte range [start, end) of `source` into `builder`
; without allocating a temporary string. Out-of-range spans are rejected.
string_append_range:
    test rcx, rcx
    js .append_range_fail
    cmp r8, rcx
    jl .append_range_fail
    cmp r8, rdx
    ja .append_range_fail
    add rsi, rcx
    mov rdx, r8
    sub rdx, rcx
    jmp array_append_bytes
.append_range_fail:
    xor eax, eax
    ret

; (builder: i8[], length: i64) -> bool
; Keeps the first `length` bytes. Rejects negative or longer lengths.
string_truncate:
    test rdi, rdi
    jz .truncate_fail
    test rsi, rsi
    js .truncate_fail
    cmp rsi, qword [rdi]
    ja .truncate_fail
    mov qword [rdi], rsi
    mov eax, 1
    ret
.truncate_fail:
    xor eax, eax
    ret

; (builder: i8[], value: i64) -> bool. Handles INT64_MIN without overflow.
;
; The digits cost one chain of `mul`-then-shift each, so the loop emits two
; digits per step and takes them from `string_digit_pairs`. A quotient by 100
; has no exact 64-bit reciprocal, but it has one in 32 bits
; (`0x51EB851F`, `shr edx, 5`, exact for every unsigned 32-bit input), so the
; rare value at or above 2^32 is peeled one digit at a time with the exact
; 64-bit reciprocal of ten and the fast loop then finishes it. The builder
; stays in RDI throughout: the loop only borrows RAX, RCX, RDX, R9, R10 and
; R11, so no callee-saved register needs saving.
string_append_i64:
    push rbp
    mov rbp, rsp
    sub rsp, 32
    mov rax, rsi
    xor r8d, r8d
    test rax, rax
    jns .append_i64_digits
    mov r8b, 1
    neg rax
.append_i64_digits:
    lea rsi, [rbp - 9]
    lea r11, [rel string_digit_pairs]
    mov r10, rax
    shr r10, 32
    jz .append_i64_pairs
    ; Divide by ten with the reciprocal instead of `div`: the 64-bit divide is
    ; 20-40 cycles per digit and dominates a ten-digit number. `mul` plus the
    ; shift is the exact unsigned quotient for every 64-bit input.
    mov r9, 0xCCCCCCCCCCCCCCCD
.append_i64_wide:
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
    mov r10, rax
    shr r10, 32
    jnz .append_i64_wide
.append_i64_pairs:
    mov r9, 0x51EB851F
.append_i64_pair:
    cmp rax, 100
    jb .append_i64_tail
    mov r10d, eax
    mul r9d
    shr edx, 5
    imul ecx, edx, 100
    sub r10d, ecx
    movzx ecx, word [r11 + r10 * 2]
    mov word [rsi - 1], cx
    sub rsi, 2
    mov eax, edx
    jmp .append_i64_pair
.append_i64_tail:
    movzx ecx, word [r11 + rax * 2]
    cmp rax, 10
    jb .append_i64_single
    mov word [rsi - 1], cx
    sub rsi, 2
    jmp .append_i64_sign
.append_i64_single:
    mov cl, byte [r11 + rax * 2 + 1]
    mov byte [rsi], cl
    dec rsi
.append_i64_sign:
    test r8b, r8b
    jz .append_i64_ready
    mov byte [rsi], '-'
    dec rsi
.append_i64_ready:
    lea rsi, [rsi + 1]
    lea rdx, [rbp - 9]
    sub rdx, rsi
    inc rdx
    call array_append_bytes
    add rsp, 32
    pop rbp
    ret

; (builder: i8[], value: bool) -> bool
string_append_bool:
    test rsi, rsi
    jz .append_bool_false
    lea rsi, [rel string_true]
    mov edx, 4
    jmp array_append_bytes
.append_bool_false:
    lea rsi, [rel string_false]
    mov edx, 5
    jmp array_append_bytes

; (builder: i8[], value: char) -> bool; invalid scalars use U+FFFD.
string_append_char:
    push rbp
    mov rbp, rsp
    push r12
    sub rsp, 24
    mov r12, rdi
    mov eax, esi
    cmp eax, 0x10ffff
    ja .append_char_replacement
    cmp eax, 0xd800
    jb .append_char_width
    cmp eax, 0xdfff
    jbe .append_char_replacement
.append_char_width:
    lea rsi, [rbp - 16]
    cmp eax, 0x7f
    jbe .append_char_one
    cmp eax, 0x7ff
    jbe .append_char_two
    cmp eax, 0xffff
    jbe .append_char_three
    mov r9d, eax
    shr eax, 18
    and eax, 7
    or eax, 0xf0
    mov byte [rsi], al
    mov eax, r9d
    shr eax, 12
    and eax, 0x3f
    or eax, 0x80
    mov byte [rsi + 1], al
    mov eax, r9d
    shr eax, 6
    and eax, 0x3f
    or eax, 0x80
    mov byte [rsi + 2], al
    and r9d, 0x3f
    or r9d, 0x80
    mov byte [rsi + 3], r9b
    mov edx, 4
    jmp .append_char_write
.append_char_three:
    mov r9d, eax
    shr eax, 12
    and eax, 0x0f
    or eax, 0xe0
    mov byte [rsi], al
    mov eax, r9d
    shr eax, 6
    and eax, 0x3f
    or eax, 0x80
    mov byte [rsi + 1], al
    and r9d, 0x3f
    or r9d, 0x80
    mov byte [rsi + 2], r9b
    mov edx, 3
    jmp .append_char_write
.append_char_two:
    mov r9d, eax
    shr eax, 6
    and eax, 0x1f
    or eax, 0xc0
    mov byte [rsi], al
    and r9d, 0x3f
    or r9d, 0x80
    mov byte [rsi + 1], r9b
    mov edx, 2
    jmp .append_char_write
.append_char_one:
    mov byte [rsi], al
    mov edx, 1
    jmp .append_char_write
.append_char_replacement:
    lea rsi, [rel string_replacement]
    mov edx, 3
.append_char_write:
    mov rdi, r12
    call array_append_bytes
    add rsp, 24
    pop r12
    pop rbp
    ret

; (builder: i8[], value: error) -> bool; errors are NUL-terminated messages.
string_append_error:
    test rsi, rsi
    jz .append_error_empty
    mov r8, rsi
    xor edx, edx
.append_error_length:
    cmp byte [r8 + rdx], 0
    je .append_error_write
    inc rdx
    jmp .append_error_length
.append_error_write:
    mov rsi, r8
    jmp array_append_bytes
.append_error_empty:
    xor edx, edx
    jmp array_append_bytes

