; Bounded, blocking i64 channels for Linux x86-64.
;
; MPMC/MPSC use a 640-byte header with cache-line-separated shared metadata.
; Both use an atomic TAIL reservation plus a per-slot sequence array (pointer
; at 104): producers reserve with CAS on TAIL, and generic MPMC consumers claim
; with CAS on HEAD while the specialized single-consumer MPSC receiver owns
; HEAD. Endpoint locks at 512 and 320 remain only for the full/empty futex
; handshake. MPSC uses the high TAIL bit as a close/reservation-stop bit, and
; generic MPMC close sets it as well. MPSC requires exactly one consumer. SPSC has a 512-byte header and places its
; ring at offset 512; this reuses the MPMC_SEND_LOCK line, which SPSC does not
; access. The SPSC ring retains its single-producer/single-consumer cursor
; protocol. MPMC and MPSC physical rings are power-of-two sized and indexed
; with a mask; logical capacity remains exactly the requested value. R8 carries
; scalar messages across Linux futex syscalls. Close wakes all waiters; receivers
; drain accepted values before reporting closed. Free only after all users stop.
;
; Headers, rings, and MPSC sequence arrays are allocated from one static bump
; region instead of mmap; freed channels are reclaimed at exit.

bits 64
extern protea_thread_stacks:weak
default rel

%define SYS_FUTEX        202
%define SYS_SCHED_GETAFFINITY 204
%define FUTEX_WAIT       128
%define FUTEX_WAKE       129
%define CHANNEL_HEADER   640 ; MPMC/MPSC header and ring offset
%define SPSC_HEADER      512 ; SPSC ring offset; MPMC_SEND_LOCK is unused in SPSC mode
%define FUTEX_WAKE_ALL   0x7fffffff
%define CHANNEL_RECV_WAITERS 64 ; legacy header fields, retained for layout compatibility
%define CHANNEL_SEND_WAITERS 68
%define CHANNEL_MODE     80
%define CHANNEL_MPSC_SEQ       104 ; per-slot payload+sequence array (separate block)
%define CHANNEL_MPSC_SEQ_SIZE  112 ; byte length of the sequence block (MPSC-only metadata)
%define CHANNEL_MPSC_SEQ_SHIFT 120 ; per-channel sequence stride shift (4 = four per line)
%define CHANNEL_RECYCLE_SEQ 124 ; non-zero when the receiver recycles the sequence word
%define MPSC_SEQ_STRIDE         16 ; pack four sequence counters per cache line
%define MPSC_SEQ_SHIFT           4
%define MPSC_SEQ_STRIDE_MPSC    16 ; MPSC receiver does not recycle the sequence
%define MPSC_SEQ_SHIFT_MPSC      4
%if (1 << MPSC_SEQ_SHIFT) != MPSC_SEQ_STRIDE
    %error "MPSC sequence stride and shift must match"
%endif
; MPMC monotonic sequences are written by only one endpoint each.
%define MPMC_HEAD        128
%define MPMC_TAIL        192
; Keep the producer lock on a dedicated line: the receiver increments
; RECV_WAITERS while registering a futex sleep, and must not invalidate the
; line that contending producers poll. The endpoint wait metadata remains on
; its existing lines.
%define MPMC_SEND_LOCK   512
%define MPMC_RECV_WAITERS 260
%define MPMC_RECV_EPOCH  264
%define MPMC_RECV_LOCK   320
%define MPMC_SEND_WAITERS 324
%define MPMC_SEND_EPOCH  328
; The producer/consumer refresh remote sequences only on full/empty slow paths.
%if (MPMC_SEND_LOCK % 64) != 0
    %error "MPMC_SEND_LOCK must begin on a cache-line boundary"
%endif
%if (CHANNEL_HEADER % 64) != 0
    %error "CHANNEL_HEADER must preserve cache-line alignment"
%endif
%if (SPSC_HEADER % 64) != 0
    %error "SPSC_HEADER must preserve cache-line alignment"
%endif
%define MPMC_CACHED_HEAD 384
%define MPMC_CACHED_TAIL 448
; Batch tail publication for the generic MPMC path. The producer stores a
; consumer-visible tail once per publication stride and unconditionally when a
; consumer is registered as waiting, so the tail line moves between cores once
; per stride instead of once per message. The published cursor never runs ahead
; of the exact tail: a consumer that finds it behind its own head waits one
; publication window, then reads the exact tail once to take the residue below
; the next publication boundary. Neither wakeup nor termination depends on the
; published value.
%define MPMC_PUB_TAIL 576 ; written by producers, polled by consumers
%define MPMC_PUB_MASK 584 ; read-only publication mask (stride - 1)
%define MPMC_PUB_WAIT 592 ; read-only consumer wait budget, 0 disables the wait
%define MPMC_PARK_BATCH 612 ; minimum ready values for a batched wake (1 = per value)
; Per-channel adaptive spin budgets. Zero parks immediately; `new` clears them
; when the calling thread is confined to a single CPU (see set_park).
%define CHANNEL_SPIN_SEND 600
%define CHANNEL_SPIN_RECV 604
; Non-zero while a batch is publishing: sends in that window publish their
; value but leave the receiver wake to the batch, which signals once at the
; end. A consumer that parks meanwhile recovers on MPSC_PARK_TIMEOUT_NS.
%define CHANNEL_SIGNAL_DEFER 608
; The stride is derived per channel from the logical capacity: the largest
; power of two not above capacity/4, clamped to 1..MPMC_PUB_BATCH_MAX. A stale
; published cursor hides at most one stride of values, so a small ring keeps a
; short stride - a stride of one publishes every send - while a large ring
; amortises the cursor transfer over proportionally more values.
%define MPMC_PUB_BATCH_MAX 128
%ifndef MPMC_RECV_BATCH_WAIT_PER_VALUE
%define MPMC_RECV_BATCH_WAIT_PER_VALUE 32
%endif
%ifndef MPMC_RECV_BATCH_WAIT_MAX
%define MPMC_RECV_BATCH_WAIT_MAX 1024
%endif
; --- 2026-02-27: raise derived stride divisor from capacity/8 (shr 3) to
; capacity/4 (shr 2). With the 128-value cap this derives 64->16, 128->32,
; 256->64, 512->128 (cap), and 1024+->128. At 128 slots the stride jumps from
; 16 to 32, which the scratch stride experiment measured as the optimum at
; that capacity (closing ~60-80% of the excess over parity there) without
; touching the per-value wait budget. The cap is enforced with JAE so a target
; of twice the cap cannot slip through to an unstored mask.
%if (MPMC_PUB_TAIL % 64) != 0
    %error "MPMC_PUB_TAIL must begin on a cache-line boundary"
%endif
%if (MPMC_PUB_MASK + 8) > CHANNEL_HEADER
    %error "MPMC_PUB_MASK must fit inside CHANNEL_HEADER"
%endif
%if (MPMC_PUB_WAIT + 4) > CHANNEL_HEADER
    %error "MPMC_PUB_WAIT must fit inside CHANNEL_HEADER"
%endif
%if (MPMC_PARK_BATCH + 4) > CHANNEL_HEADER
    %error "MPMC_PARK_BATCH must fit inside CHANNEL_HEADER"
%endif
; MPSC producer-lock contention, full-queue waiting, and empty-receive
; waiting are independent tuning points. MPMC keeps its fixed 8-PAUSE path.
%ifndef MPSC_SEND_LOCK_PAUSES
%define MPSC_SEND_LOCK_PAUSES 64
%endif
; Maximum PAUSE instructions spent in one producer-lock backoff window before
; retrying the lock acquisition. The lock is polled read-only after each
; MPSC_SEND_LOCK_POLL_INTERVAL pauses, allowing an early retry as soon as the
; owner releases it. Set the interval equal to the pause budget to retain the
; previous fixed-delay behavior. The interval must divide the pause budget.
%ifndef MPSC_SEND_LOCK_POLL_INTERVAL
%define MPSC_SEND_LOCK_POLL_INTERVAL MPSC_SEND_LOCK_PAUSES
%endif
%if MPSC_SEND_LOCK_PAUSES > 0
    %if MPSC_SEND_LOCK_POLL_INTERVAL < 1
        %error "MPSC_SEND_LOCK_POLL_INTERVAL must be >= 1 when PAUSE budget is nonzero"
    %endif
    %if (MPSC_SEND_LOCK_PAUSES % MPSC_SEND_LOCK_POLL_INTERVAL) != 0
        %error "MPSC_SEND_LOCK_POLL_INTERVAL must divide MPSC_SEND_LOCK_PAUSES"
    %endif
%endif
%ifndef MPSC_SEND_ADAPTIVE_SPINS
%define MPSC_SEND_ADAPTIVE_SPINS 256
%endif
%ifndef MPSC_RECV_ADAPTIVE_SPINS
%define MPSC_RECV_ADAPTIVE_SPINS 256
%endif
; Backoff after a lost tail-reservation CMPXCHG. This is shared by the
; specialized MPSC sender and the generic MPMC sender (mode 3): a failed
; reservation means another producer owns the TAIL cache line, and retrying
; immediately re-issues a locked RMW that only renews the invalidation. The
; losing producer instead gives the winner time to publish and the consumer
; time to advance HEAD. The delay is emitted only on the collision path, so
; single-producer throughput is unaffected. A 2026-11-26 sweep on the
; reference host over 0/32/64/128/256 found 64 best for the combined affinity
; workloads: P-core producers-together moved from 1.24x at 256 to 1.18x, and
; E-core distributed generic from 1.60x to 1.18x. Zero disables the backoff.
%ifndef MPSC_SEND_RETRY_PAUSES
%define MPSC_SEND_RETRY_PAUSES 64
%endif
; Generic MPMC endpoint budgets. A producer that finds the ring full, or a
; consumer that finds it empty, spins this many PAUSE iterations while the
; peer is still running before registering a futex waiter. Without it a
; producer/consumer pair that oscillates around the capacity boundary pays a
; sleep/wake round trip for nearly every message.
; Generic MPMC receiver spill. Mode-3 channels use the MPSC sender but the
; generic multi-consumer receiver, whose empty path is the only place this
; budget runs. 512 pauses removes most empty/full park oscillation in the
; producer-sharing and distributed topologies without changing the sender.
%ifndef MPMC_SEND_ADAPTIVE_SPINS
%define MPMC_SEND_ADAPTIVE_SPINS 32
%endif
%ifndef MPMC_RECV_ADAPTIVE_SPINS
%define MPMC_RECV_ADAPTIVE_SPINS 512
%endif
%define CHANNEL_RING_CAPACITY 88 ; MPMC physical slots
%define CHANNEL_RING_MASK     96 ; MPMC physical ring mask
; SPSC logical capacity and physical ring mask.
%define SPSC_CAPACITY    88
%define SPSC_MASK        96
%define SPSC_HEAD        128
%define SPSC_CACHED_TAIL 448
%define SPSC_TAIL        192
%define SPSC_CACHED_HEAD 384
%define SPSC_RECV_WAITERS 256
%define SPSC_RECV_EPOCH  260
%define SPSC_SEND_WAITERS 320
%define SPSC_SEND_EPOCH  324
; Maximum time a parked SPSC endpoint sleeps without rechecking the ring. The
; publish path is fence-free: it publishes with a plain store and then makes a
; hopeful plain load of the peer waiter word, so a peer that registers after
; that load is not woken by the current message. Such a peer wakes on this
; timeout instead and observes the published cursor, which bounds a lost
; wakeup to the timeout rather than turning it into a deadlock.
%ifndef SPSC_PARK_TIMEOUT_NS
%define SPSC_PARK_TIMEOUT_NS 1000000
%endif
; Bounded park for the MPSC endpoints. MPSC publishes a per-slot sequence with
; a plain store and then observes the peer waiter state hopefully, so a peer
; that registers in that window recovers on this timeout instead of stalling.

; ---- capacity/4 stride (shr 2) published 2026-02-27; cap 128 on 2026-11-18 ----
; Shipped stride table: 64 -> 16, 128 -> 32, 256 -> 64, 512 -> 128 (cap),
; 1024+ -> 128. The scratch experiment found 32 at 128 to close ~60-80% of
; the excess there without changing the per-value wait budget. The ramp stops
; at MPMC_PUB_BATCH_MAX and the single-publish fallback for stride==1 remains.
%define MPMC_PUB_BATCH_MAX 128
%define MPMC_RECV_BATCH_WAIT_PER_VALUE 32
%define MPMC_RECV_BATCH_WAIT_MAX 1024


%ifndef MPSC_PARK_TIMEOUT_NS
%define MPSC_PARK_TIMEOUT_NS SPSC_PARK_TIMEOUT_NS
%endif

; Channel storage comes from one 8 MiB static region. A freed channel is
; reclaimed at process exit, so repeated create/free can exhaust the region and
; make a constructor return null.
%define CHANNEL_STATIC_SIZE (8 * 1024 * 1024)
section .bss
alignb 64
protea_channel_area: resb CHANNEL_STATIC_SIZE
section .data
align 8
protea_channel_used: dq 0
protea_channel_lock: dd 0

section .text

; Internal: RDI=byte count. Returns 64-byte-aligned storage from the static
; region (freshly reserved bytes are zero) or -1 when it is exhausted.
protea_channel_alloc:
    add rdi, 63
    jc .channel_alloc_fail
    and rdi, -64
.channel_alloc_lock:
    mov eax, 1
    xchg eax, [rel protea_channel_lock]
    test eax, eax
    jz .channel_alloc_locked
    pause
    jmp .channel_alloc_lock
.channel_alloc_locked:
    mov rcx, [rel protea_channel_used]
    mov rdx, rcx
    add rdx, rdi
    jc .channel_alloc_full
    cmp rdx, CHANNEL_STATIC_SIZE
    ja .channel_alloc_full
    mov [rel protea_channel_used], rdx
    mov dword [rel protea_channel_lock], 0
    lea rax, [rel protea_channel_area]
    add rax, rcx
    ret
.channel_alloc_full:
    mov dword [rel protea_channel_lock], 0
.channel_alloc_fail:
    mov rax, -1
    ret

; Internal: RDI=pointer, RSI=byte length.
protea_channel_release:
    ret

section .rodata
channel_null_error: db "channel: null handle", 0

section .text
global protea_channel_new
global protea_channel_mpsc_new
global protea_channel_spsc_new
global protea_channel_send
global protea_channel_mpsc_send
global protea_channel_mpsc_recv
global protea_channel_spsc_send
global protea_channel_spsc_try_send
global protea_channel_spsc_try_send_unchecked
global protea_channel_spsc_spin_send
global protea_channel_spsc_spin_send_unchecked
global protea_channel_spsc_send_batch
global protea_channel_send_batch
global protea_channel_recv
global protea_channel_spsc_recv
global protea_channel_spsc_try_recv
global protea_channel_set_park
global protea_channel_set_park_batch
global protea_channel_mpsc_signal
global protea_channel_is_closed
global protea_channel_mc_try_send
global protea_channel_send_try
global protea_channel_recv_try
global protea_channel_spsc_spin_recv
global protea_channel_spsc_spin_recv_unchecked
global protea_channel_spsc_recv_batch
global protea_channel_recv_batch
global protea_channel_close
global protea_channel_free

