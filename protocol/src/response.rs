//! Incremental decoder for a single uWSGI HTTP response.

use std::collections::HashSet;

const MAX_HEADER_BYTES: usize = 32 * 1024;
const MAX_HEADERS: usize = 100;

type Headers = Vec<(String, Vec<u8>)>;

#[derive(Default, Debug)]
pub struct Output<'a> {
    pub headers: Option<(u32, Headers)>,
    pub body: &'a [u8],
    pub end: bool,
}

pub struct Decoder {
    head: bool,
    state: State,
}

enum State {
    Headers(Vec<u8>),
    Body { remaining: Option<u64> },
    Done,
}

impl Default for Decoder {
    fn default() -> Self {
        Self::new(false)
    }
}

impl Decoder {
    pub fn new(head: bool) -> Self {
        Self {
            head,
            state: State::Headers(Vec::new()),
        }
    }

    pub fn is_head(&self) -> bool {
        self.head
    }

    /// Discard the decoder after an error. Only the header block is buffered.
    pub fn feed<'a>(&mut self, mut data: &'a [u8], eof: bool) -> Result<Output<'a>, &'static str> {
        let mut out = Output::default();
        if let State::Headers(bytes) = &mut self.state {
            // Stop at the boundary even if the same read contains a large body.
            // Check only the last four bytes so fragmented headers cost linear time.
            while !bytes.ends_with(b"\r\n\r\n") {
                if bytes.len() == MAX_HEADER_BYTES {
                    return Err("response headers too large");
                }
                let Some((&byte, rest)) = data.split_first() else {
                    return if eof {
                        Err("incomplete response headers")
                    } else {
                        Ok(out)
                    };
                };
                bytes.push(byte);
                data = rest;
            }

            let (status, headers, length) = parse_headers(bytes)?;
            out.headers = Some((status, headers));
            if self.head || matches!(status, 204 | 304) {
                // A HEAD or 304 Content-Length describes the selected representation.
                self.state = State::Done;
                out.end = true;
                return Ok(out);
            }
            self.state = State::Body { remaining: length };
        }

        let State::Body { remaining } = &mut self.state else {
            return Err("response already complete");
        };

        if let Some(left) = remaining {
            *left = left
                .checked_sub(data.len() as u64)
                .ok_or("excess response body")?;
            if eof && *left != 0 {
                return Err("truncated response body");
            }
            out.end = *left == 0;
        } else {
            out.end = eof;
        }
        out.body = data;
        if out.end {
            self.state = State::Done;
        }
        Ok(out)
    }
}

