; Protea std::io audio output for Linux x86-64, NASM syntax.
;
; Plays interleaved signed 16-bit stereo frames through the kernel's ALSA PCM
; device nodes (/dev/snd/pcmC<card>D<device>p). No libasound, libc or sound
; server is involved: the program talks to the kernel driver directly.
;
; The device is opened non-blocking so a full playback buffer can never stall
; the caller's game loop. When a write does not fit, the frames are simply
; dropped; when an underrun is reported the stream is prepared again.
;
;   io_audio_open(48000) -> fd, or -1 when no device accepted the format
;   io_audio_write(fd, samples, frames) -> frames written, or -1
;   io_audio_flush(fd) -> discard queued frames and prepare
;   io_audio_close(fd) -> drain and close
;
; A running sound server usually keeps the analog PCM busy; in that case the
; open call returns -1 and callers should carry on without sound. Free devices
; (an idle PulseAudio/PipeWire server suspends its stream, HDMI outputs, or a
; bare X11/console session) are used directly.
;
; The chosen format is S16_LE, 2 channels, 48 kHz. The first layouts use a
; 6000-frame period (125 ms) so writes match the 6000-frame chunks produced by
; the game audio worker and deep-buffer analog devices accept them. Larger
; buffers are tried as fallbacks for other devices.

default rel

section .rodata
audio_path_template: db "/dev/snd/pcmC0D0p", 0
; period frames, periods per buffer
audio_layouts:
    dq 6000, 4
    dq 6000, 2
    dq 1024, 64
    dq 1024, 256
    dq 0, 0

section .bss
alignb 16
audio_path: resb 32
audio_hwparams: resb 608

section .text
global io_audio_open
global io_audio_write
global io_audio_close
global io_audio_flush

; Linux syscall numbers.
%define SYS_WRITE 1
%define SYS_OPEN 2
%define SYS_CLOSE 3
%define SYS_IOCTL 16

%define O_WRONLY 1
%define O_NONBLOCK 0x800
%define O_CLOEXEC 0x80000
%define OPEN_FLAGS (O_WRONLY | O_NONBLOCK | O_CLOEXEC)

%define SNDRV_PCM_IOCTL_HW_PARAMS 0xc2604111
%define SNDRV_PCM_IOCTL_PREPARE 0x4140
%define SNDRV_PCM_IOCTL_DRAIN 0x4144

%define INTERVALS 260
%define INTERVAL_SIZE 12
%define INTERVAL_FLAGS_INTEGER 4

; int64 io_audio_open(int64 rate)
;
; Probe the usual playback device nodes and the common period layouts. Returns
; a prepared, non-blocking PCM file descriptor or -1.
io_audio_open:
    push rbx
    push r12
    push r13
    push r14
    push r15
    mov r12, rdi                    ; requested rate
    xor r13d, r13d                  ; device index
    xor r14d, r14d                  ; card index

.device_loop:
    ; Prefer analog playback (0, 31) before HDMI (3, 4, 5), because HDMI
    ; streams can open while the audible speaker is on the analog device.
    lea rax, [rel audio_device_table]
    movzx r15d, byte [rax + r13]
    cmp r15b, 0xff
    je .next_card

    ; Copy the path template into the writable buffer.
    lea rsi, [rel audio_path_template]
    lea rdi, [rel audio_path]
    mov ecx, 20
    rep movsb
    ; "/dev/snd/pcmC" is 13 bytes: card at 13, D at 14, device at 15/16.
    lea rdi, [rel audio_path]
    add rdi, 13
    mov rax, r14
    add al, '0'
    mov [rdi], al
    mov eax, r15d
    cmp eax, 10
    jae .two_digits
    add al, '0'
    mov [rdi + 2], al
    mov byte [rdi + 3], 'p'
    mov byte [rdi + 4], 0
    jmp .path_ready
.two_digits:
    xor edx, edx
    mov ecx, 10
    div ecx                         ; eax = tens, edx = ones
    add al, '0'
    add dl, '0'
    mov [rdi + 2], al
    mov [rdi + 3], dl
    mov byte [rdi + 4], 'p'
    mov byte [rdi + 5], 0
.path_ready:

    lea rdi, [rel audio_path]
    mov esi, OPEN_FLAGS
    xor edx, edx
    mov eax, SYS_OPEN
    syscall
    test rax, rax
    js .next_device
    mov rbx, rax                    ; fd

    ; Try each (period, periods) layout.
    lea rax, [rel audio_layouts]
    mov qword [rel audio_layout_cursor], rax