protea_channel_new:
    test rdi, rdi
    jle .new_fail
    mov rax, 0x0fffffffffffffff
    cmp rdi, rax
    ja .new_fail
    push r12
    push r13
    push r14
    mov r12, rdi                    ; logical queue capacity

    ; MPMC rings use a power-of-two physical stride. Monotonic HEAD/TAIL
    ; sequences enforce the requested logical capacity; indexing wraps with AND
    ; instead of INC/CMP/CMOV on every send and receive. The stride is at least
    ; two slots because a consumer claims a slot before reading it, so a
    ; one-slot logical ring still needs a spare physical slot to stay live.
    mov r14, 1
.new_round_capacity:
    cmp r14, r12
    jae .new_capacity_ready
    shl r14, 1
    test r14, r14
    jg .new_round_capacity
    jmp .new_fail_pushed
.new_capacity_ready:
    ; A consumer claims a slot before reading it, so the producer needs one
    ; spare physical slot before it can recycle the claimed slot.
    cmp r14, 2
    jae .new_stride_ready
    mov r14, 2
.new_stride_ready:
    mov rsi, r14
    shl rsi, 3
    test rsi, rsi
    js .new_fail_pushed             ; reject a ring size with the sign bit set

    mov rdi, CHANNEL_HEADER
    call protea_channel_alloc
    test rax, rax
    js .new_fail_pushed
    mov r13, rax
    mov qword [r13], r12
    mov qword [r13 + 8], 0
    mov qword [r13 + 16], 0
    mov qword [r13 + 24], 0
    mov dword [r13 + 32], 0
    mov dword [r13 + 36], 0
    mov dword [r13 + 40], 0
    mov dword [r13 + 44], 0
    mov qword [r13 + 48], 0
    mov qword [r13 + 72], CHANNEL_HEADER
    mov qword [r13 + CHANNEL_MODE], 0
    mov qword [r13 + CHANNEL_RING_CAPACITY], r14
    lea rax, [r14 - 1]
    mov qword [r13 + CHANNEL_RING_MASK], rax
    ; Only mode-3 rings above 128 slots recycle the sequence word; the inline
    ; receive path tests this flag instead of the capacity, so small rings and
    ; mode-2 handles keep the producer-owned sequence without an extra branch.
    xor eax, eax
    cmp r12, 128
    seta al
    mov dword [r13 + CHANNEL_RECYCLE_SEQ], eax
    mov qword [r13 + MPMC_HEAD], 0
    mov qword [r13 + MPMC_TAIL], 0
    mov dword [r13 + MPMC_PARK_BATCH], 1
    mov dword [r13 + MPMC_SEND_LOCK], 0
    mov dword [r13 + MPMC_SEND_WAITERS], 0
    mov dword [r13 + MPMC_SEND_EPOCH], 0
    mov dword [r13 + MPMC_RECV_LOCK], 0
    mov dword [r13 + MPMC_RECV_WAITERS], 0
    mov dword [r13 + MPMC_RECV_EPOCH], 0
    mov qword [r13 + MPMC_CACHED_HEAD], 0
    mov qword [r13 + MPMC_CACHED_TAIL], 0
    mov dword [r13 + SPSC_RECV_WAITERS], 0
    mov dword [r13 + SPSC_RECV_EPOCH], 0
    mov dword [r13 + SPSC_SEND_WAITERS], 0
    mov dword [r13 + SPSC_SEND_EPOCH], 0
    mov dword [r13 + CHANNEL_RECV_WAITERS], 0
    mov dword [r13 + CHANNEL_SEND_WAITERS], 0

    ; capacity/4 pub stride selection
    mov rax, r14
    shr rax, 2
    mov rcx, 1
.new_pub_stride_scale:
    cmp rcx, rax
    jae .new_pub_stride_ready
    cmp rcx, MPMC_PUB_BATCH_MAX
    jae .new_pub_stride_dump
    shl rcx, 1
    jmp .new_pub_stride_scale
.new_pub_stride_dump:
    mov rcx, MPMC_PUB_BATCH_MAX
    jmp .new_pub_stride_done
.new_pub_stride_done:
    cmp ecx, 1
    jbe .new_pub_stride_single
    mov eax, ecx
    imul eax, MPMC_RECV_BATCH_WAIT_PER_VALUE
    cmp eax, MPMC_RECV_BATCH_WAIT_MAX
    jbe .new_pub_stride_wait_ready
    mov eax, MPMC_RECV_BATCH_WAIT_MAX
.new_pub_stride_wait_ready:
    mov dword [r13 + MPMC_PUB_WAIT], eax
.new_pub_stride_single:
    dec rcx
    jbe .new_pub_stride_confirmed
    cmp rcx, MPMC_PUB_BATCH_MAX
    ja .new_pub_stride_wait_ready
.new_pub_stride_confirmed:
    mov qword [r13 + MPMC_PUB_MASK], rcx
.new_pub_stride_ready:

    mov rsi, r14
    shl rsi, 3
    test rsi, rsi
    js .new_free_header
    mov qword [r13 + 56], rsi
    mov rdi, rsi
    call protea_channel_alloc
    test rax, rax
    js .new_free_header
    mov qword [r13 + 48], rax

    ; Per-slot sequences let producers reserve TAIL with CAS and consumers claim
    ; HEAD with CAS, so the generic endpoint fast paths do not take the
    ; endpoint locks. Each slot owns 16 bytes, so four counters share a cache
    ; line: a 64-byte stride made every value cross a fresh sequence line even
    ; though one endpoint writes each counter. MPSC uses the same layout.
    mov rsi, r14
    shl rsi, MPSC_SEQ_SHIFT
    mov qword [r13 + CHANNEL_MPSC_SEQ_SIZE], rsi
    mov rdi, rsi
    call protea_channel_alloc
    test rax, rax
    js .new_free_ring
    mov qword [r13 + CHANNEL_MPSC_SEQ], rax
    mov rdi, rax
    xor edx, edx
.new_init_seq:
    mov rax, rdx
    shl rax, MPSC_SEQ_SHIFT
    mov qword [rdi + rax], rdx
    inc rdx
    cmp rdx, r14
    jb .new_init_seq
    mov dword [r13 + CHANNEL_MPSC_SEQ_SHIFT], MPSC_SEQ_SHIFT
    mov qword [r13 + CHANNEL_MODE], 3
    mov dword [r13 + CHANNEL_SPIN_SEND], MPSC_SEND_ADAPTIVE_SPINS
    mov dword [r13 + CHANNEL_SPIN_RECV], MPMC_RECV_ADAPTIVE_SPINS

    ; A thread confined to one CPU cannot let its peer run while it spins, so a
    ; spin budget only steals the peer's slice. Detect that case once, here, and
    ; park instead. More than one CPU, or a failed probe, keeps the defaults.
    sub rsp, 128
    mov rdi, rsp
    xor eax, eax
    mov ecx, 16
    rep stosq
    xor edi, edi
    mov esi, 128
    mov rdx, rsp
    mov eax, SYS_SCHED_GETAFFINITY
    syscall
    mov r8, rsp
    xor ecx, ecx
    xor edx, edx
.new_affinity_fold:
    or rdx, qword [r8 + rcx * 8]
    inc ecx
    cmp ecx, 16
    jb .new_affinity_fold
    add rsp, 128
    test rdx, rdx
    jz .new_affinity_done
    lea rax, [rdx - 1]
    test rax, rdx
    jnz .new_affinity_done
    mov dword [r13 + CHANNEL_SPIN_SEND], 0
    mov dword [r13 + CHANNEL_SPIN_RECV], 0
.new_affinity_done:

    mov rax, r13
    pop r14
    pop r13
    pop r12
    ret
.new_free_ring:
    mov rdi, qword [r13 + 48]
    mov rsi, qword [r13 + 56]
    call protea_channel_release
.new_free_header:
    mov rdi, r13
    mov esi, CHANNEL_HEADER
    call protea_channel_release
.new_fail_pushed:
    xor eax, eax
    pop r14
    pop r13
    pop r12
    ret
.new_fail:
    xor eax, eax
    ret

; Set the wait policy of a channel. RSI != 0 parks as soon as the queue is empty
; or full; RSI == 0 restores the default spin budgets. The policy belongs to the
; channel, so it affects every endpoint using that handle.
protea_channel_set_park:
    test rdi, rdi
    jz .set_park_done
    mov eax, MPSC_SEND_ADAPTIVE_SPINS
    mov edx, MPMC_RECV_ADAPTIVE_SPINS
    test rsi, rsi
    jz .set_park_store
    xor eax, eax
    xor edx, edx
.set_park_store:
    mov dword [rdi + CHANNEL_SPIN_SEND], eax
    mov dword [rdi + CHANNEL_SPIN_RECV], edx
.set_park_done:
    ret

; Tune how many ready values wake a parked receiver. RDI=channel, RSI=batch:
; values <= 1 restore a wake per published value. The threshold is clamped to
; the logical capacity; the bounded park timeout still delivers a residue that
; never reaches the threshold, so this trades latency for fewer wakeups rather
; than changing what is delivered.
protea_channel_set_park_batch:
    test rdi, rdi
    jz .set_park_batch_done
    cmp rsi, 1
    jg .set_park_batch_positive
    mov esi, 1
    jmp .set_park_batch_store
.set_park_batch_positive:
    cmp rsi, 0x7fffffff
    jbe .set_park_batch_bounded
    mov esi, 0x7fffffff
.set_park_batch_bounded:
    cmp rsi, qword [rdi]
    jbe .set_park_batch_store
    mov rsi, qword [rdi]
.set_park_batch_store:
    mov dword [rdi + MPMC_PARK_BATCH], esi
.set_park_batch_done:
    ret

; Reports whether close has been requested on the channel. Values already
; accepted are still delivered; this only reads the close state, so it is safe
; to call from any thread at any time.
protea_channel_is_closed:
    test rdi, rdi
    jz .is_closed_no
    cmp qword [rdi + CHANNEL_MODE], 1
    je .is_closed_spsc
    mov rax, qword [rdi + MPMC_TAIL]
    bt rax, 63
    jc .is_closed_yes
    jmp .is_closed_no
.is_closed_spsc:
    cmp dword [rdi + 32], 0
    jne .is_closed_yes
.is_closed_no:
    xor eax, eax
    ret
.is_closed_yes:
    mov eax, 1
    ret

; Wake a parked receiver once. Used by send_batch after publishing a whole
; batch, where signalling per value would cost a futex call per value. A
; consumer that registers after the waiter check recovers on the bounded park
; timeout, so skipping the wake when no one is parked is safe.
protea_channel_mpsc_signal:
    test rdi, rdi
    jz .mpsc_signal_done
    mov r9, rdi
    cmp dword [r9 + MPMC_RECV_WAITERS], 0
    je .mpsc_signal_done
.mpsc_signal_lock_retry:
    cmp dword [r9 + MPMC_RECV_LOCK], 0
    jne .mpsc_signal_lock_spin
    xor eax, eax
    mov edx, 1
    lock cmpxchg dword [r9 + MPMC_RECV_LOCK], edx
    je .mpsc_signal_locked
.mpsc_signal_lock_spin:
    pause
    jmp .mpsc_signal_lock_retry
.mpsc_signal_locked:
    cmp dword [r9 + MPMC_RECV_WAITERS], 0
    je .mpsc_signal_unlock
    inc dword [r9 + MPMC_RECV_EPOCH]
    mov dword [r9 + MPMC_RECV_LOCK], 0
    lea rdi, [r9 + MPMC_RECV_EPOCH]
    mov esi, FUTEX_WAKE
    mov edx, 1
    mov eax, SYS_FUTEX
    syscall
    ret
.mpsc_signal_unlock:
    mov dword [r9 + MPMC_RECV_LOCK], 0
.mpsc_signal_done:
    ret

; Non-blocking send for mode-2/3 channels: returns 1 when the value was
; enqueued and 0 when the ring is full, the channel is closed, or the
; reservation lost a race against another producer. It never waits for space,
; but it still wakes a parked receiver.
protea_channel_mc_try_send:
    test rdi, rdi
    jz .mc_try_send_fail
    mov r9, rdi
    mov r8, rsi
.mc_try_send_retry:
    mov r10, qword [r9 + MPMC_TAIL]
    bt r10, 63
    jc .mc_try_send_fail
    mov r11, qword [r9 + MPMC_CACHED_HEAD]
    mov rax, r10
    sub rax, r11
    cmp rax, qword [r9]
    jb .mc_try_send_space
    mov r11, qword [r9 + MPMC_HEAD]
    mov qword [r9 + MPMC_CACHED_HEAD], r11
    mov rax, r10
    sub rax, r11
    cmp rax, qword [r9]
    jae .mc_try_send_fail
.mc_try_send_space:
    mov rcx, r10
    and rcx, qword [r9 + CHANNEL_RING_MASK]
    mov rsi, qword [r9 + CHANNEL_MPSC_SEQ]
    mov rax, rcx
    mov ecx, dword [r9 + CHANNEL_MPSC_SEQ_SHIFT]
    shl rax, cl
    add rsi, rax
    cmp qword [r9 + CHANNEL_MODE], 2
    je .mc_try_send_slot
    cmp qword [r9], 128
    jbe .mc_try_send_slot
    cmp qword [rsi], r10
    jne .mc_try_send_fail
.mc_try_send_slot:
    lea rdx, [r10 + 1]
    mov rax, r10
    lock cmpxchg qword [r9 + MPMC_TAIL], rdx
    jne .mc_try_send_fail
    mov qword [rsi + 8], r8
    lea rax, [r10 + 1]
    mov qword [rsi], rax
    cmp dword [r9 + MPMC_RECV_WAITERS], 0
    je .mc_try_send_ok
    cmp dword [r9 + CHANNEL_SIGNAL_DEFER], 0
    jne .mc_try_send_ok
    call protea_channel_mpsc_signal
.mc_try_send_ok:
    mov eax, 1
    ret
.mc_try_send_fail:
    xor eax, eax
    ret

; Public non-blocking entry points: they select the SPSC implementation for
; single-producer channels and the shared implementation otherwise.
protea_channel_send_try:
    test rdi, rdi
    jz .send_try_fail
    cmp qword [rdi + CHANNEL_MODE], 1
    je protea_channel_spsc_try_send
    jmp protea_channel_mc_try_send
.send_try_fail:
    xor eax, eax
    ret

protea_channel_recv_try:
    test rdi, rdi
    jz .recv_try_empty
    cmp qword [rdi + CHANNEL_MODE], 1
    je protea_channel_spsc_try_recv
    jmp protea_channel_mc_try_recv
.recv_try_empty:
    xor eax, eax
    xor edx, edx
    ret

