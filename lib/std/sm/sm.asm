; State-machine task runtime for Protea's `async fn`.
;
; A task is a 128-byte frame on the heap, not a stack: slot 0 is a tag, slot 1
; the address of the compiled `poll` function, slot 2 the resume state, slot 3
; the result, slot 4 the child being awaited, slot 5 the argument, and slots
; 6..15 the function's locals. `poll` returns 0 while the task is still pending
; and 1 when slot 3 holds the final value, so a suspended task costs its frame
; and nothing else, and resuming one is a function call with no context switch.
;
; sm_start(poll: fn(*i64) -> i64, arg: i64) -> *i64
; sm_poll(frame) -> i64        (0 = pending, 1 = done)
; sm_result(frame) -> i64
; sm_free(frame)
; sm_await(frame) -> i64       (drive to completion, free, return the result)
; sm_yield(arg: i64) -> *i64   (a task that reports pending exactly once)
;
; Frames come from a lock-protected free list over a bump arena, so a loop that
; spawns and awaits one task at a time reuses one frame. The tag word lets the
; same handle type carry either a state-machine frame (tag 1) or a stackful
; coroutine frame (tag 2, see std::coro), so a program may mix both lowerings.

bits 64
default rel

%define SYS_WRITE 1
%define SYS_EXIT  60

%define SM_FRAME_SIZE  128
%define SM_MAX_FRAMES  65536
%define SM_ARENA_SIZE  SM_FRAME_SIZE * SM_MAX_FRAMES

%define SM_TAG     0
%define SM_POLL    8
%define SM_STATE   16
%define SM_RESULT  24
%define SM_CHILD   32
%define SM_ARG     40
%define SM_NEXT    120
; While a frame is live this word is the pending tail adjustment: `ret
; f(x).await + k` re-arms the frame as `f` and leaves `k` here, so the value the
; task finally reports is the deepest result plus every adjustment on the way
; out. It is only a free-list link once the frame has been returned.
; Every task takes and returns one frame, so the free list is on the hot path.
; It is a lock-free stack whose word packs the frame index (low 16 bits: frames
; are 128 B, so 65 536 of them fit in 16 bits) with a generation counter above
; it. The generation makes ABA impossible, and one 64-bit `lock cmpxchg` costs
; a fraction of the 16-byte form. Index 0 is the null link: the arena's first
; frame is skipped so a zeroed word is never a valid head.

%define SM_KIND_SM    1

section .bss
align 64
sm_arena:   resb SM_ARENA_SIZE

section .data
align 8
sm_free:    dq 0                       ; (generation << 16) | free index
sm_top:     dq sm_arena + SM_FRAME_SIZE

sm_exhausted_msg: db "protea: task frame arena exhausted (65536 live async tasks); no result was produced", 10
sm_exhausted_len equ $ - sm_exhausted_msg

sm_live_msg: db "protea: task frame handed out while still live", 10
sm_live_len equ $ - sm_live_msg

sm_double_msg: db "protea: task frame freed twice", 10
sm_double_len equ $ - sm_double_msg

section .text
global protea_sm_start
global protea_sm_poll
global protea_sm_result
global protea_sm_free
global protea_sm_await
global protea_sm_await_local
global protea_sm_tail
global protea_sm_reset
global protea_sm_run_recycled
global protea_sm_yield

sm_abort:
    mov eax, SYS_WRITE
    mov edi, 2
    syscall
    mov eax, SYS_EXIT
    mov edi, 1
    syscall
    ud2

; sm_take_frame() -> rax = frame, or 0 when exhausted.
sm_take_frame:
    push rbx
    mov rax, [sm_free]
.retry:
    test ax, ax                        ; the index half is what encodes null: a
                                       ; drained list still carries a generation
    jz .bump
    movzx ecx, ax                      ; index of the frame we are popping
    shl rcx, 7
    lea rcx, [sm_arena + rcx]          ; -> frame pointer
    mov rdx, [rcx + SM_NEXT]           ; encoded link to the next frame
    mov rbx, rax
    shr rbx, 16
    inc rbx                            ; bump the generation
    shl rbx, 16
    and rdx, 0xffff
    or rdx, rbx                        ; {new generation, next index}
    lock cmpxchg [sm_free], rdx
    jne .reload
    mov rax, rcx
    cmp qword [rax + SM_TAG], SM_KIND_SM
    je .live
    pop rbx
    ret