.layout_loop:
    lea rsi, [rel audio_layout_cursor]
    mov rax, [rsi]
    mov rdx, [rax]
    test rdx, rdx
    jz .close_and_next
    mov r8, [rax + 8]               ; periods
    mov r9, rdx                     ; period frames

    ; Zero the 608-byte hw_params structure (76 qwords).
    lea rdi, [rel audio_hwparams]
    xor eax, eax
    mov ecx, 76
    rep stosq

    ; Masks: start with every value allowed, then pin access/format/subformat.
    lea rdi, [rel audio_hwparams]
    add rdi, 4
    mov eax, 0xffffffff
    mov ecx, 24                     ; 3 masks * 8 dwords
    rep stosd
    lea rdi, [rel audio_hwparams]
    mov dword [rdi + 4], 8          ; ACCESS: RW_INTERLEAVED (bit 3)
    mov dword [rdi + 36], 4         ; FORMAT: S16_LE (bit 2)
    mov dword [rdi + 68], 1         ; SUBFORMAT: STANDARD (bit 0)

    ; sample_bits = 16
    mov dword [rdi + INTERVALS + 0], 16
    mov dword [rdi + INTERVALS + 4], 16
    mov dword [rdi + INTERVALS + 8], INTERVAL_FLAGS_INTEGER
    ; frame_bits = 32 (2 channels * 16 bits)
    mov dword [rdi + INTERVALS + INTERVAL_SIZE + 0], 32
    mov dword [rdi + INTERVALS + INTERVAL_SIZE + 4], 32
    mov dword [rdi + INTERVALS + INTERVAL_SIZE + 8], INTERVAL_FLAGS_INTEGER
    ; channels = 2
    mov dword [rdi + INTERVALS + INTERVAL_SIZE * 2 + 0], 2
    mov dword [rdi + INTERVALS + INTERVAL_SIZE * 2 + 4], 2
    mov dword [rdi + INTERVALS + INTERVAL_SIZE * 2 + 8], INTERVAL_FLAGS_INTEGER
    ; rate = requested
    mov [rdi + INTERVALS + INTERVAL_SIZE * 3 + 0], r12d
    mov [rdi + INTERVALS + INTERVAL_SIZE * 3 + 4], r12d
    mov dword [rdi + INTERVALS + INTERVAL_SIZE * 3 + 8], INTERVAL_FLAGS_INTEGER

    ; period_size = r9
    mov [rdi + INTERVALS + INTERVAL_SIZE * 5 + 0], r9d
    mov [rdi + INTERVALS + INTERVAL_SIZE * 5 + 4], r9d
    mov dword [rdi + INTERVALS + INTERVAL_SIZE * 5 + 8], INTERVAL_FLAGS_INTEGER
    ; period_bytes = period * 4
    mov rax, r9
    shl rax, 2
    mov [rdi + INTERVALS + INTERVAL_SIZE * 6 + 0], eax
    mov [rdi + INTERVALS + INTERVAL_SIZE * 6 + 4], eax
    mov dword [rdi + INTERVALS + INTERVAL_SIZE * 6 + 8], INTERVAL_FLAGS_INTEGER
    ; periods
    mov [rdi + INTERVALS + INTERVAL_SIZE * 7 + 0], r8d
    mov [rdi + INTERVALS + INTERVAL_SIZE * 7 + 4], r8d
    mov dword [rdi + INTERVALS + INTERVAL_SIZE * 7 + 8], INTERVAL_FLAGS_INTEGER
    ; buffer_size = period * periods
    mov rax, r9
    imul rax, r8
    mov [rdi + INTERVALS + INTERVAL_SIZE * 9 + 0], eax
    mov [rdi + INTERVALS + INTERVAL_SIZE * 9 + 4], eax
    mov dword [rdi + INTERVALS + INTERVAL_SIZE * 9 + 8], INTERVAL_FLAGS_INTEGER
    ; buffer_bytes = buffer_size * 4
    mov rdx, rax
    shl rdx, 2
    mov [rdi + INTERVALS + INTERVAL_SIZE * 10 + 0], edx
    mov [rdi + INTERVALS + INTERVAL_SIZE * 10 + 4], edx
    mov dword [rdi + INTERVALS + INTERVAL_SIZE * 10 + 8], INTERVAL_FLAGS_INTEGER

    ; Leave period_time and buffer_time unrestricted so the kernel derives
    ; them from the exact period and buffer sizes above.
    mov dword [rdi + INTERVALS + INTERVAL_SIZE * 4 + 0], 0
    mov dword [rdi + INTERVALS + INTERVAL_SIZE * 4 + 4], 0xffffffff
    mov dword [rdi + INTERVALS + INTERVAL_SIZE * 4 + 8], 0
    mov dword [rdi + INTERVALS + INTERVAL_SIZE * 8 + 0], 0
    mov dword [rdi + INTERVALS + INTERVAL_SIZE * 8 + 4], 0xffffffff
    mov dword [rdi + INTERVALS + INTERVAL_SIZE * 8 + 8], 0

    ; tick_time = 0, integer
    mov dword [rdi + INTERVALS + INTERVAL_SIZE * 11 + 0], 0
    mov dword [rdi + INTERVALS + INTERVAL_SIZE * 11 + 4], 0
    mov dword [rdi + INTERVALS + INTERVAL_SIZE * 11 + 8], INTERVAL_FLAGS_INTEGER

    mov rdi, rbx
    mov esi, SNDRV_PCM_IOCTL_HW_PARAMS
    lea rdx, [rel audio_hwparams]
    mov eax, SYS_IOCTL
    syscall
    test rax, rax
    js .advance_layout

    mov rdi, rbx
    mov esi, SNDRV_PCM_IOCTL_PREPARE
    xor edx, edx
    mov eax, SYS_IOCTL
    syscall
    test rax, rax
    js .advance_layout

    mov rax, rbx
    pop r15
    pop r14
    pop r13
    pop r12
    pop rbx
    ret