; MPSC channels share the bounded ring block and serialized producer path with
; MPMC, but promise exactly one consumer. Mode 2 lets recv use a lock-free
; consumer fast path; the consumer lock is acquired only when it must coordinate
; with a producer registering a full-queue waiter.
protea_channel_mpsc_new:
    ; The common constructor already builds the packed four-per-line sequence
    ; layout, and MPSC uses the same stride, so the block is kept as-is. The
    ; ring, header, and cursor protocol are shared.
    push rbx
    push r12
    push r13
    call protea_channel_new
    test rax, rax
    jz .mpsc_new_done
    mov rbx, rax
    mov r12, qword [rbx + CHANNEL_RING_CAPACITY]
    cmp dword [rbx + CHANNEL_MPSC_SEQ_SHIFT], MPSC_SEQ_SHIFT_MPSC
    je .mpsc_new_keep_mcmc
    mov rdi, r12
    shl rdi, MPSC_SEQ_SHIFT_MPSC
    js .mpsc_new_keep_mcmc
    call protea_channel_alloc
    test rax, rax
    js .mpsc_new_keep_mcmc
    mov r13, rax
    xor ecx, ecx
.mpsc_new_init_seq:
    mov rax, rcx
    shl rax, MPSC_SEQ_SHIFT_MPSC
    mov qword [r13 + rax], rcx
    inc rcx
    cmp rcx, r12
    jb .mpsc_new_init_seq

    mov rdi, qword [rbx + CHANNEL_MPSC_SEQ]
    mov rsi, qword [rbx + CHANNEL_MPSC_SEQ_SIZE]
    mov qword [rbx + CHANNEL_MPSC_SEQ], r13
    mov rax, r12
    shl rax, MPSC_SEQ_SHIFT_MPSC
    mov qword [rbx + CHANNEL_MPSC_SEQ_SIZE], rax
    mov dword [rbx + CHANNEL_MPSC_SEQ_SHIFT], MPSC_SEQ_SHIFT_MPSC
    call protea_channel_release
.mpsc_new_keep_mcmc:
    mov qword [rbx + CHANNEL_MODE], 2
    mov dword [rbx + CHANNEL_RECYCLE_SEQ], 0
    mov rax, rbx
.mpsc_new_done:
    pop r13
    pop r12
    pop rbx
    ret

; Construct an SPSC ring as one contiguous block. The fixed 512-byte header is
; followed immediately by the power-of-two slot array. This avoids the separate
; ring block used by MPMC channels and lets SPSC fast paths form the data address
; with LEA instead of loading the buffer pointer from the header.
protea_channel_spsc_new:
    test rdi, rdi
    jle .spsc_new_fail
    push r12
    push r13
    push r14
    mov r12, rdi                    ; requested logical capacity
    cmp rdi, 1
    je .spsc_new_stride_ready
    dec rdi
    bsr rcx, rdi
    inc rcx
    mov rdi, 1
    shl rdi, cl                    ; physical power-of-two capacity
.spsc_new_stride_ready:
    mov rax, 0x0fffffffffffffff
    cmp rdi, rax
    ja .spsc_new_fail_pushed
    mov r14, rdi                    ; keep physical capacity
    mov rsi, rdi
    shl rsi, 3                     ; ring byte size
    jc .spsc_new_fail_pushed
    add rsi, SPSC_HEADER        ; one block: header + ring
    jc .spsc_new_fail_pushed
    mov rdi, rsi
    call protea_channel_alloc
    test rax, rax
    js .spsc_new_fail_pushed
    mov r13, rax                    ; block base / channel handle

    ; Common channel header fields.
    mov qword [r13], r14
    mov qword [r13 + 8], 0
    mov qword [r13 + 16], 0
    mov qword [r13 + 24], 0
    mov dword [r13 + 32], 0
    mov dword [r13 + 36], 0
    mov dword [r13 + 40], 0
    mov dword [r13 + 44], 0
    lea rax, [r13 + SPSC_HEADER]
    mov qword [r13 + 48], rax      ; compatibility pointer for generic helpers
    mov rax, r14
    shl rax, 3
    mov qword [r13 + 56], rax      ; ring byte size (not the total block size)
    mov qword [r13 + 72], SPSC_HEADER

    ; SPSC metadata. Logical capacity can be smaller than physical stride.
    mov qword [r13 + CHANNEL_MODE], 1
    mov qword [r13 + SPSC_CAPACITY], r12
    mov rdx, r14
    dec rdx
    mov qword [r13 + SPSC_MASK], rdx
    mov qword [r13 + SPSC_HEAD], 0
    mov qword [r13 + SPSC_CACHED_TAIL], 0
    mov qword [r13 + SPSC_TAIL], 0
    mov qword [r13 + SPSC_CACHED_HEAD], 0
    mov dword [r13 + SPSC_RECV_WAITERS], 0
    mov dword [r13 + SPSC_RECV_EPOCH], 0
    mov dword [r13 + SPSC_SEND_WAITERS], 0
    mov dword [r13 + SPSC_SEND_EPOCH], 0
    mov dword [r13 + CHANNEL_RECV_WAITERS], 0
    mov dword [r13 + CHANNEL_SEND_WAITERS], 0

    mov rax, r13
    pop r14
    pop r13
    pop r12
    ret
.spsc_new_fail_pushed:
    xor eax, eax
    pop r14
    pop r13
    pop r12
    ret
.spsc_new_fail:
    xor eax, eax
    ret

protea_channel_send:
    test rdi, rdi
    jz .send_fail
    mov r9, rdi
    mov r8, rsi
    cmp qword [r9 + CHANNEL_MODE], 2
    jae protea_channel_mpsc_send
.send_retry:
    cmp dword [r9 + MPMC_SEND_LOCK], 0
    jne .send_spin
    xor eax, eax
    mov edx, 1
    lock cmpxchg dword [r9 + MPMC_SEND_LOCK], edx
    je ..@protea_channel_send_locked
.send_spin:
    ; Read-only backoff polls only the producer lock's cache line.
    pause
    pause
    pause
    pause
    pause
    pause
    pause
    pause
    jmp .send_retry
..@protea_channel_send_locked:
    cmp dword [r9 + 32], 0
    jne .send_closed
    mov r10, qword [r9 + MPMC_TAIL]
    mov r11, qword [r9 + MPMC_CACHED_HEAD]
    mov rax, r10
    sub rax, r11                    ; conservative occupancy estimate
    cmp rax, qword [r9]             ; exact logical capacity
    jb .send_has_space
    mov r11, qword [r9 + MPMC_HEAD] ; refresh only when apparently full
    mov qword [r9 + MPMC_CACHED_HEAD], r11
    mov rax, r10
    sub rax, r11
    cmp rax, qword [r9]
    jae .send_full
.send_has_space:
    ; Waiters are registered under SEND -> RECV. Refresh HEAD when sleepers
    ; exist so a stale cached cursor cannot unnecessarily limit this send.
    mov eax, dword [r9 + MPMC_RECV_WAITERS] ; snapshot under SEND lock
    test eax, eax
    je .send_store_value
    mov r11, qword [r9 + MPMC_HEAD]
    mov qword [r9 + MPMC_CACHED_HEAD], r11
.send_store_value:
    mov rcx, r10
    and rcx, qword [r9 + CHANNEL_RING_MASK]
    mov rsi, qword [r9 + 48]
    mov qword [rsi + rcx * 8], r8
    inc r10
    mov qword [r9 + MPMC_TAIL], r10 ; publish only after slot data
    ; Publish the consumer-visible cursor once per stride, and unconditionally
    ; when a consumer is registered as waiting so a parked reader cannot miss a
    ; partially filled batch. A stride of one makes the mask zero, which
    ; publishes every send.
    mov rcx, qword [r9 + MPMC_PUB_MASK]
    test r10, rcx
    jz .send_publish_tail
    test eax, eax                   ; a waiting consumer must see this value
    jz .send_publish_skip
.send_publish_tail:
    mov qword [r9 + MPMC_PUB_TAIL], r10
.send_publish_skip:
    ; SEND lock prevents new registrations after the snapshot. One wake per
    ; scalar publication handles multiple consumers sleeping on an empty ring.
    test eax, eax
    je .send_unlock
    inc dword [r9 + MPMC_RECV_EPOCH]
    mov dword [r9 + MPMC_SEND_LOCK], 0
    lea rdi, [r9 + MPMC_RECV_EPOCH]
    mov esi, FUTEX_WAKE
    mov edx, 1
    mov eax, SYS_FUTEX
    syscall
    mov eax, 1
    ret
.send_unlock:
    mov dword [r9 + MPMC_SEND_LOCK], 0
    mov eax, 1
    ret
.send_full:
    ; A short bounded spin while retaining SEND_LOCK lets the consumer publish
    ; HEAD without paying a futex round trip for transient full states. The
    ; consumer never needs SEND_LOCK to make progress, so a full ring always
    ; resolves here. If no slot is freed quickly, fall through to the unchanged
    ; SEND -> RECV waiter-registration protocol.
%if (MPMC_SEND_ADAPTIVE_SPINS > 0) || (MPSC_SEND_ADAPTIVE_SPINS > 0)
    mov ecx, MPMC_SEND_ADAPTIVE_SPINS
    cmp qword [r9 + CHANNEL_MODE], 2
    jne .send_full_budget
    mov ecx, MPSC_SEND_ADAPTIVE_SPINS
.send_full_budget:
    test ecx, ecx
    jz .send_wait_recv_retry
    ; Small rings hand off one slot at a time, so they keep the per-PAUSE
    ; poll; larger rings amortise the HEAD load over a group of pauses.
    cmp qword [r9], 64
    jb .send_full_spin_tight
.send_full_spin:
    ; Group the pauses and poll HEAD once per group: the consumer publishes
    ; HEAD on every receive, so reading it after each PAUSE invalidated that
    ; line and made a full-ring spin slow the consumer down.
%rep 8
    pause
%endrep
    mov r10, qword [r9 + MPMC_TAIL]
    mov r11, qword [r9 + MPMC_HEAD]
    mov qword [r9 + MPMC_CACHED_HEAD], r11
    mov rax, r10
    sub rax, r11
    cmp rax, qword [r9]
    jb .send_has_space
    sub ecx, 8
    jg .send_full_spin
    jmp .send_wait_recv_retry
.send_full_spin_tight:
    pause
    mov r10, qword [r9 + MPMC_TAIL]
    mov r11, qword [r9 + MPMC_HEAD]
    mov qword [r9 + MPMC_CACHED_HEAD], r11
    mov rax, r10
    sub rax, r11
    cmp rax, qword [r9]
    jb .send_has_space
    dec ecx
    jnz .send_full_spin_tight
%endif
    ; Keep the producer lock held until the existing dual-lock recheck, so
    ; another producer cannot invalidate the capacity snapshot.
.send_wait_recv_retry:
    cmp dword [r9 + MPMC_RECV_LOCK], 0
    jne .send_wait_recv_spin
    xor eax, eax
    mov edx, 1
    lock cmpxchg dword [r9 + MPMC_RECV_LOCK], edx
    je .send_wait_both_locked
.send_wait_recv_spin:
    pause
    jmp .send_wait_recv_retry
.send_wait_both_locked:
    mov r10, qword [r9 + MPMC_TAIL]
    mov r11, qword [r9 + MPMC_HEAD]
    mov qword [r9 + MPMC_CACHED_HEAD], r11
    mov rax, r10
    sub rax, r11
    cmp rax, qword [r9]
    jb .send_wait_retry_now
    cmp dword [r9 + 32], 0
    jne .send_wait_closed
    mov r10d, dword [r9 + MPMC_SEND_EPOCH]
    lock inc dword [r9 + MPMC_SEND_WAITERS]
    mov dword [r9 + MPMC_RECV_LOCK], 0
    mov dword [r9 + MPMC_SEND_LOCK], 0
    lea rdi, [r9 + MPMC_SEND_EPOCH]
    mov esi, FUTEX_WAIT
    mov edx, r10d
    xor r10d, r10d
    mov eax, SYS_FUTEX
    syscall
    lock dec dword [r9 + MPMC_SEND_WAITERS]
    cmp qword [r9 + CHANNEL_MODE], 2
    je ..@protea_channel_mpsc_send_retry
    jmp .send_retry
.send_wait_retry_now:
    mov dword [r9 + MPMC_RECV_LOCK], 0
    mov dword [r9 + MPMC_SEND_LOCK], 0
    cmp qword [r9 + CHANNEL_MODE], 2
    je ..@protea_channel_mpsc_send_retry
    jmp .send_retry
.send_wait_closed:
    mov dword [r9 + MPMC_RECV_LOCK], 0
.send_closed:
    mov dword [r9 + MPMC_SEND_LOCK], 0
    xor eax, eax
    ret
.send_fail:
    xor eax, eax
    ret

; MPSC shares the same locked publication/wait body as MPMC, but has its
; own producer-lock acquisition loop so its PAUSE budget can be tuned without
; changing the general MPMC path. Full-queue and receive-empty budgets remain
; controlled independently by MPSC_SEND_ADAPTIVE_SPINS and
; MPSC_RECV_ADAPTIVE_SPINS.
protea_channel_mpsc_send:
    test rdi, rdi
    jz .mpsc_send_fail
    mov r9, rdi
    mov r8, rsi

; Fast path: reserve a unique queue position with CAS on TAIL. The high bit
; of TAIL is the close bit; positions occupy the low 63 bits. Slot sequence
; publication makes an enqueue visible only after its payload has been stored.
..@protea_channel_mpsc_send_retry:
.mpsc_send_retry:
    mov r10, qword [r9 + MPMC_TAIL]

.mpsc_send_retry_tail_loaded:
    bt r10, 63
    jc .mpsc_send_fail
    ; Conservative producer-side HEAD cache.
    mov r11, qword [r9 + MPMC_CACHED_HEAD]
    mov rax, r10
    sub rax, r11
    cmp rax, qword [r9]
    jb .mpsc_send_capacity_ok

    mov r11, qword [r9 + MPMC_HEAD]
    mov qword [r9 + MPMC_CACHED_HEAD], r11
    mov rax, r10
    sub rax, r11
    cmp rax, qword [r9]
    jae .mpsc_send_full

.mpsc_send_capacity_ok:

    mov rcx, r10
    and rcx, qword [r9 + CHANNEL_RING_MASK]
    mov rsi, qword [r9 + CHANNEL_MPSC_SEQ]
    mov rax, rcx
    mov ecx, dword [r9 + CHANNEL_MPSC_SEQ_SHIFT]
    shl rax, cl
    add rsi, rax                    ; per-slot payload+sequence address
    ; The MPSC receiver and small mode-3 rings (up to 128 slots) use the
    ; producer-owned sequence variant: every consumer publishes HEAD only after
    ; loading the payload, so the capacity check is enough and the slot sequence
    ; is not recycled. Larger mode-3 rings keep the recycled-sequence handshake,
    ; which measured faster once the producer runs far ahead.
    cmp qword [r9 + CHANNEL_MODE], 2
    je .mpsc_send_slot_ready        ; MPSC receiver never recycles sequences
    cmp qword [r9], 128
    jbe .mpsc_send_slot_ready
    cmp qword [rsi], r10            ; slot must belong to this position
    jne .mpsc_send_retry
.mpsc_send_slot_ready:

    lea rdx, [r10 + 1]
    mov rax, r10
    lock cmpxchg qword [r9 + MPMC_TAIL], rdx
    je .mpsc_send_reserved

    ; Reuse the TAIL value returned by a failed CMPXCHG.
    mov r10, rax
