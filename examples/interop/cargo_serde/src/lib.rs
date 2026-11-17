//! Use a real Cargo crate (`serde` + `serde_json`) from Protea.
//!
//! Protea links with `ld` and imports assembly only, so this crate is exported
//! as one fat-LTO `.s` file (`build.sh` does the export). Two things make that
//! work without libc:
//!
//! - `#![no_std]` plus a `GlobalAlloc` implemented on the `mmap` syscall, so
//!   `alloc::String`/`Vec` (which `serde_json` needs) have an allocator.
//! - a `#[panic_handler]` that aborts by spinning, so no unwinder is linked.
//!
//! Everything remains `extern "C"` at the boundary: scalars and raw pointers.

#![no_std]
extern crate alloc;

use core::alloc::{GlobalAlloc, Layout};
use core::arch::asm;
use core::panic::PanicInfo;

struct MmapAlloc;

unsafe impl GlobalAlloc for MmapAlloc {
    unsafe fn alloc(&self, layout: Layout) -> *mut u8 {
        let length = layout.size().max(1);
        let result: isize;
        // mmap(NULL, length, PROT_READ|PROT_WRITE, MAP_PRIVATE|MAP_ANONYMOUS, -1, 0)
        asm!(
            "syscall",
            inlateout("rax") 9_isize => result,
            in("rdi") 0_usize,
            in("rsi") length,
            in("rdx") 3_usize,
            in("r10") 0x22_usize,
            in("r8") -1_isize,
            in("r9") 0_usize,
            lateout("rcx") _,
            lateout("r11") _,
        );
        if result < 0 { core::ptr::null_mut() } else { result as *mut u8 }
    }

    // The demo process parses one document; leaking keeps the export simple and
    // avoids needing `munmap` bookkeeping across the assembly boundary.
    unsafe fn dealloc(&self, _pointer: *mut u8, _layout: Layout) {}
}

#[global_allocator]
static ALLOCATOR: MmapAlloc = MmapAlloc;

#[panic_handler]
fn panic(_info: &PanicInfo) -> ! {
    loop {}
}

#[derive(serde::Deserialize)]
struct Pair {
    a: i64,
    b: i64,
}

/// Parse `{"a": ..., "b": ...}` with serde_json and return `a + b` (`-2` on a
/// parse error). The buffer stays owned by the Protea caller.
#[no_mangle]
pub extern "C" fn serde_probe_sum(data: *const u8, length: usize) -> i64 {
    let bytes = unsafe { core::slice::from_raw_parts(data, length) };
    match serde_json::from_slice::<Pair>(bytes) {
        Ok(pair) => pair.a.wrapping_add(pair.b),
        Err(_) => -2,
    }
}