.advance_layout:
    add qword [rel audio_layout_cursor], 16
    jmp .layout_loop

.close_and_next:
    mov rdi, rbx
    mov eax, SYS_CLOSE
    syscall
.next_device:
    inc r13d
    cmp r13d, 5
    jb .device_loop
.next_card:
    inc r14d
    xor r13d, r13d
    cmp r14d, 2
    jb .device_loop
    mov rax, -1
    pop r15
    pop r14
    pop r13
    pop r12
    pop rbx
    ret

; int64 io_audio_write(int64 fd, *i16 samples, int64 frames)
;
; `frames` counts stereo frames (four bytes each). Returns the number of frames
; accepted, 0 when the non-blocking buffer is full, or -1 on a hard error.
io_audio_write:
    push rbx
    push r12
    push r13
    push r14
    push r15
    mov rbx, rdi                    ; fd
    mov r12, rsi                    ; sample pointer
    mov r13, rdx                    ; frames remaining
    mov r14, rdx                    ; original frames
    test r13, r13
    jle .empty
    xor r15d, r15d                  ; retry budget for underruns
.byte_loop:
    mov rdx, r13
    shl rdx, 2                      ; bytes remaining
    mov rdi, rbx
    mov rsi, r12
    mov eax, SYS_WRITE
    syscall
    test rax, rax
    jns .wrote
    cmp rax, -11                    ; EAGAIN: buffer full, drop the rest
    je .partial
    cmp rax, -32                    ; EPIPE: underrun
    je .recover
    cmp rax, -86                    ; ESTRPIPE
    je .recover
    mov rax, -1
    jmp .done
.recover:
    inc r15d
    cmp r15d, 3
    ja .partial
    mov rdi, rbx
    mov esi, SNDRV_PCM_IOCTL_PREPARE
    xor edx, edx
    mov eax, SYS_IOCTL
    syscall
    jmp .byte_loop
.wrote:
    test rax, rax
    jle .partial
    add r12, rax
    mov rcx, rax
    shr rcx, 2
    sub r13, rcx
    jg .byte_loop
    mov rax, r14
    jmp .done
.partial:
    mov rax, r14
    sub rax, r13
    jmp .done
.empty:
    xor eax, eax
.done:
    pop r15
    pop r14
    pop r13
    pop r12
    pop rbx
    ret

; void io_audio_flush(int64 fd)
;
; Discard frames queued in the hardware buffer and prepare the stream again,
; so a restarted track or preview plays from the requested step at once.
io_audio_flush:
    test rdi, rdi
    js .flush_ret
    push rbx
    mov rbx, rdi
    mov esi, 0x4143                 ; SNDRV_PCM_IOCTL_DROP
    xor edx, edx
    mov eax, SYS_IOCTL
    syscall
    mov rdi, rbx
    mov esi, SNDRV_PCM_IOCTL_PREPARE
    xor edx, edx
    mov eax, SYS_IOCTL
    syscall
    pop rbx
.flush_ret:
    ret

; void io_audio_close(int64 fd)
io_audio_close:
    test rdi, rdi
    js .ret
    push rbx
    mov rbx, rdi
    mov esi, SNDRV_PCM_IOCTL_DRAIN
    xor edx, edx
    mov eax, SYS_IOCTL
    syscall
    mov rdi, rbx
    mov eax, SYS_CLOSE
    syscall
    pop rbx
.ret:
    ret

section .data
align 8
audio_layout_cursor: dq 0
audio_device_table: db 0, 31, 3, 4, 5, 0xff