%if MPSC_SEND_RETRY_PAUSES > 0
    %rep MPSC_SEND_RETRY_PAUSES
    pause
    %endrep
%endif
    jmp .mpsc_send_retry_tail_loaded

.mpsc_send_reserved:
    ; RSI addresses the slot: payload at +8, sequence at +0. MPMC pads each
    ; slot to a cache line; MPSC packs four per line.
    mov qword [rsi + 8], r8
    lea rax, [r10 + 1]
    mov qword [rsi], rax
    ; Publish the slot sequence with a plain store. The receiver-waiter
    ; observations below are hopeful: a receiver that registers between this
    ; store and those checks is not woken here; it wakes on
    ; MPSC_PARK_TIMEOUT_NS and rechecks the slot sequence.

    ; Waiter registration is serialized by RECV_LOCK on the slow path only.
    ; Check the lock before the waiter count so a concurrent registration
    ; cannot slip between the two observations and lose its wakeup.
    cmp dword [r9 + MPMC_RECV_LOCK], 0
    jne .mpsc_send_signal_recv
    cmp dword [r9 + MPMC_RECV_WAITERS], 0
    je .mpsc_send_success
.mpsc_send_signal_recv:
    cmp dword [r9 + CHANNEL_SIGNAL_DEFER], 0
    jne .mpsc_send_success
    ; Batched parking: a receiver that requested a batch is woken only once
    ; enough values are ready. Reading HEAD is cheap because the parked
    ; receiver is not advancing it; the park timeout covers the residue.
    mov eax, dword [r9 + MPMC_PARK_BATCH]
    cmp eax, 1
    jbe .mpsc_send_signal_lock_retry
    mov r11, qword [r9 + MPMC_HEAD]
    lea rcx, [r10 + 1]
    sub rcx, r11
    cmp ecx, eax
    jb .mpsc_send_success
.mpsc_send_signal_lock_retry:
    cmp dword [r9 + MPMC_RECV_LOCK], 0
    jne .mpsc_send_signal_lock_spin
    xor eax, eax
    mov edx, 1
    lock cmpxchg dword [r9 + MPMC_RECV_LOCK], edx
    je .mpsc_send_signal_locked
.mpsc_send_signal_lock_spin:
    pause
    jmp .mpsc_send_signal_lock_retry
.mpsc_send_signal_locked:
    cmp dword [r9 + MPMC_RECV_WAITERS], 0
    je .mpsc_send_signal_unlock
    inc dword [r9 + MPMC_RECV_EPOCH]
    mov dword [r9 + MPMC_RECV_LOCK], 0
    lea rdi, [r9 + MPMC_RECV_EPOCH]
    mov esi, FUTEX_WAKE
    mov edx, 1
    mov eax, SYS_FUTEX
    syscall
    mov eax, 1
    ret
.mpsc_send_signal_unlock:
    mov dword [r9 + MPMC_RECV_LOCK], 0
.mpsc_send_success:
    mov eax, 1
    ret

; Full queue: spin briefly, then register a sender under RECV_LOCK and recheck
; capacity before sleeping. The single consumer uses the same lock when it
; publishes freed slots and wakes blocked producers.
.mpsc_send_full:
%if MPSC_SEND_ADAPTIVE_SPINS > 0
    mov ecx, dword [r9 + CHANNEL_SPIN_SEND]
    test ecx, ecx
    jz .mpsc_send_full_spin_done
    cmp qword [r9], 64
    jb .mpsc_send_full_spin_tight
.mpsc_send_full_spin:
    ; Poll HEAD once per group of pauses. HEAD is consumer-owned and written
    ; on every receive; a per-PAUSE load ping-pongs that cache line and turns
    ; the full-ring spin into the throughput tail. TAIL stays producer-owned,
    ; so its close-bit check remains per group.
%rep 8
    pause
%endrep
    mov r10, qword [r9 + MPMC_TAIL]
    bt r10, 63
    jc .mpsc_send_fail
    mov r11, qword [r9 + MPMC_HEAD]
    mov rax, r10
    sub rax, r11
    cmp rax, qword [r9]
    jb .mpsc_send_retry
    sub ecx, 8
    jg .mpsc_send_full_spin
    jmp .mpsc_send_full_spin_done
.mpsc_send_full_spin_tight:
    pause
    mov r10, qword [r9 + MPMC_TAIL]
    bt r10, 63
    jc .mpsc_send_fail
    mov r11, qword [r9 + MPMC_HEAD]
    mov rax, r10
    sub rax, r11
    cmp rax, qword [r9]
    jb .mpsc_send_retry
    dec ecx
    jnz .mpsc_send_full_spin_tight
%endif
.mpsc_send_full_spin_done:
.mpsc_send_wait_lock_retry:
    cmp dword [r9 + MPMC_RECV_LOCK], 0
    jne .mpsc_send_wait_lock_spin
    xor eax, eax
    mov edx, 1
    lock cmpxchg dword [r9 + MPMC_RECV_LOCK], edx
    je .mpsc_send_wait_locked
.mpsc_send_wait_lock_spin:
    pause
    jmp .mpsc_send_wait_lock_retry
.mpsc_send_wait_locked:
    mov r10, qword [r9 + MPMC_TAIL]
    bt r10, 63
    jc .mpsc_send_wait_closed
    mov r11, qword [r9 + MPMC_HEAD]
    mov rax, r10
    sub rax, r11
    cmp rax, qword [r9]
    jb .mpsc_send_wait_retry_now

    mov r10d, dword [r9 + MPMC_SEND_EPOCH]
    lock inc dword [r9 + MPMC_SEND_WAITERS]
    mov dword [r9 + MPMC_RECV_LOCK], 0
    lea rdi, [r9 + MPMC_SEND_EPOCH]
    mov esi, FUTEX_WAIT
    mov edx, r10d
    ; Bounded park: the fence-free sequence publication relies on this timeout
    ; to recover a wakeup that a racing registration missed.
    sub rsp, 16
    mov qword [rsp], 0
    mov qword [rsp + 8], MPSC_PARK_TIMEOUT_NS
    mov r10, rsp
    mov eax, SYS_FUTEX
    syscall
    add rsp, 16
    lock dec dword [r9 + MPMC_SEND_WAITERS]
    jmp .mpsc_send_retry
.mpsc_send_wait_retry_now:
    mov dword [r9 + MPMC_RECV_LOCK], 0
    jmp .mpsc_send_retry
.mpsc_send_wait_closed:
    mov dword [r9 + MPMC_RECV_LOCK], 0
.mpsc_send_fail:
    xor eax, eax
    ret

; SPSC fast path: exactly one producer and one consumer may use this handle.
protea_channel_spsc_send:
    test rdi, rdi
    jz .spsc_send_fail
    mov r9, rdi
    mov r8, rsi
.spsc_send_retry:
    cmp dword [r9 + 32], 0
    jne .spsc_send_closed
    mov r10, qword [r9 + SPSC_TAIL] ; producer-owned sequence
    mov rax, r10
    sub rax, qword [r9 + SPSC_CACHED_HEAD]
    cmp rax, qword [r9 + SPSC_CAPACITY]
    jb .spsc_send_has_space
    mov rcx, qword [r9 + SPSC_HEAD]
    mov qword [r9 + SPSC_CACHED_HEAD], rcx
    mov rax, r10
    sub rax, rcx
    cmp rax, qword [r9 + SPSC_CAPACITY]
    jae .spsc_send_full
.spsc_send_has_space:
    mov rcx, r10
    and rcx, qword [r9 + SPSC_MASK]
    lea rdx, [r9 + SPSC_HEADER]
    mov qword [rdx + rcx * 8], r8
    inc r10
    ; Publish TAIL after writing the slot with a plain store: the payload is
    ; stored first, so a consumer that observes TAIL also observes it. The
    ; waiter check is a hopeful plain load, and the locked XCHG below is the
    ; Store->Load barrier, so it runs only when a receiver may actually be
    ; parked. A registration that races this load is covered by the bounded
    ; park timeout instead of by a per-message fence.
    mov qword [r9 + SPSC_TAIL], r10
    cmp dword [r9 + SPSC_RECV_WAITERS], 0
    je .spsc_send_success
    xor eax, eax
    xchg dword [r9 + SPSC_RECV_WAITERS], eax ; barrier + consume a waiter
    test eax, eax
    jz .spsc_send_success
    lock inc dword [r9 + SPSC_RECV_EPOCH]
    lea rdi, [r9 + SPSC_RECV_EPOCH]
    mov esi, FUTEX_WAKE
    mov edx, 1
    mov eax, SYS_FUTEX
    syscall
.spsc_send_success:
    mov eax, 1
    ret
.spsc_send_full:
    mov r11d, 256
    ; Small rings hand off one slot at a time, so they keep the per-PAUSE
    ; poll; larger rings amortise the HEAD load over a group of pauses, the
    ; same way the MPMC/MPSC full-ring spin does.
    cmp qword [r9 + SPSC_CAPACITY], 64
    jb .spsc_send_spin_tight
.spsc_send_spin:
%rep 8
    pause
%endrep
    mov rax, qword [r9 + SPSC_TAIL]
    mov rcx, qword [r9 + SPSC_HEAD]
    mov qword [r9 + SPSC_CACHED_HEAD], rcx
    sub rax, rcx
    cmp rax, qword [r9 + SPSC_CAPACITY]
    jb .spsc_send_retry
    sub r11d, 8
    jg .spsc_send_spin
    jmp .spsc_send_wait
.spsc_send_spin_tight:
    pause
    mov rax, qword [r9 + SPSC_TAIL]
    mov rcx, qword [r9 + SPSC_HEAD]
    mov qword [r9 + SPSC_CACHED_HEAD], rcx
    sub rax, rcx
    cmp rax, qword [r9 + SPSC_CAPACITY]
    jb .spsc_send_retry
    dec r11d
    jnz .spsc_send_spin_tight
.spsc_send_wait:
    mov r10d, dword [r9 + SPSC_SEND_EPOCH]
    mov eax, 1
    xchg dword [r9 + SPSC_SEND_WAITERS], eax
    cmp dword [r9 + 32], 0
    jne .spsc_send_closed
    mov rax, qword [r9 + SPSC_TAIL]
    mov rcx, qword [r9 + SPSC_HEAD]
    mov qword [r9 + SPSC_CACHED_HEAD], rcx
    sub rax, rcx
    cmp rax, qword [r9 + SPSC_CAPACITY]
    jb .spsc_send_retry
    lea rdi, [r9 + SPSC_SEND_EPOCH]
    mov esi, FUTEX_WAIT
    mov edx, r10d
    sub rsp, 16
    mov qword [rsp], 0
    mov qword [rsp + 8], SPSC_PARK_TIMEOUT_NS
    mov r10, rsp
    mov eax, SYS_FUTEX
    syscall
    add rsp, 16
    xor eax, eax
    xchg dword [r9 + SPSC_SEND_WAITERS], eax
    jmp .spsc_send_retry

.spsc_send_closed:
.spsc_send_fail:
    xor eax, eax
    ret

protea_channel_recv:
    test rdi, rdi
    jz .recv_null
    mov r9, rdi
    cmp qword [r9 + CHANNEL_MODE], 2
    je protea_channel_mpsc_recv     ; single consumer: HEAD release, no recycle
    ja protea_channel_mc_recv
.recv_retry:
    cmp dword [r9 + MPMC_RECV_LOCK], 0
    jne .recv_spin
    xor eax, eax
    mov edx, 1
    lock cmpxchg dword [r9 + MPMC_RECV_LOCK], edx
    je .recv_locked
.recv_spin:
    ; Consumer contention is isolated from producer lock traffic.
    pause
    pause
    pause
    pause
    pause
    pause
    pause
    pause
    jmp .recv_retry
.recv_locked:
    mov r10, qword [r9 + MPMC_HEAD]
    mov r11, qword [r9 + MPMC_CACHED_TAIL]
    cmp r10, r11
    jb .recv_has_data               ; cached cursor still ahead of HEAD
    mov r11, qword [r9 + MPMC_PUB_TAIL]
    cmp r10, r11
    jb .recv_adopt_tail
    ; A zero budget means the stride is one: every send publishes, so there is
    ; nothing to wait for and the exact cursor is next. Otherwise wait one
    ; publication window so a whole stride is drained per transfer.
    mov ecx, dword [r9 + MPMC_PUB_WAIT]
    test ecx, ecx
    jz .recv_exact_tail
.recv_batch_wait_spin:
    pause
    mov r11, qword [r9 + MPMC_PUB_TAIL]
    cmp r10, r11
    jb .recv_adopt_tail
    dec ecx
    jnz .recv_batch_wait_spin
.recv_exact_tail:
    ; Read the exact tail once to expose the residue below the next publication
    ; boundary, or every value when this ring cannot batch at all.
    mov r11, qword [r9 + MPMC_TAIL]
    cmp r10, r11
    jb .recv_adopt_tail
    je .recv_empty
    jmp .recv_empty                 ; HEAD beyond TAIL: treat as empty
.recv_adopt_tail:
    mov qword [r9 + MPMC_CACHED_TAIL], r11
    jmp .recv_has_data
.recv_has_data:
    mov rax, r10
    and rax, qword [r9 + CHANNEL_RING_MASK]
    mov rcx, qword [r9 + 48]
    mov r8, qword [rcx + rax * 8]
    inc r10
    mov qword [r9 + MPMC_HEAD], r10 ; publish consumed slot
    cmp dword [r9 + MPMC_SEND_WAITERS], 0
    je .recv_unlock
    inc dword [r9 + MPMC_SEND_EPOCH]
    mov dword [r9 + MPMC_RECV_LOCK], 0
    lea rdi, [r9 + MPMC_SEND_EPOCH]
    mov esi, FUTEX_WAKE
    mov edx, 1
    mov eax, SYS_FUTEX
    syscall
    mov rax, r8
    mov edx, 1
    ret
.recv_unlock:
    mov dword [r9 + MPMC_RECV_LOCK], 0
    mov rax, r8
    mov edx, 1
    ret
.recv_empty:
    cmp dword [r9 + 32], 0
    jne .recv_closed_now
%if MPMC_RECV_ADAPTIVE_SPINS > 0
    ; Mirror the producer-side budget: spin briefly on the empty state before
    ; registering a waiter. RECV_LOCK is retained, which is safe because a
    ; producer publishes with SEND_LOCK only and an empty ring cannot be full.
    mov ecx, MPMC_RECV_ADAPTIVE_SPINS
.recv_empty_spin:
    pause
    mov r10, qword [r9 + MPMC_HEAD]
    mov r11, qword [r9 + MPMC_TAIL]
    mov qword [r9 + MPMC_CACHED_TAIL], r11
    cmp r10, r11
    jne .recv_has_data
    dec ecx
    jnz .recv_empty_spin
%endif
    ; Drop RECV before taking locks in the global SEND -> RECV order.
    mov dword [r9 + MPMC_RECV_LOCK], 0
.recv_wait_send_retry:
    cmp dword [r9 + MPMC_SEND_LOCK], 0
    jne .recv_wait_send_spin
    xor eax, eax
    mov edx, 1
    lock cmpxchg dword [r9 + MPMC_SEND_LOCK], edx
    je .recv_wait_recv_retry
