// Minimal dependency-free HTTP/1.1 keep-alive load generator.
//
// usage: loadgen <host:port> <threads> <connections_per_thread> <seconds>
//
// One client thread owns one keep-alive connection, so the number of requests
// in flight equals threads * connections. Every request writes the fixed
// request and then reads exactly the response length observed during a startup
// probe, so per-request client work is one write and one read with no header
// parsing. The same client measures both servers.

use std::io::{Read, Write};
use std::net::TcpStream;
use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::{Arc, Barrier};
use std::time::{Duration, Instant};

const REQUEST: &[u8] = b"GET / HTTP/1.1\r\nHost: 127.0.0.1\r\nConnection: keep-alive\r\n\r\n";

fn find(haystack: &[u8], needle: &[u8]) -> Option<usize> {
    haystack.windows(needle.len()).position(|window| window == needle)
}

fn probe_response_len(address: &str) -> Result<usize, String> {
    let mut stream = TcpStream::connect(address).map_err(|error| error.to_string())?;
    stream.set_nodelay(true).ok();
    stream.write_all(REQUEST).map_err(|error| error.to_string())?;

    let mut buffer = vec![0u8; 8192];
    let mut used = 0usize;
    loop {
        if used == buffer.len() {
            return Err("response headers exceed 8 KiB".to_string());
        }
        let read = stream.read(&mut buffer[used..]).map_err(|error| error.to_string())?;
        if read == 0 {
            return Err("server closed the connection during the probe".to_string());
        }
        used += read;

        if let Some(end) = find(&buffer[..used], b"\r\n\r\n") {
            let head = String::from_utf8_lossy(&buffer[..end]);
            let mut content_length = None;
            for line in head.lines() {
                if let Some((name, value)) = line.split_once(':') {
                    if name.trim().eq_ignore_ascii_case("content-length") {
                        content_length = Some(
                            value
                                .trim()
                                .parse::<usize>()
                                .map_err(|error| error.to_string())?,
                        );
                    }
                }
            }
            let content_length =
                content_length.ok_or_else(|| "response has no Content-Length".to_string())?;
            if end + 4 + content_length > used {
                return Err("response body was shorter than Content-Length".to_string());
            }
            return Ok(end + 4 + content_length);
        }
    }
}

fn client(
    address: String,
    expected: usize,
    origin: Instant,
    deadline_ns: Arc<AtomicU64>,
    ready: Arc<Barrier>,
    start: Arc<Barrier>,
    total: Arc<AtomicU64>,
) {
    let mut stream = TcpStream::connect(&address).expect("failed to connect");
    stream.set_nodelay(true).ok();

    ready.wait();
    start.wait();

    let deadline = origin + Duration::from_nanos(deadline_ns.load(Ordering::Relaxed));
    let mut buffer = vec![0u8; expected];
    let mut completed = 0u64;
    let mut rounds = 0u32;

    'run: loop {
        if stream.write_all(REQUEST).is_err() {
            break 'run;
        }

        let mut received = 0usize;
        while received < expected {
            match stream.read(&mut buffer[received..]) {
                Ok(0) => break 'run,
                Ok(count) => received += count,
                Err(_) => break 'run,
            }
        }

        completed += 1;
        rounds += 1;
        if rounds == 64 {
            rounds = 0;
            if Instant::now() >= deadline {
                break 'run;
            }
        }
    }

    total.fetch_add(completed, Ordering::Relaxed);
}

fn main() {
    let arguments: Vec<String> = std::env::args().collect();
    if arguments.len() != 5 {
        eprintln!("usage: loadgen <host:port> <threads> <connections_per_thread> <seconds>");
        std::process::exit(2);
    }

    let address = arguments[1].clone();
    let threads: usize = arguments[2].parse().expect("threads must be an integer");
    let connections: usize = arguments[3].parse().expect("connections must be an integer");
    let seconds: f64 = arguments[4].parse().expect("seconds must be a number");

    let expected = probe_response_len(&address).expect("startup probe failed");
    let clients = threads * connections;
    let origin = Instant::now();
    let deadline_ns = Arc::new(AtomicU64::new(0));
    let ready = Arc::new(Barrier::new(clients + 1));
    let start = Arc::new(Barrier::new(clients + 1));
    let total = Arc::new(AtomicU64::new(0));

    let mut handles = Vec::with_capacity(clients);
    for _ in 0..clients {
        let address = address.clone();
        let deadline_ns = Arc::clone(&deadline_ns);
        let ready = Arc::clone(&ready);
        let start = Arc::clone(&start);
        let total = Arc::clone(&total);
        handles.push(std::thread::spawn(move || {
            client(address, expected, origin, deadline_ns, ready, start, total)
        }));
    }

    ready.wait();
    let measured_start = Instant::now();
    deadline_ns.store(
        (measured_start + Duration::from_secs_f64(seconds))
            .saturating_duration_since(origin)
            .as_nanos() as u64,
        Ordering::Relaxed,
    );
    start.wait();

    for handle in handles {
        handle.join().expect("load generator thread panicked");
    }

    let elapsed = measured_start.elapsed().as_secs_f64();
    let requests = total.load(Ordering::Relaxed);
    println!(
        "requests={} elapsed_s={:.3} rps={:.0} response_bytes={} clients={}",
        requests,
        elapsed,
        requests as f64 / elapsed,
        expected,
        clients
    );
}
