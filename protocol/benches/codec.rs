//! Run with cargo bench --bench codec. Measure the same borrowed headers as the bridge.
//! No Envoy, sockets or Python involved.
#![forbid(unsafe_code)]

use std::hint::black_box;
use std::time::Instant;
use uwsgi_protocol::{request, response::Decoder};

fn measure(name: &str, mut run: impl FnMut()) {
    const N: usize = 100_000;
    let mut samples = [0.0; 9];
    for _ in 0..10_000 {
        run();
    }
    for sample in &mut samples {
        let start = Instant::now();
        for _ in 0..N {
            run();
        }
        *sample = start.elapsed().as_nanos() as f64 / N as f64;
    }
    samples.sort_by(f64::total_cmp);
    println!("{name:<24} {:>8.1} ns/op", samples[samples.len() / 2]);
}

fn main() {
    let headers: &[(&[u8], &[u8])] = &[
        (b":method", b"GET"),
        (b":path", b"/hello?name=Bob"),
        (b":scheme", b"http"),
        (b":authority", b"example.test:8080"),
        (b"accept", b"application/json"),
        (b"user-agent", b"bench"),
        (b"x-forwarded-proto", b"http"),
        (b"x-request-id", b"5a5830c7-f014-4a88-9252-ed655c5a994c"),
        (b"cookie", b"key=value"),
        (b"cookie", b"lang=en"),
    ];
    for (name, fields) in [
        ("encode minimal GET", &headers[..4]),
        ("encode GET", &headers[..9]),
        ("encode repeated Cookie", headers),
    ] {
        measure(name, || {
            black_box(request::encode(black_box(fields)).unwrap());
        });
    }

    let reply = b"HTTP/1.1 200 OK\r\nContent-Type: text/plain\r\nX-Uwsgi-Version: 2.0.21\r\n\
                  Content-Length: 5\r\n\r\nhello";
    for (name, size) in [
        ("decode borrowed", reply.len()),
        ("decode borrowed 16 B", 16),
    ] {
        measure(name, || {
            let mut decoder = Decoder::default();
            for chunk in black_box(reply).chunks(size) {
                black_box(
                    decoder
                        .feed_borrowed(chunk, false, &mut Vec::new())
                        .unwrap(),
                );
            }
        });
    }
    measure("encode + decode", || {
        black_box(request::encode(black_box(headers)).unwrap());
        let mut decoder = Decoder::default();
        black_box(
            decoder
                .feed_borrowed(black_box(reply), false, &mut Vec::new())
                .unwrap(),
        );
    });
}