.recv_wait_send_spin:
    pause
    jmp .recv_wait_send_retry
.recv_wait_recv_retry:
    cmp dword [r9 + MPMC_RECV_LOCK], 0
    jne .recv_wait_recv_spin
    xor eax, eax
    mov edx, 1
    lock cmpxchg dword [r9 + MPMC_RECV_LOCK], edx
    je .recv_wait_both_locked
.recv_wait_recv_spin:
    pause
    jmp .recv_wait_recv_retry
.recv_wait_both_locked:
    mov r10, qword [r9 + MPMC_HEAD]
    mov r11, qword [r9 + MPMC_TAIL]
    mov qword [r9 + MPMC_CACHED_TAIL], r11
    cmp r10, r11
    jne .recv_wait_retry_now
    cmp dword [r9 + 32], 0
    jne .recv_wait_closed
    mov r10d, dword [r9 + MPMC_RECV_EPOCH]
    lock inc dword [r9 + MPMC_RECV_WAITERS]
    mov dword [r9 + MPMC_RECV_LOCK], 0
    mov dword [r9 + MPMC_SEND_LOCK], 0
    lea rdi, [r9 + MPMC_RECV_EPOCH]
    mov esi, FUTEX_WAIT
    mov edx, r10d
    xor r10d, r10d
    mov eax, SYS_FUTEX
    syscall
    lock dec dword [r9 + MPMC_RECV_WAITERS]
    jmp .recv_retry
.recv_wait_retry_now:
    mov dword [r9 + MPMC_RECV_LOCK], 0
    mov dword [r9 + MPMC_SEND_LOCK], 0
    jmp .recv_retry
.recv_wait_closed:
    mov dword [r9 + MPMC_RECV_LOCK], 0
    mov dword [r9 + MPMC_SEND_LOCK], 0
    xor eax, eax
    xor edx, edx
    ret
.recv_closed_now:
    mov dword [r9 + MPMC_RECV_LOCK], 0
    xor eax, eax
    xor edx, edx
    ret
.recv_null:
    xor eax, eax
    xor edx, edx
    ret

; MPSC receive: exactly one consumer may call this API. The common dequeue
; path owns HEAD by contract, so it does not acquire MPMC_RECV_LOCK for every
; item. That lock is used only for the rare handoff with a producer that is
; registering a full-queue waiter, and on the empty/futex slow path.
protea_channel_mpsc_recv:
    test rdi, rdi
    jz .mpsc_recv_null
    mov r9, rdi

; Single-consumer fast path. HEAD is consumer-owned; a slot is ready only
; when its sequence equals HEAD+1, and publishing HEAD both releases the slot
; and reports progress to producers.
.mpsc_recv_retry:
    mov r10, qword [r9 + MPMC_HEAD]
    mov rcx, r10
    and rcx, qword [r9 + CHANNEL_RING_MASK]
    mov rsi, qword [r9 + CHANNEL_MPSC_SEQ]
    mov rax, rcx
    mov ecx, dword [r9 + CHANNEL_MPSC_SEQ_SHIFT]
    shl rax, cl
    add rsi, rax
    mov r11, qword [rsi]
    lea rax, [r10 + 1]
    cmp r11, rax
    jne .mpsc_recv_empty

    mov r8, qword [rsi + 8]
    ; The single consumer releases a slot by publishing HEAD, which happens
    ; after the payload load. Recycling the slot sequence here as well would
    ; cost a cross-core write per message for no extra safety.
    lea rax, [r10 + 1]
    mov qword [r9 + MPMC_HEAD], rax   ; publish consumed position
    ; Fence-free publication: the sender-waiter observations below are hopeful.
    ; A producer that registers between this HEAD store and those checks is not
    ; woken by this release; it wakes on MPSC_PARK_TIMEOUT_NS and rechecks HEAD.

    ; Wake a blocked producer only when a sender may be waiting. RECV_LOCK
    ; protects both sender and receiver waiter registration on this MPSC path.
    cmp dword [r9 + MPMC_RECV_LOCK], 0
    jne .mpsc_recv_signal_senders
    cmp dword [r9 + MPMC_SEND_WAITERS], 0
    je .mpsc_recv_return_value
.mpsc_recv_signal_senders:
.mpsc_recv_signal_lock_retry:
    cmp dword [r9 + MPMC_RECV_LOCK], 0
    jne .mpsc_recv_signal_lock_spin
    xor eax, eax
    mov edx, 1
    lock cmpxchg dword [r9 + MPMC_RECV_LOCK], edx
    je .mpsc_recv_signal_locked
.mpsc_recv_signal_lock_spin:
    pause
    jmp .mpsc_recv_signal_lock_retry
.mpsc_recv_signal_locked:
    cmp dword [r9 + MPMC_SEND_WAITERS], 0
    je .mpsc_recv_signal_unlock
    inc dword [r9 + MPMC_SEND_EPOCH]
    mov dword [r9 + MPMC_RECV_LOCK], 0
    lea rdi, [r9 + MPMC_SEND_EPOCH]
    mov esi, FUTEX_WAKE
    mov edx, 1
    mov eax, SYS_FUTEX
    syscall
    jmp .mpsc_recv_return_value
.mpsc_recv_signal_unlock:
    mov dword [r9 + MPMC_RECV_LOCK], 0
.mpsc_recv_return_value:
    mov rax, r8
    mov edx, 1
    ret

; Empty or temporarily unpublished head slot. A producer may already have
; reserved this position, so the slow path checks the slot sequence again and
; registers a futex waiter under RECV_LOCK. A publishing producer uses the
; same handshake before deciding whether a wake is needed.
.mpsc_recv_empty:
%if MPSC_RECV_ADAPTIVE_SPINS > 0
    mov edi, MPSC_RECV_ADAPTIVE_SPINS
.mpsc_recv_empty_spin:
    pause
    mov r10, qword [r9 + MPMC_HEAD]
    mov rcx, r10
    and rcx, qword [r9 + CHANNEL_RING_MASK]
    mov rsi, qword [r9 + CHANNEL_MPSC_SEQ]
    mov rax, rcx
    mov ecx, dword [r9 + CHANNEL_MPSC_SEQ_SHIFT]
    shl rax, cl
    add rsi, rax
    mov r11, qword [rsi]
    lea rax, [r10 + 1]
    cmp r11, rax
    je .mpsc_recv_retry
    dec edi
    jnz .mpsc_recv_empty_spin
%endif
.mpsc_recv_wait_lock_retry:
    cmp dword [r9 + MPMC_RECV_LOCK], 0
    jne .mpsc_recv_wait_lock_spin
    xor eax, eax
    mov edx, 1
    lock cmpxchg dword [r9 + MPMC_RECV_LOCK], edx
    je .mpsc_recv_wait_locked
.mpsc_recv_wait_lock_spin:
    pause
    jmp .mpsc_recv_wait_lock_retry
.mpsc_recv_wait_locked:
    mov r10, qword [r9 + MPMC_HEAD]
    mov rcx, r10
    and rcx, qword [r9 + CHANNEL_RING_MASK]
    mov rsi, qword [r9 + CHANNEL_MPSC_SEQ]
    mov rax, rcx
    mov ecx, dword [r9 + CHANNEL_MPSC_SEQ_SHIFT]
    shl rax, cl
    add rsi, rax
    mov r11, qword [rsi]
    lea rax, [r10 + 1]
    cmp r11, rax
    je .mpsc_recv_wait_retry_now

    ; If closed and no reservation remains, the queue is fully drained.
    ; A reserved-but-unpublished item must still be awaited after close.
    mov r11, qword [r9 + MPMC_TAIL]
    mov rax, r11
    btr rax, 63
    cmp rax, r10
    jne .mpsc_recv_register_waiter
    bt r11, 63
    jc .mpsc_recv_wait_closed

.mpsc_recv_register_waiter:
    mov r10d, dword [r9 + MPMC_RECV_EPOCH]
    lock inc dword [r9 + MPMC_RECV_WAITERS]
    mov dword [r9 + MPMC_RECV_LOCK], 0
    lea rdi, [r9 + MPMC_RECV_EPOCH]
    mov esi, FUTEX_WAIT
    mov edx, r10d
    ; Bounded park: see MPSC_PARK_TIMEOUT_NS.
    sub rsp, 16
    mov qword [rsp], 0
    mov qword [rsp + 8], MPSC_PARK_TIMEOUT_NS
    mov r10, rsp
    mov eax, SYS_FUTEX
    syscall
    add rsp, 16
    lock dec dword [r9 + MPMC_RECV_WAITERS]
    jmp .mpsc_recv_retry

.mpsc_recv_wait_retry_now:
    mov dword [r9 + MPMC_RECV_LOCK], 0
    jmp .mpsc_recv_retry
.mpsc_recv_wait_closed:
    mov dword [r9 + MPMC_RECV_LOCK], 0
    xor eax, eax
    xor edx, edx
.mpsc_recv_null:
    ret

; Lock-free multi-consumer receive. HEAD is claimed with CMPXCHG so several
; consumers can dequeue concurrently; a slot is ready when its sequence equals
; HEAD+1, and it is returned to producers as HEAD+physical_capacity only after
; the payload has been read. Locks remain in the slow path for waiter
; registration, matching the MPSC handshake.
protea_channel_mc_recv:
    test rdi, rdi
    jz .mc_recv_null
    mov r9, rdi
.mc_recv_retry:
    mov r10, qword [r9 + MPMC_HEAD]
    mov rcx, r10
    and rcx, qword [r9 + CHANNEL_RING_MASK]
    mov rsi, qword [r9 + CHANNEL_MPSC_SEQ]
    mov rax, rcx
    shl rax, MPSC_SEQ_SHIFT
    add rsi, rax
    mov r11, qword [rsi]
    lea rax, [r10 + 1]
    cmp r11, rax
    jne .mc_recv_empty
    cmp qword [r9], 128
    ja .mc_recv_recycle_claim
    ; Small-ring fast path: load before claiming HEAD so HEAD is never published
    ; ahead of the payload read, and leave the sequence producer-owned. A
    ; losing CAS discards this load and retries.
    mov r8, qword [rsi + 8]
    mov rax, r10
    lea rdx, [r10 + 1]
    lock cmpxchg qword [r9 + MPMC_HEAD], rdx
    jne .mc_recv_retry
    jmp .mc_recv_claimed
.mc_recv_recycle_claim:
    mov rax, r10
    lea rdx, [r10 + 1]
    lock cmpxchg qword [r9 + MPMC_HEAD], rdx
    jne .mc_recv_retry
    mov r8, qword [rsi + 8]
    mov rax, qword [r9 + CHANNEL_RING_CAPACITY]
    add rax, r10
    mov qword [rsi], rax
.mc_recv_claimed:
    ; Wake a blocked producer only when one may be waiting. RECV_LOCK (320) and
    ; SEND_WAITERS (324) share one 8-byte word, so a single load decides both.
    mov rax, qword [r9 + MPMC_RECV_LOCK]
    test rax, rax
    jne .mc_recv_signal_senders
    jmp .mc_recv_return_value
.mc_recv_signal_senders:
.mc_recv_signal_lock_retry:
    cmp dword [r9 + MPMC_RECV_LOCK], 0
    jne .mc_recv_signal_lock_spin
    xor eax, eax
    mov edx, 1
    lock cmpxchg dword [r9 + MPMC_RECV_LOCK], edx
    je .mc_recv_signal_locked
.mc_recv_signal_lock_spin:
    pause
    jmp .mc_recv_signal_lock_retry
.mc_recv_signal_locked:
    cmp dword [r9 + MPMC_SEND_WAITERS], 0
    je .mc_recv_signal_unlock
    inc dword [r9 + MPMC_SEND_EPOCH]
    mov dword [r9 + MPMC_RECV_LOCK], 0
    lea rdi, [r9 + MPMC_SEND_EPOCH]
    mov esi, FUTEX_WAKE
    mov edx, 1
    mov eax, SYS_FUTEX
    syscall
    jmp .mc_recv_return_value
.mc_recv_signal_unlock:
    mov dword [r9 + MPMC_RECV_LOCK], 0
.mc_recv_return_value:
    mov rax, r8
    mov edx, 1
    ret
.mc_recv_empty:
%if MPMC_RECV_ADAPTIVE_SPINS > 0
    mov edi, dword [r9 + CHANNEL_SPIN_RECV]
    test edi, edi
    jz .mc_recv_empty_spin_done
.mc_recv_empty_spin:
    pause
    mov r10, qword [r9 + MPMC_HEAD]
    mov rcx, r10
    and rcx, qword [r9 + CHANNEL_RING_MASK]
    mov rsi, qword [r9 + CHANNEL_MPSC_SEQ]
    mov rax, rcx
    shl rax, MPSC_SEQ_SHIFT
    add rsi, rax
    lea rax, [r10 + 1]
    cmp qword [rsi], rax
    je .mc_recv_retry
    dec edi
    jnz .mc_recv_empty_spin
%endif
.mc_recv_empty_spin_done:
.mc_recv_wait_lock_retry:
    cmp dword [r9 + MPMC_RECV_LOCK], 0
    jne .mc_recv_wait_lock_spin
    xor eax, eax
    mov edx, 1
    lock cmpxchg dword [r9 + MPMC_RECV_LOCK], edx
    je .mc_recv_wait_locked
.mc_recv_wait_lock_spin:
    pause
    jmp .mc_recv_wait_lock_retry
.mc_recv_wait_locked:
    mov r10, qword [r9 + MPMC_HEAD]
    mov rcx, r10
    and rcx, qword [r9 + CHANNEL_RING_MASK]
    mov rsi, qword [r9 + CHANNEL_MPSC_SEQ]
    mov rax, rcx
    shl rax, MPSC_SEQ_SHIFT
    add rsi, rax
    lea rax, [r10 + 1]
    cmp qword [rsi], rax
    je .mc_recv_wait_retry_now
    mov r11, qword [r9 + MPMC_TAIL]
    mov rax, r11
    btr rax, 63
    cmp rax, r10
    jne .mc_recv_register_waiter
    bt r11, 63
    jc .mc_recv_wait_closed
.mc_recv_register_waiter:
    mov r10d, dword [r9 + MPMC_RECV_EPOCH]
    lock inc dword [r9 + MPMC_RECV_WAITERS]
    mov dword [r9 + MPMC_RECV_LOCK], 0
    lea rdi, [r9 + MPMC_RECV_EPOCH]
    mov esi, FUTEX_WAIT
    mov edx, r10d
    sub rsp, 16
    mov qword [rsp], 0
    mov qword [rsp + 8], MPSC_PARK_TIMEOUT_NS
    mov r10, rsp
    mov eax, SYS_FUTEX
    syscall
    add rsp, 16
    lock dec dword [r9 + MPMC_RECV_WAITERS]
    jmp .mc_recv_retry
.mc_recv_wait_retry_now:
    mov dword [r9 + MPMC_RECV_LOCK], 0
    jmp .mc_recv_retry
.mc_recv_wait_closed:
    mov dword [r9 + MPMC_RECV_LOCK], 0
    xor eax, eax
    xor edx, edx
.mc_recv_null:
    ret

