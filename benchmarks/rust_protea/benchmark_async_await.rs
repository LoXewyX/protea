use std::future::Future;
use std::pin::Pin;
use std::sync::Arc;
use std::task::{Context, Poll, Wake, Waker};
use std::time::Instant;

const TASKS: i64 = 1024;

// Minimal std-only executor: no runtime crate, so the measurement is the
// async machinery itself (future construction, poll, waker) and nothing else.
struct NoopWake;

impl Wake for NoopWake {
    fn wake(self: Arc<Self>) {}
}

fn block_on<F: Future>(future: F, waker: &Waker) -> F::Output {
    let mut context = Context::from_waker(waker);
    let mut future = Box::pin(future);
    loop {
        match future.as_mut().poll(&mut context) {
            Poll::Ready(value) => return value,
            Poll::Pending => std::hint::spin_loop(),
        }
    }
}

async fn noop(value: i64) -> i64 {
    value
}

fn main() {
    let waker = Waker::from(Arc::new(NoopWake));
    let started = Instant::now();
    let mut completed = 0_i64;
    for i in 0..TASKS {
        let result = std::hint::black_box(block_on(std::hint::black_box(noop(i)), &waker));
        if result == i {
            completed += 1;
        }
    }
    println!("elapsed_ns={}", started.elapsed().as_nanos());
    println!("checksum={}", completed);
}
