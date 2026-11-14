use std::cell::UnsafeCell;
use std::hint::spin_loop;
use std::mem::MaybeUninit;
use std::sync::atomic::{AtomicUsize, Ordering};
use std::sync::Arc;
use std::thread;
use std::time::Instant;

const CAPACITY: usize = 64;
const MASK: usize = CAPACITY - 1;
const COUNT: usize = 20_000_000;

#[repr(align(64))]
struct CachePadded<T>(T);

struct Slot(UnsafeCell<MaybeUninit<i64>>);

// A slot is accessed by only one endpoint at a time. The producer publishes
// initialized values with tail.store(Release); the consumer reads them only
// after tail.load(Acquire). The consumer releases a slot with head.store(Release)
// and the producer reuses it only after head.load(Acquire).
unsafe impl Sync for Slot {}

struct SpscRing {
    slots: [Slot; CAPACITY],
    head: CachePadded<AtomicUsize>, // consumer-owned sequence
    tail: CachePadded<AtomicUsize>, // producer-owned sequence
}

impl SpscRing {
    fn new() -> Self {
        Self {
            slots: std::array::from_fn(|_| {
                Slot(UnsafeCell::new(MaybeUninit::uninit()))
            }),
            head: CachePadded(AtomicUsize::new(0)),
            tail: CachePadded(AtomicUsize::new(0)),
        }
    }

    #[inline(always)]
    fn try_send(&self, tail: &mut usize, cached_head: &mut usize, value: i64) -> bool {
        if (*tail).wrapping_sub(*cached_head) >= CAPACITY {
            *cached_head = self.head.0.load(Ordering::Acquire);
            if (*tail).wrapping_sub(*cached_head) >= CAPACITY {
                return false;
            }
        }

        // SAFETY: there is exactly one producer. The Acquire load of head
        // proves that the consumer has finished reading a reused slot.
        unsafe {
            (*self.slots[*tail & MASK].0.get()).write(value);
        }
        *tail = (*tail).wrapping_add(1);
        self.tail.0.store(*tail, Ordering::Release);
        true
    }

    #[inline(always)]
    fn try_recv(&self, head: &mut usize, cached_tail: &mut usize) -> Option<i64> {
        if *head == *cached_tail {
            *cached_tail = self.tail.0.load(Ordering::Acquire);
            if *head == *cached_tail {
                return None;
            }
        }

        // SAFETY: there is exactly one consumer. The Acquire load of tail
        // observes the producer's initialized slot before reading it.
        let value = unsafe {
            (*self.slots[*head & MASK].0.get()).assume_init_read()
        };
        *head = (*head).wrapping_add(1);
        self.head.0.store(*head, Ordering::Release);
        Some(value)
    }
}

fn main() {
    let ring = Arc::new(SpscRing::new());
    let producer_ring = Arc::clone(&ring);
    let producer = thread::spawn(move || {
        let mut tail = 0usize;
        let mut cached_head = 0usize;
        for i in 0..COUNT {
            let i = i as i64;
            let value = (i * 17) ^ 91;
            while !producer_ring.try_send(&mut tail, &mut cached_head, value) {
                spin_loop();
            }
        }
    });

    let started = Instant::now();
    let mut total = 0_i64;
    let mut head = 0usize;
    let mut cached_tail = 0usize;
    for _ in 0..COUNT {
        loop {
            match ring.try_recv(&mut head, &mut cached_tail) {
                Some(value) => {
                    total = total.wrapping_add(value);
                    break;
                }
                None => spin_loop(),
            }
        }
    }
    producer.join().unwrap();

    println!("elapsed_ns={}", started.elapsed().as_nanos());
    println!("checksum={}", total);
}