; Nonblocking multi-consumer receive used to drain a batch. Returns
; RAX=value, RDX=available; losing the HEAD claim reports unavailable.
protea_channel_mc_try_recv:
    test rdi, rdi
    jz .mc_try_recv_empty
    mov r9, rdi
    cmp qword [r9 + CHANNEL_MODE], 2
    je .mc_try_recv_mpsc
    mov r10, qword [r9 + MPMC_HEAD]
    mov rcx, r10
    and rcx, qword [r9 + CHANNEL_RING_MASK]
    mov rsi, qword [r9 + CHANNEL_MPSC_SEQ]
    mov rax, rcx
    shl rax, MPSC_SEQ_SHIFT
    add rsi, rax
    lea rax, [r10 + 1]
    cmp qword [rsi], rax
    jne .mc_try_recv_empty
    cmp qword [r9], 128
    ja .mc_try_recv_recycle_claim
    ; Match the small-ring mc_recv fast path: load before publishing HEAD and
    ; do not recycle the slot sequence. The losing contender reports unavailable.
    mov r8, qword [rsi + 8]
    mov rax, r10
    lea rdx, [r10 + 1]
    lock cmpxchg qword [r9 + MPMC_HEAD], rdx
    jne .mc_try_recv_empty
    mov rax, r8
    mov edx, 1
    ret
.mc_try_recv_recycle_claim:
    mov rax, r10
    lea rdx, [r10 + 1]
    lock cmpxchg qword [r9 + MPMC_HEAD], rdx
    jne .mc_try_recv_empty
    mov r8, qword [rsi + 8]
    mov rax, qword [r9 + CHANNEL_RING_CAPACITY]
    add rax, r10
    mov qword [rsi], rax
    mov rax, r8
    mov edx, 1
    ret
.mc_try_recv_mpsc:
    mov r10, qword [r9 + MPMC_HEAD]
    mov rcx, r10
    and rcx, qword [r9 + CHANNEL_RING_MASK]
    mov rsi, qword [r9 + CHANNEL_MPSC_SEQ]
    mov rax, rcx
    mov ecx, dword [r9 + CHANNEL_MPSC_SEQ_SHIFT]
    shl rax, cl
    add rsi, rax
    lea rax, [r10 + 1]
    cmp qword [rsi], rax
    jne .mc_try_recv_empty
    mov r8, qword [rsi + 8]
    lea rax, [r10 + 1]
    mov qword [r9 + MPMC_HEAD], rax
    mov rax, r8
    mov edx, 1
    ret
.mc_try_recv_empty:
    xor eax, eax
    xor edx, edx
    ret

; Nonblocking SPSC operations. These functions never sleep and never wake
; another participant. Their successful path therefore needs only the x86-64
; TSO release/acquire ordering provided by ordinary aligned MOV loads/stores:
; slot data is stored before TAIL, and a consumer loads TAIL before the slot.
; Full/empty returns immediately. Callers may retry, pause, or yield.
protea_channel_spsc_try_send:
    test rdi, rdi
    jz .spsc_try_send_fail
    mov r9, rdi
    mov r8, rsi
    cmp dword [r9 + 32], 0
    jne .spsc_try_send_fail
    mov r10, qword [r9 + SPSC_TAIL]
    mov rax, r10
    sub rax, qword [r9 + SPSC_CACHED_HEAD]
    cmp rax, qword [r9 + SPSC_CAPACITY]
    jb .spsc_try_send_has_space
    mov rcx, qword [r9 + SPSC_HEAD]
    mov qword [r9 + SPSC_CACHED_HEAD], rcx
    mov rax, r10
    sub rax, rcx
    cmp rax, qword [r9 + SPSC_CAPACITY]
    jae .spsc_try_send_fail
.spsc_try_send_has_space:
    mov rcx, r10
    and rcx, qword [r9 + SPSC_MASK]
    lea rdx, [r9 + SPSC_HEADER]
    mov qword [rdx + rcx * 8], r8
    inc r10
    mov qword [r9 + SPSC_TAIL], r10
    mov eax, 1
    ret
.spsc_try_send_fail:
    xor eax, eax
    ret

; Nonblocking SPSC send for a channel whose lifetime is externally managed.
; Unlike spsc_try_send, this does not read the closed flag. The caller must
; guarantee that close/free cannot race with this operation. It returns false
; only for a null handle or a full ring.
protea_channel_spsc_try_send_unchecked:
    test rdi, rdi
    jz .spsc_try_send_unchecked_fail
    mov r9, rdi
    mov r8, rsi
    mov r10, qword [r9 + SPSC_TAIL]
    mov rax, r10
    sub rax, qword [r9 + SPSC_CACHED_HEAD]
    cmp rax, qword [r9 + SPSC_CAPACITY]
    jb .spsc_try_send_unchecked_has_space
    mov rcx, qword [r9 + SPSC_HEAD]
    mov qword [r9 + SPSC_CACHED_HEAD], rcx
    mov rax, r10
    sub rax, rcx
    cmp rax, qword [r9 + SPSC_CAPACITY]
    jae .spsc_try_send_unchecked_fail
.spsc_try_send_unchecked_has_space:
    mov rcx, r10
    and rcx, qword [r9 + SPSC_MASK]
    lea rdx, [r9 + SPSC_HEADER]
    mov qword [rdx + rcx * 8], r8
    inc r10
    mov qword [r9 + SPSC_TAIL], r10
    mov eax, 1
    ret
.spsc_try_send_unchecked_fail:
    xor eax, eax
    ret

; SPSC receive path. The consumer publishes head only after loading the value.
protea_channel_spsc_recv:
    test rdi, rdi
    jz .spsc_recv_null
    mov r9, rdi
.spsc_recv_retry:
    mov rax, qword [r9 + SPSC_HEAD] ; consumer-owned sequence
    mov r10, qword [r9 + SPSC_CACHED_TAIL]
    cmp rax, r10
    jne .spsc_recv_has_data
    mov r10, qword [r9 + SPSC_TAIL]
    mov qword [r9 + SPSC_CACHED_TAIL], r10
    cmp rax, r10
    je .spsc_recv_empty
.spsc_recv_has_data:
    mov rcx, rax
    and rcx, qword [r9 + SPSC_MASK]
    lea rdx, [r9 + SPSC_HEADER]
    mov r8, qword [rdx + rcx * 8]
    inc rax
    ; Publish the consumed slot before the wake handoff. As on the send side the
    ; store is plain and the waiter check is a hopeful load; the locked XCHG is
    ; the Store->Load barrier and runs only when a sender may be parked. A
    ; registration racing this load is bounded by the park timeout.
    mov qword [r9 + SPSC_HEAD], rax
    cmp dword [r9 + SPSC_SEND_WAITERS], 0
    je .spsc_recv_success
    xor eax, eax
    xchg dword [r9 + SPSC_SEND_WAITERS], eax ; barrier + consume a waiter
    test eax, eax
    jz .spsc_recv_success
    lock inc dword [r9 + SPSC_SEND_EPOCH]
    lea rdi, [r9 + SPSC_SEND_EPOCH]
    mov esi, FUTEX_WAKE
    mov edx, 1
    mov eax, SYS_FUTEX
    syscall
.spsc_recv_success:
    mov rax, r8
    mov edx, 1
    ret
.spsc_recv_empty:
    cmp dword [r9 + 32], 0
    jne .spsc_recv_closed
    mov r11d, 256
.spsc_recv_spin:
    pause
    mov rax, qword [r9 + SPSC_HEAD]
    mov r10, qword [r9 + SPSC_TAIL]
    mov qword [r9 + SPSC_CACHED_TAIL], r10
    cmp rax, r10
    jne .spsc_recv_retry
    cmp dword [r9 + 32], 0
    jne .spsc_recv_closed
    dec r11d
    jnz .spsc_recv_spin
    mov r8d, dword [r9 + SPSC_RECV_EPOCH]
    mov eax, 1
    xchg dword [r9 + SPSC_RECV_WAITERS], eax
    mov rax, qword [r9 + SPSC_HEAD]
    mov r10, qword [r9 + SPSC_TAIL]
    mov qword [r9 + SPSC_CACHED_TAIL], r10
    cmp rax, r10
    jne .spsc_recv_unwait_retry
    cmp dword [r9 + 32], 0
    jne .spsc_recv_unwait_retry
    lea rdi, [r9 + SPSC_RECV_EPOCH]
    mov esi, FUTEX_WAIT
    mov edx, r8d
    ; Bounded park: a wakeup missed by the fence-free publish path is retried
    ; after this timeout, so the receiver cannot sleep past it.
    sub rsp, 16
    mov qword [rsp], 0
    mov qword [rsp + 8], SPSC_PARK_TIMEOUT_NS
    mov r10, rsp
    mov eax, SYS_FUTEX
    syscall
    add rsp, 16
    xor eax, eax
    xchg dword [r9 + SPSC_RECV_WAITERS], eax
    jmp .spsc_recv_retry
.spsc_recv_unwait_retry:
    xor eax, eax
    xchg dword [r9 + SPSC_RECV_WAITERS], eax
    jmp .spsc_recv_retry
.spsc_recv_closed:
    xor eax, eax
    xor edx, edx
    ret
.spsc_recv_null:
    xor eax, eax
    xor edx, edx
    ret

; Nonblocking SPSC receive. The return ABI is RAX=value, RDX=available.
; It intentionally does not inspect waiter flags or issue fences/syscalls.
protea_channel_spsc_try_recv:
    test rdi, rdi
    jz .spsc_try_recv_empty
    mov r9, rdi
    mov rax, qword [r9 + SPSC_HEAD]
    mov r10, qword [r9 + SPSC_CACHED_TAIL]
    cmp rax, r10
    jne .spsc_try_recv_has_data
    mov r10, qword [r9 + SPSC_TAIL]
    mov qword [r9 + SPSC_CACHED_TAIL], r10
    cmp rax, r10
    je .spsc_try_recv_empty
.spsc_try_recv_has_data:
    mov rcx, rax
    and rcx, qword [r9 + SPSC_MASK]
    lea rdx, [r9 + SPSC_HEADER]
    mov r8, qword [rdx + rcx * 8]
    inc rax
    mov qword [r9 + SPSC_HEAD], rax
    mov rax, r8
    mov edx, 1
    ret
.spsc_try_recv_empty:
    xor eax, eax
    xor edx, edx
    ret

; Busy-waiting SPSC operations for callers that dedicate one runnable thread
; to each endpoint. Both endpoints must use the spin API: these functions do
; not register waiters or wake FUTEX sleepers. They drain queued values after
; close; a closed empty queue returns unavailable. The successful path uses
; only aligned MOV operations and PAUSE, with no MFENCE or locked RMW.
protea_channel_spsc_spin_send:
    test rdi, rdi
    jz .spsc_spin_send_closed
    mov r9, rdi
    mov r8, rsi
.spsc_spin_send_retry:
    cmp dword [r9 + 32], 0
    jne .spsc_spin_send_closed
    mov r10, qword [r9 + SPSC_TAIL]
    mov rax, r10
    sub rax, qword [r9 + SPSC_CACHED_HEAD]
    cmp rax, qword [r9 + SPSC_CAPACITY]
    jb .spsc_spin_send_has_space
    mov rcx, qword [r9 + SPSC_HEAD]
    mov qword [r9 + SPSC_CACHED_HEAD], rcx
    mov rax, r10
    sub rax, rcx
    cmp rax, qword [r9 + SPSC_CAPACITY]
    jb .spsc_spin_send_has_space
    pause
    jmp .spsc_spin_send_retry
.spsc_spin_send_has_space:
    mov rcx, r10
    and rcx, qword [r9 + SPSC_MASK]
    lea rdx, [r9 + SPSC_HEADER]
    mov qword [rdx + rcx * 8], r8
    inc r10
    mov qword [r9 + SPSC_TAIL], r10
    mov eax, 1
    ret
.spsc_spin_send_closed:
    xor eax, eax
    ret

protea_channel_spsc_spin_recv:
    test rdi, rdi
    jz .spsc_spin_recv_empty
    mov r9, rdi
.spsc_spin_recv_retry:
    mov rax, qword [r9 + SPSC_HEAD]
    mov r10, qword [r9 + SPSC_CACHED_TAIL]
    cmp rax, r10
    jne .spsc_spin_recv_has_data
    mov r10, qword [r9 + SPSC_TAIL]
    mov qword [r9 + SPSC_CACHED_TAIL], r10
    cmp rax, r10
    jne .spsc_spin_recv_has_data
    cmp dword [r9 + 32], 0
    jne .spsc_spin_recv_empty
    pause
    jmp .spsc_spin_recv_retry
.spsc_spin_recv_has_data:
    mov rcx, rax
    and rcx, qword [r9 + SPSC_MASK]
    lea rdx, [r9 + SPSC_HEADER]
    mov r8, qword [rdx + rcx * 8]
    inc rax
    mov qword [r9 + SPSC_HEAD], rax
    mov rax, r8
    mov edx, 1
    ret
.spsc_spin_recv_empty:
    xor eax, eax
    xor edx, edx
    ret

; Busy-wait SPSC send with no per-item closed-state check. Use only when the
; producer owns the channel lifetime and close/free occur after the producer
; has returned. The consumer must remain active until all values are transferred.
protea_channel_spsc_spin_send_unchecked:
    test rdi, rdi
    jz .spsc_spin_send_unchecked_closed
    mov r9, rdi
    mov r8, rsi
.spsc_spin_send_unchecked_retry:
    mov r10, qword [r9 + SPSC_TAIL]
    mov rax, r10
    sub rax, qword [r9 + SPSC_CACHED_HEAD]
    cmp rax, qword [r9 + SPSC_CAPACITY]
    jb .spsc_spin_send_unchecked_has_space
    mov rcx, qword [r9 + SPSC_HEAD]
    mov qword [r9 + SPSC_CACHED_HEAD], rcx
    mov rax, r10
    sub rax, rcx
    cmp rax, qword [r9 + SPSC_CAPACITY]
    jb .spsc_spin_send_unchecked_has_space
    pause
    jmp .spsc_spin_send_unchecked_retry
.spsc_spin_send_unchecked_has_space:
    mov rcx, r10
    and rcx, qword [r9 + SPSC_MASK]
    lea rdx, [r9 + SPSC_HEADER]
    mov qword [rdx + rcx * 8], r8
    inc r10
    mov qword [r9 + SPSC_TAIL], r10
    mov eax, 1
    ret
.spsc_spin_send_unchecked_closed:
    xor eax, eax
    ret

; Busy-wait SPSC receive for a fixed-count consumer. It deliberately does not
; consult the closed flag; callers must know how many values will be produced.
protea_channel_spsc_spin_recv_unchecked:
    test rdi, rdi
    jz .spsc_spin_recv_unchecked_empty
    mov r9, rdi
.spsc_spin_recv_unchecked_retry:
    mov rax, qword [r9 + SPSC_HEAD]
    mov r10, qword [r9 + SPSC_CACHED_TAIL]
    cmp rax, r10
    jne .spsc_spin_recv_unchecked_has_data
    mov r10, qword [r9 + SPSC_TAIL]
    mov qword [r9 + SPSC_CACHED_TAIL], r10
    cmp rax, r10
    jne .spsc_spin_recv_unchecked_has_data
    pause
    jmp .spsc_spin_recv_unchecked_retry