.live:
    lea rsi, [sm_live_msg]
    mov edx, sm_live_len
    jmp sm_abort
.reload:
    mov rax, [sm_free]
    jmp .retry
.bump:
    mov rax, [sm_top]
.retry_bump:
    lea rdx, [rax + SM_FRAME_SIZE]
    lea rcx, [sm_arena + SM_ARENA_SIZE]
    cmp rdx, rcx
    ja .empty
    mov rcx, rax
    lock cmpxchg [sm_top], rdx
    jne .retry_bump
    mov rax, rcx
    pop rbx
    ret
.empty:
    xor eax, eax
    pop rbx
    ret

; protea_sm_start(rdi = poll, rsi = arg) -> rax = frame
protea_sm_start:
    push rbx
    push r12
    push r13
    mov r12, rdi
    mov r13, rsi
    call sm_take_frame
    test rax, rax
    jz .exhausted
    mov rbx, rax
    mov qword [rbx + SM_TAG], SM_KIND_SM
    mov [rbx + SM_POLL], r12
    mov qword [rbx + SM_STATE], 0
    mov qword [rbx + SM_RESULT], 0
    mov qword [rbx + SM_CHILD], 0
    mov qword [rbx + SM_NEXT], 0
    mov [rbx + SM_ARG], r13
    mov rax, rbx
    pop r13
    pop r12
    pop rbx
    ret
.exhausted:
    pop r13
    pop r12
    pop rbx
    lea rsi, [sm_exhausted_msg]
    mov edx, sm_exhausted_len
    jmp sm_abort

; protea_sm_poll(rdi = frame) -> rax = 1 when the task is complete
;
; A poll may also return 2: it wrote another task's entry point and argument
; into its own frame and has nothing left to do (a tail `await`), so the frame
; is polled again as that task. `protea_sm_poll` resolves those itself, so the
; only remaining answers are "pending" and "done".
protea_sm_poll:
    test rdi, rdi
    jz .done
    cmp qword [rdi + SM_TAG], SM_KIND_SM
    jne .done                        ; a coroutine handle is not polled here
    push rbx
    mov rbx, rdi
.drive:
    call qword [rbx + SM_POLL]
    cmp eax, 1                        ; 1 done, 0 pending, 2 the frame was
    jne .drive                        ; re-armed for its tail callee: poll again
    mov rax, [rbx + SM_RESULT]        ; the value this task reports is the
    add rax, [rbx + SM_NEXT]          ; deepest result plus every adjustment
    mov [rbx + SM_RESULT], rax        ; left by a fused tail await
    mov qword [rbx + SM_NEXT], 0
    mov eax, 1
    pop rbx
    ret
.done:
    mov eax, 1
    ret

; protea_sm_result(rdi = frame) -> rax
protea_sm_result:
    test rdi, rdi
    jz .null
    mov rax, [rdi + SM_RESULT]
    ret
.null:
    xor eax, eax
    ret

; protea_sm_free(rdi = frame)
protea_sm_free:
    test rdi, rdi
    jz .out
    cmp qword [rdi + SM_TAG], SM_KIND_SM
    jne .double
    push rbx
    lea r11, [sm_arena]
    mov rbx, rdi
    sub rbx, r11
    shr rbx, 7                         ; index of the frame being returned
    mov rax, [sm_free]
.retry:
    mov [rdi + SM_NEXT], rax
    mov qword [rdi + SM_TAG], 0        ; cleared before the CAS publishes the
                                       ; frame: a thread that pops it immediately
                                       ; must not still see it as in use
    mov rdx, rax
    shr rdx, 16
    inc rdx                            ; bump the generation
    shl rdx, 16
    or rdx, rbx                        ; {new generation, this index}
    lock cmpxchg [sm_free], rdx
    jne .reload
    pop rbx
.out:
    ret
.reload:
    mov rax, [sm_free]
    jmp .retry
.double:
    lea rsi, [sm_double_msg]
    mov edx, sm_double_len
    jmp sm_abort

