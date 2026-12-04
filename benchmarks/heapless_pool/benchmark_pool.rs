// Rust counterpart of the Protea heap-free array/string pool benchmark.
//
// This intentionally mirrors the same data structure instead of using Vec:
// a 256 MiB shared bump region, sixteen 16 MiB per-thread shards, the same
// 32-byte array header, two allocations per round (header + 16-byte data),
// and the same spinlock around the shared cursor.
//
// Compile-time modes:
//   --cfg pool_unlocked  omit the shared lock
//   --cfg pool_shared    force every allocation through the shared region
//   --cfg pool_threads   run four threads instead of the single-thread loop
use std::hint::spin_loop;
use std::ptr;
use std::sync::atomic::{AtomicBool, AtomicUsize, Ordering};
use std::time::Instant;

const SHARED_SIZE: usize = 256 * 1024 * 1024;
const SHARDS: usize = 16;
const SHARD_SIZE: usize = 16 * 1024 * 1024;
const SINGLE_ROUNDS: i64 = 2_000_000;
const THREAD_ROUNDS: i64 = 250_000;
const THREADS: usize = 4;

#[repr(align(16))]
struct Aligned<const N: usize>([u8; N]);

static mut SHARED: Aligned<SHARED_SIZE> = Aligned([0; SHARED_SIZE]);
static mut SHARD_MEM: Aligned<{ SHARDS * SHARD_SIZE }> = Aligned([0; SHARDS * SHARD_SIZE]);
static SHARED_USED: AtomicUsize = AtomicUsize::new(0);
static SHARD_USED: [AtomicUsize; SHARDS] = [const { AtomicUsize::new(0) }; SHARDS];
static NEXT_SHARD: AtomicUsize = AtomicUsize::new(0);
static LOCK: AtomicBool = AtomicBool::new(false);

const LOCKED: bool = !cfg!(pool_unlocked);
const FORCE_SHARED: bool = cfg!(pool_shared);

#[repr(C)]
struct Header {
    len: usize,
    capacity: usize,
    data: *mut u8,
    width: usize,
}

#[inline(never)]
unsafe fn alloc(bytes: usize, shard: Option<usize>) -> *mut u8 {
    let bytes = (bytes + 15) & !15;
    if let Some(index) = shard {
        let used = SHARD_USED[index].load(Ordering::Relaxed);
        let next = used + bytes;
        if next <= SHARD_SIZE {
            SHARD_USED[index].store(next, Ordering::Relaxed);
            let base = ptr::addr_of_mut!(SHARD_MEM.0) as *mut u8;
            return base.add(index * SHARD_SIZE + used);
        }
    }

    if LOCKED {
        while LOCK.swap(true, Ordering::Acquire) {
            spin_loop();
        }
    }
    let used = SHARED_USED.load(Ordering::Relaxed);
    let next = used + bytes;
    if next > SHARED_SIZE {
        if LOCKED {
            LOCK.store(false, Ordering::Release);
        }
        return ptr::null_mut();
    }
    SHARED_USED.store(next, Ordering::Relaxed);
    if LOCKED {
        LOCK.store(false, Ordering::Release);
    }
    let base = ptr::addr_of_mut!(SHARED.0) as *mut u8;
    base.add(used)
}

#[inline(never)]
unsafe fn array_new(capacity: usize, shard: Option<usize>) -> *mut Header {
    let header = alloc(std::mem::size_of::<Header>(), shard) as *mut Header;
    if header.is_null() {
        return header;
    }
    let data = alloc(capacity * 8, shard);
    if data.is_null() {
        return ptr::null_mut();
    }
    ptr::write(
        header,
        Header {
            len: 0,
            capacity,
            data,
            width: 8,
        },
    );
    header
}

#[inline(never)]
unsafe fn array_push(header: *mut Header, value: i64) -> bool {
    let array = &mut *header;
    if array.len >= array.capacity {
        return false;
    }
    ptr::write_unaligned(array.data.add(array.len * 8) as *mut i64, value);
    array.len += 1;
    true
}

#[inline]
unsafe fn array_len(header: *mut Header) -> i64 {
    (*header).len as i64
}

// Protea inserts this no-op call when the loop-local array is dropped. Mirror
// it so the Rust side measures the same number of calls per round; black_box
// keeps the empty call from being optimized away.
#[inline(never)]
unsafe fn array_free(header: *mut Header) {
    std::hint::black_box(header);
}

fn allocate(rounds: i64, shard: Option<usize>) -> i64 {
    let mut total = 0_i64;
    for round in 0..rounds {
        unsafe {
            let values = array_new(2, shard);
            if values.is_null() {
                break;
            }
            array_push(values, round & 3);
            total += array_len(values);
            array_free(values);
        }
    }
    total
}

fn main() {
    let started = Instant::now();
    if cfg!(pool_threads) {
        let mut handles = Vec::with_capacity(THREADS);
        for _ in 0..THREADS {
            handles.push(std::thread::spawn(|| {
                let index = NEXT_SHARD.fetch_add(1, Ordering::Relaxed);
                let shard = if FORCE_SHARED || index >= SHARDS {
                    None
                } else {
                    Some(index)
                };
                allocate(THREAD_ROUNDS, shard)
            }));
        }
        for handle in handles {
            let _ = handle.join();
        }
        println!("{}", started.elapsed().as_nanos());
    } else {
        let checksum = allocate(SINGLE_ROUNDS, None);
        println!("{}", started.elapsed().as_nanos());
        println!("{checksum}");
    }
}