.spsc_spin_recv_unchecked_has_data:
    mov rcx, rax
    and rcx, qword [r9 + SPSC_MASK]
    lea rdx, [r9 + SPSC_HEADER]
    mov r8, qword [rdx + rcx * 8]
    inc rax
    mov qword [r9 + SPSC_HEAD], rax
    mov rax, r8
    mov edx, 1
    ret
.spsc_spin_recv_unchecked_empty:
    xor eax, eax
    xor edx, edx
    ret

; SPSC batch send; publishes one tail update for each contiguous batch.
protea_channel_spsc_send_batch:
    test rdi, rdi
    jz .spsc_send_batch_zero
    test rdx, rdx
    jle .spsc_send_batch_zero
    push rbx
    push r12
    push r13
    push r14
    push r15
    mov r12, rdi
    mov r13, rsi
    mov r14, rdx
    xor r15d, r15d
.spsc_send_batch_retry:
    cmp dword [r12 + 32], 0
    jne .spsc_send_batch_closed
    mov rbx, qword [r12 + SPSC_TAIL]
    mov rcx, qword [r12 + SPSC_HEAD]
    mov qword [r12 + SPSC_CACHED_HEAD], rcx
    mov rax, rbx
    sub rax, rcx
    mov rdx, qword [r12 + SPSC_CAPACITY]
    sub rdx, rax                    ; free slots = logical capacity - used
    jz .spsc_send_batch_full
    mov r8, r14
    cmp r8, rdx
    cmova r8, rdx                   ; take = min(remaining, free slots)

    mov rax, rbx
    and rax, qword [r12 + SPSC_MASK]
    mov rcx, qword [r12]
    sub rcx, rax                    ; contiguous slots until ring end
    mov r11, r8
    cmp r11, rcx
    cmovb rcx, r11
    mov rdx, rcx                    ; first segment count
    lea rdi, [r12 + SPSC_HEADER]
    lea rdi, [rdi + rax * 8]
    mov rsi, r13
    mov rcx, rdx
    rep movsq
    sub r11, rdx
    jz .spsc_send_batch_copy_done
    lea rdi, [r12 + SPSC_HEADER]
    mov rcx, r11
    rep movsq
.spsc_send_batch_copy_done:
    mov r13, rsi
    lea rax, [rbx + r8]
    ; Publish the completed batch with a plain store, then make a hopeful plain
    ; load of the receiver waiter word. The locked XCHG is the Store->Load
    ; barrier and only runs when a receiver may be parked; a registration that
    ; races this load is bounded by SPSC_PARK_TIMEOUT_NS instead of a fence.
    mov qword [r12 + SPSC_TAIL], rax
    sub r14, r8
    add r15, r8
    cmp dword [r12 + SPSC_RECV_WAITERS], 0
    je .spsc_send_batch_continue
    xor eax, eax
    xchg dword [r12 + SPSC_RECV_WAITERS], eax
    test eax, eax
    jz .spsc_send_batch_continue
    lock inc dword [r12 + SPSC_RECV_EPOCH]
    lea rdi, [r12 + SPSC_RECV_EPOCH]
    mov esi, FUTEX_WAKE
    mov edx, 1
    mov eax, SYS_FUTEX
    syscall
.spsc_send_batch_continue:
    test r14, r14
    jnz .spsc_send_batch_retry
    mov rax, r15
    jmp .spsc_send_batch_done
.spsc_send_batch_full:
    mov r11d, 256
.spsc_send_batch_spin:
    pause
    mov rax, qword [r12 + SPSC_TAIL]
    mov rcx, qword [r12 + SPSC_HEAD]
    mov qword [r12 + SPSC_CACHED_HEAD], rcx
    sub rax, rcx
    cmp rax, qword [r12 + SPSC_CAPACITY]
    jb .spsc_send_batch_retry
    dec r11d
    jnz .spsc_send_batch_spin
    mov r10d, dword [r12 + SPSC_SEND_EPOCH]
    mov eax, 1
    xchg dword [r12 + SPSC_SEND_WAITERS], eax
    cmp dword [r12 + 32], 0
    jne .spsc_send_batch_closed
    mov rax, qword [r12 + SPSC_TAIL]
    mov rcx, qword [r12 + SPSC_HEAD]
    mov qword [r12 + SPSC_CACHED_HEAD], rcx
    sub rax, rcx
    cmp rax, qword [r12 + SPSC_CAPACITY]
    jb .spsc_send_batch_unwait_retry
    lea rdi, [r12 + SPSC_SEND_EPOCH]
    mov esi, FUTEX_WAIT
    mov edx, r10d
    sub rsp, 16
    mov qword [rsp], 0
    mov qword [rsp + 8], SPSC_PARK_TIMEOUT_NS
    mov r10, rsp
    mov eax, SYS_FUTEX
    syscall
    add rsp, 16
    xor eax, eax
    xchg dword [r12 + SPSC_SEND_WAITERS], eax
    jmp .spsc_send_batch_retry
.spsc_send_batch_unwait_closed:
    xor eax, eax
    xchg dword [r12 + SPSC_SEND_WAITERS], eax
    jmp .spsc_send_batch_closed
.spsc_send_batch_unwait_retry:
    xor eax, eax
    xchg dword [r12 + SPSC_SEND_WAITERS], eax
    jmp .spsc_send_batch_retry
.spsc_send_batch_closed:
    xor eax, eax
    xchg dword [r12 + SPSC_SEND_WAITERS], eax
    jmp .spsc_send_batch_retry
.spsc_send_batch_done:
    pop r15
    pop r14
    pop r13
    pop r12
    pop rbx
    ret
.spsc_send_batch_zero:
    xor eax, eax
    ret

; SPSC batch receive; returns immediately after draining currently available data.
protea_channel_spsc_recv_batch:
    test rdi, rdi
    jz .spsc_recv_batch_zero
    test rdx, rdx
    jle .spsc_recv_batch_zero
    push rbx
    push r12
    push r13
    push r14
    push r15
    mov r12, rdi
    mov r13, rsi
    mov r14, rdx
    xor r15d, r15d
.spsc_recv_batch_retry:
    mov rbx, qword [r12 + SPSC_HEAD]
    mov rcx, qword [r12 + SPSC_TAIL]
    mov qword [r12 + SPSC_CACHED_TAIL], rcx
    cmp rbx, rcx
    jne .spsc_recv_batch_has_data
    jmp .spsc_recv_batch_empty
.spsc_recv_batch_has_data:
    mov rax, rcx
    sub rax, rbx
    mov r8, r14
    cmp r8, rax
    cmova r8, rax                   ; take = min(max_count, available)

    mov rax, rbx
    and rax, qword [r12 + SPSC_MASK]
    mov rcx, qword [r12]
    sub rcx, rax                    ; contiguous values from head to end
    mov r11, r8
    cmp r11, rcx
    cmovb rcx, r11
    mov rdx, rcx                    ; first segment count
    mov rdi, r13
    lea rsi, [r12 + SPSC_HEADER]
    lea rsi, [rsi + rax * 8]
    mov rcx, rdx
    rep movsq
    sub r11, rdx
    jz .spsc_recv_batch_copy_done
    lea rsi, [r12 + SPSC_HEADER]
    mov rcx, r11
    rep movsq
.spsc_recv_batch_copy_done:
    mov r13, rdi
    lea rax, [rbx + r8]
    ; Fence-free publish: plain store, then a hopeful plain load of the sender
    ; waiter word. The locked XCHG below is the barrier and the handoff, and it
    ; runs only when a sender may be parked; the park timeout bounds the race.
    mov qword [r12 + SPSC_HEAD], rax
    sub r14, r8
    add r15, r8
    cmp dword [r12 + SPSC_SEND_WAITERS], 0
    je .spsc_recv_batch_continue
    xor eax, eax
    xchg dword [r12 + SPSC_SEND_WAITERS], eax
    test eax, eax
    jz .spsc_recv_batch_continue
    lock inc dword [r12 + SPSC_SEND_EPOCH]
    lea rdi, [r12 + SPSC_SEND_EPOCH]
    mov esi, FUTEX_WAKE
    mov edx, 1
    mov eax, SYS_FUTEX
    syscall
.spsc_recv_batch_continue:
    test r14, r14
    jnz .spsc_recv_batch_retry
    mov rax, r15
    jmp .spsc_recv_batch_done
.spsc_recv_batch_empty:
    test r15, r15
    jnz .spsc_recv_batch_return
    cmp dword [r12 + 32], 0
    jne .spsc_recv_batch_return
    mov r11d, 256
.spsc_recv_batch_spin:
    pause
    mov rax, qword [r12 + SPSC_HEAD]
    mov rcx, qword [r12 + SPSC_TAIL]
    mov qword [r12 + SPSC_CACHED_TAIL], rcx
    cmp rax, rcx
    jne .spsc_recv_batch_retry
    cmp dword [r12 + 32], 0
    jne .spsc_recv_batch_return
    dec r11d
    jnz .spsc_recv_batch_spin
    mov r10d, dword [r12 + SPSC_RECV_EPOCH]
    mov eax, 1
    xchg dword [r12 + SPSC_RECV_WAITERS], eax
    mov rax, qword [r12 + SPSC_HEAD]
    mov rcx, qword [r12 + SPSC_TAIL]
    mov qword [r12 + SPSC_CACHED_TAIL], rcx
    cmp rax, rcx
    jne .spsc_recv_batch_unwait_retry
    cmp dword [r12 + 32], 0
    jne .spsc_recv_batch_unwait_retry
    lea rdi, [r12 + SPSC_RECV_EPOCH]
    mov esi, FUTEX_WAIT
    mov edx, r10d
    ; Bounded park: a wakeup missed by the fence-free batch publish path is
    ; retried after this timeout, so the receiver cannot sleep past it.
    sub rsp, 16
    mov qword [rsp], 0
    mov qword [rsp + 8], SPSC_PARK_TIMEOUT_NS
    mov r10, rsp
    mov eax, SYS_FUTEX
    syscall
    add rsp, 16
    xor eax, eax
    xchg dword [r12 + SPSC_RECV_WAITERS], eax
    jmp .spsc_recv_batch_retry
.spsc_recv_batch_unwait_retry:
    xor eax, eax
    xchg dword [r12 + SPSC_RECV_WAITERS], eax
    jmp .spsc_recv_batch_retry
.spsc_recv_batch_return:
    mov rax, r15
.spsc_recv_batch_done:
    pop r15
    pop r14
    pop r13
    pop r12
    pop rbx
    ret
.spsc_recv_batch_zero:
    xor eax, eax
    ret

; RDI=channel, RSI=source i64*, RDX=count. Blocks as needed and returns the
; number of values accepted; a closed channel may return a partial count.
protea_channel_send_batch:
    test rdi, rdi
    jz .send_batch_zero
    test rdx, rdx
    jle .send_batch_zero
    push rbx
    push r12
    push r13
    push r14
    push r15
    mov r12, rdi
    mov r13, rsi
    mov r14, rdx
    xor r15d, r15d
    cmp qword [r12 + CHANNEL_MODE], 2
    jae .send_batch_lockfree
.send_batch_retry:
    cmp dword [r12 + MPMC_SEND_LOCK], 0
    jne .send_batch_spin
    xor eax, eax
    mov edx, 1
    lock cmpxchg dword [r12 + MPMC_SEND_LOCK], edx
    je .send_batch_locked
.send_batch_spin:
    pause
    pause
    pause
    pause
    pause
    pause
    pause
    pause
    jmp .send_batch_retry
.send_batch_locked:
    cmp dword [r12 + 32], 0
    jne .send_batch_closed
    mov r10, qword [r12 + MPMC_TAIL]
    mov r11, qword [r12 + MPMC_CACHED_HEAD]
    mov rbx, r10
    sub rbx, r11                     ; conservative occupancy estimate
    mov rsi, qword [r12]             ; logical capacity
    cmp rbx, rsi
    jb .send_batch_has_space
    mov r11, qword [r12 + MPMC_HEAD]
    mov qword [r12 + MPMC_CACHED_HEAD], r11
    mov rbx, r10
    sub rbx, r11
    cmp rbx, rsi
    jae .send_batch_full
.send_batch_has_space:
    mov r9d, dword [r12 + MPMC_RECV_WAITERS] ; snapshot under SEND lock
    test r9d, r9d
    je .send_batch_space_ready
    mov r11, qword [r12 + MPMC_HEAD]
    mov qword [r12 + MPMC_CACHED_HEAD], r11
    mov rbx, r10
    sub rbx, r11                     ; exact occupancy after cursor refresh
.send_batch_space_ready:
    sub rsi, rbx                     ; remaining logical slots
    mov r8, r14
    cmp r8, rsi
    cmova r8, rsi                    ; take = min(remaining, free slots)

    ; Copy in at most two segments using the masked physical index.
    mov rax, r10
    and rax, qword [r12 + CHANNEL_RING_MASK]
    mov rcx, qword [r12 + CHANNEL_RING_CAPACITY]
    sub rcx, rax
    mov r11, r8
    cmp r11, rcx
    cmovb rcx, r11
    mov rdx, rcx
    mov rdi, qword [r12 + 48]
    lea rdi, [rdi + rax * 8]
    mov rsi, r13
    mov rcx, rdx
    rep movsq
    sub r11, rdx
    jz .send_batch_copy_done
    mov rdi, qword [r12 + 48]
    mov rcx, r11
    rep movsq
.send_batch_copy_done:
    mov r13, rsi
    add r10, r8
    mov qword [r12 + MPMC_TAIL], r10 ; publish complete batch
    mov qword [r12 + MPMC_PUB_TAIL], r10 ; one call is one publication
    sub r14, r8
    add r15, r8
    ; Wake up to one sleeping consumer per newly published value. No new
    ; waiter can register until SEND is released, so the earlier snapshot is
    ; sufficient; FUTEX_WAKE naturally ignores sleepers that already left.
    test r9d, r9d
    je .send_batch_unlock
    inc dword [r12 + MPMC_RECV_EPOCH]
    mov dword [r12 + MPMC_SEND_LOCK], 0
    mov edx, r9d
    cmp rdx, r8
    cmova rdx, r8
    lea rdi, [r12 + MPMC_RECV_EPOCH]
    mov esi, FUTEX_WAKE
    mov eax, SYS_FUTEX
    syscall
    jmp .send_batch_continue
.send_batch_unlock:
    mov dword [r12 + MPMC_SEND_LOCK], 0
.send_batch_continue:
    test r14, r14
    jnz .send_batch_retry
    mov rax, r15
    jmp .send_batch_done
.send_batch_full:
    ; Wait registration takes the peer lock only on the cold/full path.
.send_batch_wait_recv_retry:
    cmp dword [r12 + MPMC_RECV_LOCK], 0
    jne .send_batch_wait_recv_spin
    xor eax, eax
    mov edx, 1
    lock cmpxchg dword [r12 + MPMC_RECV_LOCK], edx
    je .send_batch_wait_both_locked
.send_batch_wait_recv_spin:
    pause
    jmp .send_batch_wait_recv_retry