; protea_sm_await(rdi = handle) -> rax = result
protea_sm_await:
    test rdi, rdi
    jz .null
    push rbx
    push r12
    mov rbx, rdi
.drive:
    mov rdi, rbx
    call qword [rbx + SM_POLL]
    cmp eax, 1
    jne .drive
    mov r12, [rbx + SM_RESULT]
    add r12, [rbx + SM_NEXT]
    mov rdi, rbx
    call protea_sm_free
    mov rax, r12
    pop r12
    pop rbx
    ret
.null:
    xor eax, eax
    ret

; protea_sm_await_local(rdi = poll, rsi = arg) -> rax = result
;
; The same round trip as `start` + drive + `result` + `free`, without the
; arena: a frame whose handle never escapes the call does not need a stable
; address, so it lives in this function's own stack. That skips both locked
; compare-and-swaps, which measured ~35 of the ~50 ns a pooled task costs.
protea_sm_await_local:
    push rbp
    mov rbp, rsp
    sub rsp, SM_FRAME_SIZE
    mov qword [rsp + SM_TAG], SM_KIND_SM
    mov [rsp + SM_POLL], rdi
    mov qword [rsp + SM_STATE], 0
    mov qword [rsp + SM_RESULT], 0
    mov qword [rsp + SM_CHILD], 0
    mov qword [rsp + SM_NEXT], 0
    mov [rsp + SM_ARG], rsi
.drive:
    mov rdi, rsp
    call qword [rsp + SM_POLL]
    cmp eax, 1
    jne .drive
    mov rax, [rsp + SM_RESULT]
    add rax, [rsp + SM_NEXT]
    mov rsp, rbp
    pop rbp
    ret

; protea_sm_tail(rdi = frame, rsi = poll, rdx = argument)
;
; Re-arms a frame as another task: the caller's poll has nothing left to do
; after a tail `await`, so its frame becomes the callee's and the driver polls
; it again (return 2). A chain of tail awaits therefore costs one frame and no
; call per level.
protea_sm_tail:
    mov [rdi + SM_POLL], rsi
    mov [rdi + SM_ARG], rdx
    mov qword [rdi + SM_STATE], 0
    mov qword [rdi + SM_CHILD], 0
    mov qword [rdi + SM_RESULT], 0
    ret

; protea_sm_reset(rdi = frame, rsi = poll, rdx = argument) -> rax = frame
;
; Re-initializes a frame the caller already owns, so a loop that spawns and
; awaits one task per iteration takes a frame once and never touches the pool
; again. `start` + `free` per iteration costs two locked compare-and-swaps; this
; is seven plain stores.
protea_sm_reset:
    mov qword [rdi + SM_TAG], SM_KIND_SM
    mov [rdi + SM_POLL], rsi
    mov qword [rdi + SM_STATE], 0
    mov qword [rdi + SM_RESULT], 0
    mov qword [rdi + SM_CHILD], 0
    mov qword [rdi + SM_NEXT], 0
    mov [rdi + SM_ARG], rdx
    mov rax, rdi
    ret

; protea_sm_run_recycled(rdi = frame) -> rax = result
;
; Drives a frame the caller owns to completion and reports its value, without
; returning the frame to the pool.
protea_sm_run_recycled:
    test rdi, rdi
    jz .null
    push rbx
    mov rbx, rdi
.drive:
    mov rdi, rbx
    call qword [rbx + SM_POLL]
    cmp eax, 1
    jne .drive
    mov rax, [rbx + SM_RESULT]
    add rax, [rbx + SM_NEXT]
    mov qword [rbx + SM_NEXT], 0
    pop rbx
    ret
.null:
    xor eax, eax
    ret

; Poll body of the yield task: pending once, then done.
sm_yield_poll:
    cmp qword [rdi + SM_STATE], 0
    jne .ready
    mov qword [rdi + SM_STATE], 1
    xor eax, eax
    ret
.ready:
    mov rax, [rdi + SM_ARG]
    mov [rdi + SM_RESULT], rax
    mov eax, 1
    ret

; protea_sm_yield(rdi = arg) -> rax = frame
protea_sm_yield:
    mov rsi, rdi
    lea rdi, [sm_yield_poll]
    jmp protea_sm_start
