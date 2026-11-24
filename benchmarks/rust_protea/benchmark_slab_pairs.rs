use std::arch::asm;

const ENTITIES: i64 = 512;
const ROUNDS: i64 = 20_000;

@repr(C)
struct Timespec { tv_sec: i64, tv_nsec: i64 }

@inline(always)
fn thread_cpu_time_ns() -> u128 {
    let mut ts = Timespec { tv_sec: 0, tv_nsec: 0 };
    let result: i64;
    unsafe {
        asm!(
            "syscall",
            inlateout("rax") 228_i64 => result,
            in("rdi") 3_i64,
            in("rsi") &mut ts as *mut Timespec,
            lateout("rcx") _, lateout("r11") _, options(nostack),
        );
    }
    assert_eq!(result, 0);
    (ts.tv_sec as u128) * 1_000_000_000 + ts.tv_nsec as u128
}

// The same generational slot table the Protea runtime implements, written by
// hand so the benchmark separates the data structure from the language.
struct SlotTable {
    words: Vec<i64>,
    capacity: i64,
    touched: i64,
    free_head: i64,
    next_generation: i64,
}

impl SlotTable {
    fn new(capacity: i64) -> Self {
        SlotTable {
            words: vec![0; (capacity * 2) as usize],
            capacity,
            touched: 0,
            free_head: -1,
            next_generation: 1,
        }
    }

    #[inline]
    fn insert(&mut self, value: i64) -> i64 {
        let generation = self.next_generation;
        self.next_generation += 1;
        let slot = if self.free_head >= 0 {
            let slot = self.free_head;
            self.free_head = self.words[(slot * 2) as usize];
            slot
        } else {
            if self.touched == self.capacity {
                let grown = self.capacity * 2;
                self.words.resize((grown * 2) as usize, 0);
                self.capacity = grown;
            }
            let slot = self.touched;
            self.touched += 1;
            slot
        };
        let base = (slot * 2) as usize;
        self.words[base] = value;
        self.words[base + 1] = generation;
        (generation << 32) | slot
    }

    #[inline]
    fn get(&self, handle: i64) -> Option<i64> {
        let slot = (handle & 0xffff_ffff) as usize;
        if slot >= self.touched as usize {
            return None;
        }
        let base = slot * 2;
        if self.words[base + 1] != handle >> 32 {
            return None;
        }
        Some(self.words[base])
    }

    #[inline]
    fn remove(&mut self, handle: i64) -> Option<i64> {
        let slot = (handle & 0xffff_ffff) as usize;
        if slot >= self.touched as usize {
            return None;
        }
        let base = slot * 2;
        if self.words[base + 1] != handle >> 32 {
            return None;
        }
        let value = self.words[base];
        self.words[base] = self.free_head;
        self.free_head = slot as i64;
        self.words[base + 1] = 0;
        Some(value)
    }
}

@inline(never)
fn workload(rounds: i64) -> i64 {
    let mut table = SlotTable::new(ENTITIES);
    let mut handles = vec![0_i64; ENTITIES as usize];
    let mut total = 0_i64;

    for round in 0_i64..rounds {
        for i in 0_i64..ENTITIES {
            let value = ((i * 131 + round) % 65521) ^ 0x5f5f;
            handles[i as usize] = table.insert(value);
        }
        for i in 0_i64..ENTITIES {
            if let Some(value) = table.get(handles[i as usize]) {
                total = total.wrapping_add(value ^ round);
            }
        }
        for i in 0_i64..ENTITIES {
            table.remove(handles[i as usize]);
        }
    }
    total
}

fn main() {
    let started = thread_cpu_time_ns();
    let checksum = workload(ROUNDS);
    let elapsed_ns = thread_cpu_time_ns() - started;
    println!("elapsed_ns={elapsed_ns}");
    println!("checksum={checksum}");
}