.send_batch_wait_both_locked:
    mov r10, qword [r12 + MPMC_TAIL]
    mov r11, qword [r12 + MPMC_HEAD]
    mov qword [r12 + MPMC_CACHED_HEAD], r11
    mov rax, r10
    sub rax, r11
    cmp rax, qword [r12]
    jb .send_batch_wait_retry_now
    cmp dword [r12 + 32], 0
    jne .send_batch_wait_closed
    mov r10d, dword [r12 + MPMC_SEND_EPOCH]
    lock inc dword [r12 + MPMC_SEND_WAITERS]
    mov dword [r12 + MPMC_RECV_LOCK], 0
    mov dword [r12 + MPMC_SEND_LOCK], 0
    lea rdi, [r12 + MPMC_SEND_EPOCH]
    mov esi, FUTEX_WAIT
    mov edx, r10d
    xor r10d, r10d
    mov eax, SYS_FUTEX
    syscall
    lock dec dword [r12 + MPMC_SEND_WAITERS]
    jmp .send_batch_retry
.send_batch_wait_retry_now:
    mov dword [r12 + MPMC_RECV_LOCK], 0
    mov dword [r12 + MPMC_SEND_LOCK], 0
    jmp .send_batch_retry
.send_batch_wait_closed:
    mov dword [r12 + MPMC_RECV_LOCK], 0
.send_batch_closed:
    mov dword [r12 + MPMC_SEND_LOCK], 0
    mov rax, r15
.send_batch_done:
    pop r15
    pop r14
    pop r13
    pop r12
    pop rbx
    ret
.send_batch_lockfree:
    test r14, r14
    jz .send_batch_lf_done
    ; Waking the receiver once per value costs a lock handoff and a futex call
    ; per value. Publish every value as usual but defer the wake to the end of
    ; the batch, then signal once.
    lock inc dword [r12 + CHANNEL_SIGNAL_DEFER]
.send_batch_lf_loop:
    mov rdi, r12
    mov rsi, qword [r13]
    call protea_channel_send
    test eax, eax
    jz .send_batch_lf_wake
    add r13, 8
    add r15, 1
    sub r14, 1
    jnz .send_batch_lf_loop
.send_batch_lf_wake:
    lock dec dword [r12 + CHANNEL_SIGNAL_DEFER]
    mov rdi, r12
    call protea_channel_mpsc_signal
.send_batch_lf_done:
    mov rax, r15
    jmp .send_batch_done
.send_batch_zero:
    xor eax, eax
    ret

protea_channel_recv_batch:
    test rdi, rdi
    jz .recv_batch_zero
    test rdx, rdx
    jle .recv_batch_zero
    push rbx
    push r12
    push r13
    push r14
    mov r12, rdi
    mov r13, rsi
    mov r14, rdx
    cmp qword [r12 + CHANNEL_MODE], 2
    jae .recv_batch_lockfree
.recv_batch_retry:
    cmp dword [r12 + MPMC_RECV_LOCK], 0
    jne .recv_batch_spin
    xor eax, eax
    mov edx, 1
    lock cmpxchg dword [r12 + MPMC_RECV_LOCK], edx
    je .recv_batch_locked
.recv_batch_spin:
    pause
    pause
    pause
    pause
    pause
    pause
    pause
    pause
    jmp .recv_batch_retry
.recv_batch_locked:
    mov r10, qword [r12 + MPMC_HEAD]
    mov r11, qword [r12 + MPMC_CACHED_TAIL]
    mov rbx, r11
    sub rbx, r10                     ; conservative available count
    cmp rbx, r14
    jae .recv_batch_have_count
    mov r11, qword [r12 + MPMC_TAIL]
    mov qword [r12 + MPMC_CACHED_TAIL], r11
    mov rbx, r11
    sub rbx, r10
.recv_batch_have_count:
    test rbx, rbx
    je .recv_batch_empty
    mov r8, r14
    cmp r8, rbx
    cmova r8, rbx                    ; take = min(max_count, queued)

    ; Copy from the physical power-of-two ring in at most two segments.
    mov rax, r10
    and rax, qword [r12 + CHANNEL_RING_MASK]
    mov rcx, qword [r12 + CHANNEL_RING_CAPACITY]
    sub rcx, rax
    mov r11, r8
    cmp r11, rcx
    cmovb rcx, r11
    mov rdx, rcx
    mov rdi, r13
    mov rsi, qword [r12 + 48]
    lea rsi, [rsi + rax * 8]
    mov rcx, rdx
    rep movsq
    sub r11, rdx
    jz .recv_batch_copy_done
    mov rsi, qword [r12 + 48]
    mov rcx, r11
    rep movsq
.recv_batch_copy_done:
    mov r9d, dword [r12 + MPMC_SEND_WAITERS] ; snapshot under RECV lock
    mov rax, qword [r12 + MPMC_HEAD]
    add rax, r8
    mov qword [r12 + MPMC_HEAD], rax ; publish the consumed batch
    test r9d, r9d
    je .recv_batch_unlock
    inc dword [r12 + MPMC_SEND_EPOCH]
    mov dword [r12 + MPMC_RECV_LOCK], 0
    mov edx, r9d
    cmp rdx, r8
    cmova rdx, r8
    lea rdi, [r12 + MPMC_SEND_EPOCH]
    mov esi, FUTEX_WAKE
    mov eax, SYS_FUTEX
    syscall
    jmp .recv_batch_done
.recv_batch_unlock:
    mov dword [r12 + MPMC_RECV_LOCK], 0
.recv_batch_done:
    mov rax, r8
    pop r14
    pop r13
    pop r12
    pop rbx
    ret
.recv_batch_empty:
    cmp dword [r12 + 32], 0
    jne .recv_batch_closed
    ; Reacquire both locks in SEND -> RECV order before registering a waiter.
    mov dword [r12 + MPMC_RECV_LOCK], 0
.recv_batch_wait_send_retry:
    cmp dword [r12 + MPMC_SEND_LOCK], 0
    jne .recv_batch_wait_send_spin
    xor eax, eax
    mov edx, 1
    lock cmpxchg dword [r12 + MPMC_SEND_LOCK], edx
    je .recv_batch_wait_recv_retry
.recv_batch_wait_send_spin:
    pause
    jmp .recv_batch_wait_send_retry
.recv_batch_wait_recv_retry:
    cmp dword [r12 + MPMC_RECV_LOCK], 0
    jne .recv_batch_wait_recv_spin
    xor eax, eax
    mov edx, 1
    lock cmpxchg dword [r12 + MPMC_RECV_LOCK], edx
    je .recv_batch_wait_both_locked
.recv_batch_wait_recv_spin:
    pause
    jmp .recv_batch_wait_recv_retry
.recv_batch_wait_both_locked:
    mov r10, qword [r12 + MPMC_HEAD]
    mov r11, qword [r12 + MPMC_TAIL]
    mov qword [r12 + MPMC_CACHED_TAIL], r11
    cmp r10, r11
    jne .recv_batch_wait_retry_now
    cmp dword [r12 + 32], 0
    jne .recv_batch_wait_closed
    mov r10d, dword [r12 + MPMC_RECV_EPOCH]
    lock inc dword [r12 + MPMC_RECV_WAITERS]
    mov dword [r12 + MPMC_RECV_LOCK], 0
    mov dword [r12 + MPMC_SEND_LOCK], 0
    lea rdi, [r12 + MPMC_RECV_EPOCH]
    mov esi, FUTEX_WAIT
    mov edx, r10d
    xor r10d, r10d
    mov eax, SYS_FUTEX
    syscall
    lock dec dword [r12 + MPMC_RECV_WAITERS]
    jmp .recv_batch_retry
.recv_batch_wait_retry_now:
    mov dword [r12 + MPMC_RECV_LOCK], 0
    mov dword [r12 + MPMC_SEND_LOCK], 0
    jmp .recv_batch_retry
.recv_batch_wait_closed:
    mov dword [r12 + MPMC_RECV_LOCK], 0
    mov dword [r12 + MPMC_SEND_LOCK], 0
    xor r8d, r8d
    jmp .recv_batch_done
.recv_batch_closed:
    mov dword [r12 + MPMC_RECV_LOCK], 0
    xor r8d, r8d
    jmp .recv_batch_done
.recv_batch_lockfree:
    xor ebx, ebx
    test r14, r14
    jz .recv_batch_lf_done
    mov rdi, r12
    call protea_channel_recv
    test edx, edx
    jz .recv_batch_lf_done
    mov qword [r13], rax
    add r13, 8
    add rbx, 1
    sub r14, 1
.recv_batch_lf_more:
    test r14, r14
    jz .recv_batch_lf_done
    mov rdi, r12
    call protea_channel_mc_try_recv
    test edx, edx
    jz .recv_batch_lf_done
    mov qword [r13], rax
    add r13, 8
    add rbx, 1
    sub r14, 1
    jmp .recv_batch_lf_more
.recv_batch_lf_done:
    test rbx, rbx
    jz .recv_batch_lf_return
    cmp dword [r12 + MPMC_SEND_WAITERS], 0
    je .recv_batch_lf_return
    inc dword [r12 + MPMC_SEND_EPOCH]
    lea rdi, [r12 + MPMC_SEND_EPOCH]
    mov esi, FUTEX_WAKE
    mov edx, FUTEX_WAKE_ALL
    mov eax, SYS_FUTEX
    syscall
.recv_batch_lf_return:
    mov r8, rbx
    jmp .recv_batch_done
.recv_batch_zero:
    xor eax, eax
    ret

protea_channel_close:
    test rdi, rdi
    jz .close_done
    push r12
    mov r12, rdi
    cmp qword [r12 + CHANNEL_MODE], 1
    je .close_spsc
    cmp qword [r12 + CHANNEL_MODE], 2
    je .close_lockfree_reservations
    cmp qword [r12 + CHANNEL_MODE], 3
    jne .close_mpmc_begin
.close_lockfree_reservations:
    lock bts qword [r12 + MPMC_TAIL], 63 ; reject new reservations
.close_mpmc_begin:

    ; MPMC close serializes with both endpoint critical sections. Every path
    ; that acquires both locks uses this same SEND -> RECV lock order.
.close_mpmc_send_retry:
    cmp dword [r12 + MPMC_SEND_LOCK], 0
    jne .close_mpmc_send_spin
    xor eax, eax
    mov edx, 1
    lock cmpxchg dword [r12 + MPMC_SEND_LOCK], edx
    je .close_mpmc_recv_retry
.close_mpmc_send_spin:
    pause
    jmp .close_mpmc_send_retry
.close_mpmc_recv_retry:
    cmp dword [r12 + MPMC_RECV_LOCK], 0
    jne .close_mpmc_recv_spin
    xor eax, eax
    mov edx, 1
    lock cmpxchg dword [r12 + MPMC_RECV_LOCK], edx
    je .close_mpmc_locked
.close_mpmc_recv_spin:
    pause
    jmp .close_mpmc_recv_retry
.close_mpmc_locked:
    mov dword [r12 + 32], 1
    cmp dword [r12 + MPMC_RECV_WAITERS], 0
    je .close_mpmc_no_recv_waiters
    inc dword [r12 + MPMC_RECV_EPOCH]
.close_mpmc_no_recv_waiters:
    cmp dword [r12 + MPMC_SEND_WAITERS], 0
    je .close_mpmc_no_send_waiters
    inc dword [r12 + MPMC_SEND_EPOCH]
.close_mpmc_no_send_waiters:
    mov dword [r12 + MPMC_RECV_LOCK], 0
    mov dword [r12 + MPMC_SEND_LOCK], 0
    cmp dword [r12 + MPMC_RECV_WAITERS], 0
    je .close_mpmc_no_recv_wake
    lea rdi, [r12 + MPMC_RECV_EPOCH]
    mov esi, FUTEX_WAKE
    mov edx, FUTEX_WAKE_ALL
    mov eax, SYS_FUTEX
    syscall
.close_mpmc_no_recv_wake:
    cmp dword [r12 + MPMC_SEND_WAITERS], 0
    je .close_done_unlock
    lea rdi, [r12 + MPMC_SEND_EPOCH]
    mov esi, FUTEX_WAKE
    mov edx, FUTEX_WAKE_ALL
    mov eax, SYS_FUTEX
    syscall
    jmp .close_done_unlock

.close_spsc:
    ; SPSC retains its single close lock and its established waiter handshake.
    mov edx, 1
.close_spsc_lock:
    cmp dword [r12 + 36], 0
    jne .close_spsc_spin
    xor eax, eax
    lock cmpxchg dword [r12 + 36], edx
    je .close_spsc_locked
.close_spsc_spin:
    pause
    jmp .close_spsc_lock
.close_spsc_locked:
    mov dword [r12 + 32], 1
    cmp dword [r12 + SPSC_RECV_WAITERS], 0
    je .close_spsc_no_recv_waiters
    inc dword [r12 + SPSC_RECV_EPOCH]
.close_spsc_no_recv_waiters:
    cmp dword [r12 + SPSC_SEND_WAITERS], 0
    je .close_spsc_unlock
    inc dword [r12 + SPSC_SEND_EPOCH]
.close_spsc_unlock:
    mov dword [r12 + 36], 0
    cmp dword [r12 + SPSC_RECV_WAITERS], 0
    je .close_spsc_no_recv_wake
    lea rdi, [r12 + SPSC_RECV_EPOCH]
    mov esi, FUTEX_WAKE
    mov edx, FUTEX_WAKE_ALL
    mov eax, SYS_FUTEX
    syscall
.close_spsc_no_recv_wake:
    cmp dword [r12 + SPSC_SEND_WAITERS], 0
    je .close_done_unlock
    lea rdi, [r12 + SPSC_SEND_EPOCH]
    mov esi, FUTEX_WAKE
    mov edx, FUTEX_WAKE_ALL
    mov eax, SYS_FUTEX
    syscall
.close_done_unlock:
    pop r12
.close_done:
    ret

protea_channel_free:
    test rdi, rdi
    jz .free_done
    push r12
    mov r12, rdi
    cmp qword [r12 + CHANNEL_MODE], 1
    je .free_spsc_contiguous
    cmp qword [r12 + CHANNEL_MODE], 2
    je .free_sequence
    cmp qword [r12 + CHANNEL_MODE], 3
    jne .free_mpmc_ring
.free_sequence:
    mov rdi, qword [r12 + CHANNEL_MPSC_SEQ]
    mov rsi, qword [r12 + CHANNEL_MPSC_SEQ_SIZE]       ; padded sequence-block byte length
    call protea_channel_release
.free_mpmc_ring:
    ; MPMC/MPSC channels retain separate header and payload-ring blocks.
    mov rdi, qword [r12 + 48]
    mov rsi, qword [r12 + 56]
    call protea_channel_release
    mov rdi, r12
    mov esi, CHANNEL_HEADER
    call protea_channel_release
    jmp .free_pop
.free_spsc_contiguous:
    ; SPSC header and ring are one block.
    mov rdi, r12
    mov rsi, qword [r12 + 56]
    add rsi, SPSC_HEADER
    call protea_channel_release
.free_pop:
    pop r12
.free_done:
    ret
