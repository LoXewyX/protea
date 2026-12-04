use std::cell::UnsafeCell;
use std::hint::spin_loop;
use std::mem::MaybeUninit;
use std::sync::atomic::{AtomicUsize, Ordering};
use std::sync::Arc;
use std::thread;
use std::time::Instant;

extern "C" {
    fn sched_setaffinity(pid: i32, cpusetsize: usize, mask: *const u64) -> i32;
}

fn pin_cpu(cpu: usize) {
    let mut mask = [0_u64; 16];
    mask[cpu / 64] |= 1_u64 << (cpu % 64);
    unsafe {
        let _ = sched_setaffinity(0, std::mem::size_of_val(&mask), mask.as_ptr());
    }
}

struct Slot<T> {
    sequence: AtomicUsize,
    value: UnsafeCell<MaybeUninit<T>>,
}

unsafe impl<T: Send> Sync for Slot<T> {}

struct Queue<T> {
    slots: Box<[Slot<T>]>,
    mask: usize,
    enqueue: AtomicUsize,
    dequeue: AtomicUsize,
}

impl<T> Queue<T> {
    fn new(capacity: usize) -> Self {
        let slots = (0..capacity)
            .map(|index| Slot {
                sequence: AtomicUsize::new(index),
                value: UnsafeCell::new(MaybeUninit::uninit()),
            })
            .collect::<Vec<_>>()
            .into_boxed_slice();
        Self {
            slots,
            mask: capacity - 1,
            enqueue: AtomicUsize::new(0),
            dequeue: AtomicUsize::new(0),
        }
    }

    fn push(&self, value: T) -> bool {
        let mut position = self.enqueue.load(Ordering::Relaxed);
        loop {
            let slot = &self.slots[position & self.mask];
            let sequence = slot.sequence.load(Ordering::Acquire);
            let difference = sequence as isize - position as isize;
            if difference == 0 {
                match self.enqueue.compare_exchange_weak(
                    position,
                    position.wrapping_add(1),
                    Ordering::Relaxed,
                    Ordering::Relaxed,
                ) {
                    Ok(_) => {
                        unsafe {
                            (*slot.value.get()).write(value);
                        }
                        slot.sequence
                            .store(position.wrapping_add(1), Ordering::Release);
                        return true;
                    }
                    Err(actual) => position = actual,
                }
            } else if difference < 0 {
                return false;
            } else {
                position = self.enqueue.load(Ordering::Relaxed);
            }
        }
    }

    fn pop(&self) -> Option<T> {
        let mut position = self.dequeue.load(Ordering::Relaxed);
        loop {
            let slot = &self.slots[position & self.mask];
            let sequence = slot.sequence.load(Ordering::Acquire);
            let difference = sequence as isize - position.wrapping_add(1) as isize;
            if difference == 0 {
                match self.dequeue.compare_exchange_weak(
                    position,
                    position.wrapping_add(1),
                    Ordering::Relaxed,
                    Ordering::Relaxed,
                ) {
                    Ok(_) => {
                        let value = unsafe { (*slot.value.get()).assume_init_read() };
                        slot.sequence.store(
                            position.wrapping_add(self.mask + 1),
                            Ordering::Release,
                        );
                        return Some(value);
                    }
                    Err(actual) => position = actual,
                }
            } else if difference < 0 {
                return None;
            } else {
                position = self.dequeue.load(Ordering::Relaxed);
            }
        }
    }
}

fn produce(queue: &Queue<i64>, cpu: usize) {
    pin_cpu(cpu);
    for i in 0_i64..100_000_i64 {
        let value = (i * 17) ^ 91;
        while !queue.push(value) {
            spin_loop();
        }
    }
}

fn consume(queue: &Queue<i64>, count: usize) -> i64 {
    let mut total = 0_i64;
    for _ in 0..count {
        loop {
            if let Some(value) = queue.pop() {
                total += value;
                break;
            }
            spin_loop();
        }
    }
    total
}

fn main() {
    let queue = Arc::new(Queue::new(64));
    let first_queue = Arc::clone(&queue);
    let first = thread::spawn(move || produce(&first_queue, 0));
    let second_queue = Arc::clone(&queue);
    let second = thread::spawn(move || produce(&second_queue, 2));
    let consumer_queue = Arc::clone(&queue);
    let consumer = thread::spawn(move || {
        pin_cpu(3);
        consume(&consumer_queue, 100_000)
    });
    pin_cpu(1);
    let started = Instant::now();
    let total = consume(&queue, 100_000) + consumer.join().unwrap();
    first.join().unwrap();
    second.join().unwrap();
    println!("elapsed_ns={}", started.elapsed().as_nanos());
    println!("checksum={}", total);
}