fn parse_headers(bytes: &[u8]) -> Result<(u32, Headers, Option<u64>), &'static str> {
    let mut slots = [httparse::EMPTY_HEADER; MAX_HEADERS];
    let mut response = httparse::Response::new(&mut slots);
    if response.parse(bytes) != Ok(httparse::Status::Complete(bytes.len())) {
        return Err("invalid response headers");
    }
    let status = response
        .code
        .filter(|c| (200..=599).contains(c))
        .ok_or("unsupported status")?;

    let mut length = None;
    let mut headers = Vec::new();
    let mut connection_fields = HashSet::new();
    for header in response.headers.iter() {
        let name = header.name.to_ascii_lowercase();
        match name.as_str() {
            "transfer-encoding" => return Err("unsupported transfer encoding"),
            "connection" | "proxy-connection" => {
                let fields =
                    std::str::from_utf8(header.value).map_err(|_| "invalid connection field")?;
                for field in fields.split(',') {
                    connection_fields.insert(field.trim().to_ascii_lowercase());
                }
                continue;
            }
            "keep-alive"
            | "proxy-authenticate"
            | "proxy-authorization"
            | "te"
            | "trailer"
            | "upgrade" => continue,
            "content-length" => {
                if length.is_some() || !header.value.iter().all(u8::is_ascii_digit) {
                    return Err("invalid content length");
                }
                let n = std::str::from_utf8(header.value)
                    .ok()
                    .and_then(|s| s.parse::<u64>().ok())
                    .ok_or("invalid content length")?;
                length = Some(n);
                if status == 204 {
                    continue;
                }
            }
            _ => {}
        }
        headers.push((name, header.value.to_vec()));
    }
    // Connection can appear after the fields it names.
    headers.retain(|(name, _)| !connection_fields.contains(name));
    Ok((u32::from(status), headers, length))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn all_split_points_preserve_status_duplicates_and_body() {
        let wire = b"HTTP/1.1 201 Created\r\nSet-Cookie: a=b\r\nSet-Cookie: c=d\r\n\
                     X-Internal: hidden\r\nConnection: close, X-INTERNAL\r\nKeep-Alive: 1\r\n\
                     Content-Length: 4\r\n\r\nb\0dy";
        for split in 0..wire.len() {
            let mut decoder = Decoder::default();
            let first = decoder.feed(&wire[..split], false).unwrap();
            assert!(!first.end);
            let last = decoder.feed(&wire[split..], false).unwrap();
            assert!(last.end);
            assert_eq!([first.body, last.body].concat(), b"b\0dy");
            assert_eq!(
                first.headers.xor(last.headers),
                Some((
                    201,
                    vec![
                        ("set-cookie".into(), b"a=b".to_vec()),
                        ("set-cookie".into(), b"c=d".to_vec()),
                        ("content-length".into(), b"4".to_vec()),
                    ]
                ))
            );
        }
    }

    #[test]
    fn close_delimited_body_is_streamed_without_buffering() {
        let mut decoder = Decoder::default();
        for &byte in b"HTTP/1.0 200 OK\r\nX-Key: value\r\n\r" {
            assert!(decoder.feed(&[byte], false).unwrap().headers.is_none());
        }
        let mut data = vec![42; MAX_HEADER_BYTES * 2];
        data[0] = b'\n';
        let out = decoder.feed(&data, false).unwrap();
        assert!(out.headers.is_some());
        assert_eq!(out.body.as_ptr(), data[1..].as_ptr());
        assert!(!out.end);
        assert!(decoder.feed(b"", true).unwrap().end);
    }

    #[test]
    fn header_only_responses_end_immediately() {
        for (status, head, length) in [
            (200, true, 10),
            (204, false, 0),
            (304, false, 10),
            (200, false, 0),
        ] {
            let mut decoder = Decoder::new(head);
            let wire = format!("HTTP/1.1 {status} OK\r\nContent-Length: {length}\r\n\r\n");
            let out = decoder.feed(wire.as_bytes(), false).unwrap();
            assert!(out.end);
            assert!(out.body.is_empty());
            let (code, headers) = out.headers.unwrap();
            assert_eq!(code, status);
            assert_eq!(headers.is_empty(), status == 204);
            assert!(decoder.feed(b"second response", false).is_err());
        }
    }

    #[test]
    fn malformed_or_unsupported_framing_fails() {
        for wire in [
            "garbage\r\n\r\n",
            "HTTP/1.1 100 Continue\r\n\r\n",
            "HTTP/1.1 200 OK\r\n",
            "HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n",
            "HTTP/1.1 200 OK\r\nContent-Length: +1\r\n\r\nx",
            "HTTP/1.1 200 OK\r\nContent-Length: 18446744073709551616\r\n\r\n",
            "HTTP/1.1 200 OK\r\nContent-Length: 1\r\nContent-Length: 1\r\n\r\nx",
            "HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nx",
            "HTTP/1.1 200 OK\r\nContent-Length: 1\r\n\r\nxx",
        ] {
            assert!(
                Decoder::default().feed(wire.as_bytes(), true).is_err(),
                "{wire:?}"
            );
        }
        assert!(Decoder::default()
            .feed(&[b'x'; MAX_HEADER_BYTES], false)
            .is_err());
        let many = format!(
            "HTTP/1.1 200 OK\r\n{}\r\n",
            "X: y\r\n".repeat(MAX_HEADERS + 1)
        );
        assert!(Decoder::default().feed(many.as_bytes(), false).is_err());
    }
}
